"""The hosted lane's `CallRunner` — places one simulated LiveKit voice call and reports what
happened, satisfying `hosted_scheduler.CallRunner` exactly.

Three sub-systems (world-handle-interface.md, hosted-execution-seams.md v1.15 §2a):

1. **Placing the call.** The customer agent is already running INSIDE the Daytona sandbox, as a
   world process the bundle's provisioner spawned (`process_runtime.py`) and registered with
   LiveKit cloud under `LIVEKIT_AGENT_NAME=agent-w{WORLD_INDEX}`-style identity. This runner never
   starts or manages that process. It drives `SimulationRunner` in a supervised subprocess with a
   `SimulationSpec` built by `simulator_voice.simulation_spec`, the same builder the local lane
   uses; only the value lookup differs, resolving from job config and the bundle's scenario
   document rather than `HARNESS_*` env vars. Do not rebuild the spec here: the two lanes drifted
   for exactly that reason. The local-only webhook/subprocess plumbing `run/call.py` and
   `run/live.py` use is neither available nor appropriate in the guest.
2. **Collecting evidence.** The bundle declares exactly one `runtime.evidence_seam`:
   `http_tool` or `tool_trace`. `http_tool` has NO guest-side capture surface anywhere in this
   repo today (see `_collect_http_tool_calls`'s docstring — a verified finding, not an assumption)
   and is intentionally left returning zero calls rather than inventing a capture proxy.
   `tool_trace` is read from the world's own postgres database against an unpinned, isolated
   convention (see `collect_tool_trace_calls`'s docstring). Either way, zero calls captured is
   never fabricated into something else — the scheduler's own `evidence_missing` retry-once policy
   is the contract-correct handling for "no evidence."
3. **Uploading artifacts.** The transcript and any produced recordings are uploaded through the
   adapter's `upload_artifact` (content-addressed, budget/level-gated, returns `None` on refusal —
   never an exception) BEFORE this runner returns, so `CallOutcome.transcript_artifact`/
   `recording_artifacts` only ever carry ids the platform has already acked.
"""

from __future__ import annotations

import ast
import atexit
import asyncio
import bisect
import contextlib
import dataclasses
import functools
import gc
import hashlib
import hmac
import inspect
import itertools
import json
import random
import time
import logging
import math
import os
import re
import stat
import tempfile
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Collection, Iterable, Mapping, Protocol, Sequence
from urllib import parse as urlparse
from urllib import request as urlrequest

from fi import agentcc, simulate
from fi._diagnostics import sanitize_diagnostic
from fi.simulate.agent.definition import retell_web_call_url as _retell_web_call_url
from fi.simulate.runtime import (
    SimulationSpec,
    new_run_id,
)
from fi.simulate.results.futureagi import target_provider_usage
from fi.simulate.simulation.engines.livekit_text import (
    ENDINGS as TEXT_REHEARSAL_ENDINGS,
    REFUSED_BEFORE_DIAL,
    TEXT_REHEARSAL,
    asks_text_rehearsal,
)
from fi.simulate.runtime.report import SimulationReport
from fi.simulate.runtime.run import TestCaseStatus
from fi.simulate.runtime.runner import SimulationRunner
from fi.simulate.simulation.call_actors import (
    VERDICTS,
    CHANNELS,
    ACTOR_VOICES_ALIAS,
    ACTOR_WORLD_ALIAS,
    known_to_others,
    loudness_ratio,
    with_others,
)

from .actor_dispatch import ActorDispatcher, DoorActs, PreRunWriteFailed, build_dispatcher, with_acts, world_summary
from .actor_meter import ActorMeter
from .egress_failure import (
    analyze_blocked_egress,
    append_egress_blocked_note,
    call_error_texts,
    clear_runtime_proxy_blocked_hosts,
    effective_egress_allowed_hosts,
    egress_blocked_message,
    runtime_endpoint_hosts,
    runtime_proxy_blocked_hosts,
)
from .diagnostic_adapters.postgres import (
    is_agent_db_error_result,
    is_agent_sqlstate,
    parse_framework_message_content,
)
from .failure_reasons import NO_ERROR_GIVEN
from .in_process_door import clean_tool_names
from .world_door import (
    OUR_FAILURES,
    logged_ok,
    logged_outcome,
    logged_rows,
    pinned_options,
    NOT_STOPPED,
    door_failure,
    world_failed,
    APPROVAL_MISSING,
    APPROVAL_REQUIRED,
    APPROVAL_UNKNOWN,
    DOOR_FILE,
    FAULTS_UNKNOWN,
    calls_in,
    EGRESS_BLOCKED,
    EVIDENCE_INCOMPLETE,
    _on_trial_tables,
    action_matches,
    chosen_fields,
    fixed_fields,
    is_attempt,
    is_committed,
    is_read,
    logged_as,
    mcp_tool_name,
    named_alike,
    numbered_call,
    own_tool,
    route_action,
    routed_faults,
    row_arguments,
    same_action,
    same_json,
    same_write,
)
from .actors import (
    AGENT,
    ScenarioActor,
    acting_fields,
    is_pre_run,
    actor_brief,
    brief_text,
    load_actors,
    as_played,
    with_knowledge_read,
)
from .background_noise import place_of, scenario_source
from .bundle_v2 import EvidenceSeam
from .catalogue import CATALOGUE
from .call_actor import (
    load_call_actors,
    speaking_entries,
    logged_action,
)
from .hosted_scheduler import WORKER_LIMITS_NOT_ENFORCED, CallAborted, CallCancelled, CallOutcome, call_sealed
from .hosted_scheduler import Scenario as HostedScenario
from .job import ExecutionMode, FailureCause, FailureDomain, HarnessJob, ProviderExecutionMode, actors_on, job_actors_switch
from .isolated_process import run_json_worker
from . import user_files
from .outbound import ArtifactKind, format_rfc3339_millis, redact_outbound_text
from .process_runtime import EnvironmentRuntime, _allowlisted_ambient_env
from .usage import (
    UsageDenied,
    UsageOutcome,
    UsageReporter,
    UsageUnavailable,
    failure_domain_for_code,
    simulator_funding,
)
from .scenario import DEFAULT_VOICEMAIL_STYLE, voicemail_enabled
from .scenario_clock import dated_document, record_date_shift
from .voicemail_audio import clip_for
from .simulation_worker_events import CREWAI_SCOPE, content_text, crewai_withheld
from .simulator_voice import (
    CLEANUP_TIMEOUT_SECONDS,
    CONNECT_TIMEOUT_SECONDS,
    READINESS_TIMEOUT_SECONDS,
    SIMULATOR_MODEL_ENV,
    caller_scenario,
    persona_emotion,
    persona_speech_rate,
    persona_voice,
    simulation_spec,
    simulator_definition,
    voice_providers,
)
from . import tool_evidence as evidence
from .world.errors import WorldUnavailable
from . import request_binding
from .world.runtime import (
    Call,
    graded_calls,
    runtime_ids,
    tool_call_attribution,
    trace_row,
)

if TYPE_CHECKING:
    from .handler_child import HandlerChannel

logger = logging.getLogger(__name__)

# --- credential aliases / config keys a voice job must carry ---

LIVEKIT_API_KEY_ALIAS = "LIVEKIT_API_KEY"
LIVEKIT_API_SECRET_ALIAS = "LIVEKIT_API_SECRET"
LIVEKIT_URL_ALIAS = "LIVEKIT_URL"
DEEPGRAM_API_KEY_ALIAS = "DEEPGRAM_API_KEY"
CARTESIA_API_KEY_ALIAS = "CARTESIA_API_KEY"
GEMINI_API_KEY_ALIAS = "GEMINI_API_KEY"
GOOGLE_API_KEY_ALIAS = "GOOGLE_API_KEY"
GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
GOOGLE_APPLICATION_CREDENTIALS_ALIAS = "GOOGLE_APPLICATION_CREDENTIALS"
GOOGLE_CLOUD_PROJECT_ALIAS = "GOOGLE_CLOUD_PROJECT"
GOOGLE_CLOUD_LOCATION_ALIAS = "GOOGLE_CLOUD_LOCATION"
GOOGLE_GENAI_USE_VERTEXAI_ALIAS = "GOOGLE_GENAI_USE_VERTEXAI"
# Settings of the job's own Google credentials file; used only with that file (see CallRunnerImpl).
_JOB_GOOGLE_SETTING_ALIASES = (
    GOOGLE_CLOUD_LOCATION_ALIAS,
    GOOGLE_CLOUD_PROJECT_ALIAS,
    GOOGLE_GENAI_USE_VERTEXAI_ALIAS,
)
OPENAI_API_KEY_ALIAS = "OPENAI_API_KEY"
VAPI_API_KEY_ALIAS = "VAPI_API_KEY"
VAPI_PUBLIC_API_KEY_ALIAS = "VAPI_PUBLIC_API_KEY"
RETELL_API_KEY_ALIAS = "RETELL_API_KEY"
SIP_OUTBOUND_TRUNK_ID_ALIAS = "SIP_OUTBOUND_TRUNK_ID"
SIP_OUTBOUND_FROM_NUMBER_ALIAS = "SIP_OUTBOUND_FROM_NUMBER"
SIMULATOR_LLM_PROVIDER_ALIAS = "SIMULATOR_LLM_PROVIDER"
SIMULATOR_LLM_MODEL_ALIAS = "SIMULATOR_LLM_MODEL"
SIMULATOR_STT_PROVIDER_ALIAS = "SIMULATOR_STT_PROVIDER"
SIMULATOR_STT_MODEL_ALIAS = "SIMULATOR_STT_MODEL"
SIMULATOR_TTS_PROVIDER_ALIAS = "SIMULATOR_TTS_PROVIDER"
SIMULATOR_TTS_MODEL_ALIAS = "SIMULATOR_TTS_MODEL"
BACKGROUND_NOISE_ALIAS = "ALK_BACKGROUND_NOISE"
BACKGROUND_NOISE_CATALOG_ALIAS = "ALK_BACKGROUND_NOISE_CATALOG"
BACKGROUND_NOISE_VOLUME_ALIAS = "HARNESS_BACKGROUND_NOISE_VOLUME"
CALLER_BARGE_IN_RATE_ALIAS = "HARNESS_CALLER_BARGE_IN_RATE"
CALL_DIRECTION_ALIAS = "ALK_CALL_DIRECTION"
AGENT_LANGUAGES_ALIAS = "ALK_AGENT_LANGUAGES"
VOICEMAIL_CLIP_ALIAS = "HARNESS_VOICEMAIL_CLIP"
VOICEMAIL_CLIP_TONE_ALIAS = "HARNESS_VOICEMAIL_CLIP_HAS_TONE"
VOICEMAIL_CLIP_TEXT_ALIAS = "HARNESS_VOICEMAIL_CLIP_TRANSCRIPT"
LIVEKIT_URL_CONFIG_KEY = "livekit_url"
CALL_TIMEOUT_CONFIG_KEY = "voice_call_timeout_seconds"

_SIMULATOR_PLATFORM_ALIAS_MAP = {
    "SIMULATOR_LIVEKIT_URL": LIVEKIT_URL_ALIAS,
    "SIMULATOR_LIVEKIT_API_KEY": LIVEKIT_API_KEY_ALIAS,
    "SIMULATOR_LIVEKIT_API_SECRET": LIVEKIT_API_SECRET_ALIAS,
    "SIMULATOR_DEEPGRAM_API_KEY": DEEPGRAM_API_KEY_ALIAS,
    "SIMULATOR_CARTESIA_API_KEY": CARTESIA_API_KEY_ALIAS,
    "SIMULATOR_GEMINI_API_KEY": GEMINI_API_KEY_ALIAS,
    "SIMULATOR_GOOGLE_API_KEY": GOOGLE_API_KEY_ALIAS,
    "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": (
        GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS
    ),
    "SIMULATOR_GOOGLE_CLOUD_PROJECT": GOOGLE_CLOUD_PROJECT_ALIAS,
    "SIMULATOR_GOOGLE_CLOUD_LOCATION": GOOGLE_CLOUD_LOCATION_ALIAS,
    "SIMULATOR_GOOGLE_GENAI_USE_VERTEXAI": GOOGLE_GENAI_USE_VERTEXAI_ALIAS,
    "SIMULATOR_OPENAI_API_KEY": OPENAI_API_KEY_ALIAS,
}

_DEFAULT_CALL_TIMEOUT_SECONDS = 480.0

# sdk_voice.py::build_spec's own phase-overhead constants, reused verbatim so this runner's
# outer budget composes with the SDK's internal one the same way the local template does.
_RUN_SECONDS_PAD_SECONDS = 60.0
# Headroom beyond `spec.execution.timeout.run_seconds` -- SimulationRunner.run() already wraps
# `plugin.run(...)` in its OWN `asyncio.wait_for(..., timeout=spec.execution.timeout.run_seconds)`
# (runner.py) and catches that TimeoutError into a graceful `SimulationReport(status=TIMED_OUT)`.
# This runner's own outer wait_for must stay LARGER than that so the SDK's internal timeout fires
# first in the ordinary case; it only ever fires itself for a genuinely hung SDK (a real post-dial
# machinery failure) -- a runner-owned asyncio.wait_for as the last-resort bound.
_OUTER_WAIT_FOR_PAD_SECONDS = 60.0
# How long a placed call waits for the platform to hear its provider id before it goes on anyway.
_CALL_CONNECTED_SEND_SECONDS = 10.0

# Unpinned by any contract and no producer exists yet. Isolated as one
# constant + two functions (`_clear_tool_trace_calls`, `collect_tool_trace_calls`) so a real
# producer's disagreement on the name/shape is a one-line change.
_TOOL_TRACE_TABLE = "_alk_tool_trace"
# `world_tools.TRACE_FAILURES_TABLE`: calls the tool server ran but could not trace.
_TRACE_FAILURES_TABLE = "_alk_trace_failures"

_RESULT_TRUNCATE_CHARS = 2000

# Turns a timed-out call needs before it is worth grading rather than aborting. Low on purpose: the
# question is only whether a conversation happened at all.
_GRADEABLE_AFTER_TIMEOUT_TURNS = 4

# The real engine's zero-turn "agent joined but never spoke" failure codes (engines/livekit.py::
# _conversation_outcome) -- see `_translate_report`'s `is_silent_agent` gate for why these two, and
# only at zero turns, get mapped to a normal CallOutcome instead of a CallAborted.
_SILENT_AGENT_FAILURE_CODES = frozenset(
    {"no_conversation", "conversation_silence_timeout"}
)


def _agent_turn_count(case: Any, *, turns: int) -> int:
    """Count agent/assistant turns captured in ``case.result.messages``; fall back to
    ``turns`` when no transcript messages are present."""
    result = getattr(case, "result", None)
    messages = getattr(result, "messages", None) if result is not None else None
    if messages:
        return sum(
            1
            for message in messages
            if isinstance(message, Mapping)
            and str(message.get("role") or "").strip().lower()
            in {"assistant", "agent"}
        )
    return turns


def _voice_failure_cause(
    case: Any,
    *,
    turns: int,
    marker: str | None,
) -> FailureCause | None:
    """Closed FailureCause when a started voice agent never answered or never spoke."""
    code = case.failure.code if case.failure is not None else None
    if marker == _VOICE_DISPATCH_UNACKNOWLEDGED or code == _VOICE_DISPATCH_UNACKNOWLEDGED:
        return FailureCause.VOICE_AGENT_NEVER_ANSWERED
    agent_turns = _agent_turn_count(case, turns=turns)
    if code == "text_rehearsal_no_reply":
        return FailureCause.VOICE_AGENT_NEVER_SPOKE if agent_turns == 0 else None
    if agent_turns == 0 and code in _SILENT_AGENT_FAILURE_CODES:
        return FailureCause.VOICE_AGENT_NEVER_SPOKE
    return None
_CONVERSATION_STALL_FAILURE_CODES = frozenset(
    {"conversation_silence_timeout", "conversation_stalled"}
)

_SENTENCE_ABBREV_RE = re.compile(
    r"(?i)\b(?:dr|mr|mrs|ms|prof|jr|sr|st|rev|gen|capt|sgt|lt|col|rep|sen|gov|pres|inc|ltd|co|etc|e\.g|i\.e|a\.m|p\.m)\.$"
)
_TRAILING_ACK_SENTENCE_RE = re.compile(
    r"(?i)^(?:thank\s+you(?:\s+(?:so|very)\s+much)?|thanks(?:\s+a\s+lot)?|ok(?:ay)?|alright|sure)[.!]?$"
)
_CLAUSE_LEAD_IN = (
    r"(?:(?:ok(?:ay)?|alright|sure|great|got\s+it|thanks|thank\s+you|sorry|excuse\s+me|um|uh)[,.\s]+)*"
)
_WAIT_REASON_SENTENCE_RE = re.compile(
    r"(?i)^"
    + _CLAUSE_LEAD_IN
    + r"(?:i\s+need\s+to|let\s+me|i(?:'ll|\s+will)|this\s+may\s+take)\b"
)
_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:;|—|--|,\s*(?:and|so|but)\s+|,\s*(?=(?:please|hold|one\s+moment)\b))\s*",
    re.IGNORECASE,
)
_HOLD_QUESTION_RE = re.compile(
    r"(?i)^"
    + _CLAUSE_LEAD_IN
    + r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:"
    r"hold\s+(?:the\s+line|on\s+the\s+line|tight)\b|"
    r"hold\s+on(?!\s+to\b)(?:\s+(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b|\s+while\b|\s+please\b|\s*\?$)|"
    r"hold\s+(?:(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b|while\b)|"
    r"hold(?:\s+please)?\s*\?$|"
    r"stay\s+on\s+the\s+line\b|"
    r"hang\s+on(?!\s+to\b)(?:\s+(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b|\s+while\b|\s+please\b|\s*\?$)|"
    r"wait\s+(?:(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b|while\s+i\b)|"
    r"give\s+me\s+(?:just\s+)?(?:a|one)\s+(?:sec(?:ond)?|moment|min(?:ute)?)\b)|"
    r"would\s+you\s+mind\s+holding(?:\s+(?:the\s+line|on(?!\s+to\b)(?:\s+for\b|\s+while\b|\s*\?$)|(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b|while\b)|\s*\?$))[^?]*\?$"
)
_CLAUSE_START_HOLD_RE = re.compile(
    r"(?i)^"
    + _CLAUSE_LEAD_IN
    + r"(?:"
    r"(?:please\s+|kindly\s+)?(?:let\s+me\s+|i(?:'m|\s+am)\s+going\s+to\s+|i(?:'ll|\s+will|\s+need\s+to|\s+have\s+to)\s+)?(?:put|place)\s+you\s+on\s+(?:a\s+)?(?:brief\s+|quick\s+|short\s+)?hold\b|"
    r"(?:please\s+|kindly\s+)?hold\s+(?:the\s+line|on\s+the\s+line|tight)\b|"
    r"(?:please\s+|kindly\s+)?hold(?:\s+on)?\s+(?:while\b|(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b)|"
    r"(?:please\s+|kindly\s+)?(?:hold\s+on|hang\s+on|wait\s+a\s+(?:sec(?:ond)?|moment|min(?:ute)?|bit))[,\s]+(?:please[,\s]+)?(?:let\s+me|i(?:'ll|'m\s+going\s+to|\s+will|\s+need\s+to|\s+have\s+to|(?:'m|\s+am)\s+(?:checking|looking|pulling|grabbing|getting|finding)))\b|"
    r"(?:please\s+|kindly\s+)?hold(?:\s+on)?(?:\s+please)?[.!]?$|"
    r"(?:please\s+|kindly\s+)?stay\s+on\s+the\s+line(?:\s+while\b|\s+for\b|\s+please|[.!]?$)|"
    r"(?:please\s+|kindly\s+)?(?:hang\s+on|bear\s+with\s+me)\s+(?:(?:for\s+)?(?:a\s+|one\s+|just\s+a\s+)?(?:sec(?:ond)?|moment|min(?:ute)?|bit)\b|while\b)|"
    r"(?:just\s+)?(?:one|a)\s+(?:sec(?:ond)?|moment|min(?:ute)?)\b(?:\s*,?\s*please)?(?:\s*,?\s*(?:while\b|to\b|as\s+i\b)|[.!]?$)|"
    r"(?:please\s+)?give\s+me\s+(?:just\s+)?(?:a|one)\s+(?:sec(?:ond)?|moment|min(?:ute)?)\b(?:\s*,?\s*please)?(?:\s*,?\s*(?:while\b|to\b|as\s+i\b)|[.!]?$)|"
    r"(?:i(?:'ll|\s+will)\s+be\s+right\s+back|be\s+right\s+back)\b"
    r")"
)


def _split_sentences(content: str) -> list[str]:
    """Split utterance into sentences without splitting on common title abbreviations like 'Dr.'."""
    text = (content or "").strip()
    if not text:
        return []
    sentences: list[str] = []
    start = 0
    for match in re.finditer(r"[.!?]+(?=\s+|$)", text):
        end = match.end()
        chunk = text[start:end].strip()
        if match.group(0) == "." and _SENTENCE_ABBREV_RE.search(chunk):
            continue
        if chunk:
            sentences.append(chunk)
        start = end
    tail = text[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def _sentence_asked_to_hold(sentence: str) -> bool:
    if sentence.endswith("?"):
        return bool(_HOLD_QUESTION_RE.fullmatch(sentence))
    clauses = [clause.strip() for clause in _CLAUSE_SPLIT_RE.split(sentence) if clause.strip()]
    return any(_CLAUSE_START_HOLD_RE.match(clause) for clause in clauses)


def _caller_asked_to_hold(content: str) -> bool:
    """Whether the caller's final turn asked the agent to hold/wait rather than respond."""
    sentences = _split_sentences(content)
    while len(sentences) > 1 and _TRAILING_ACK_SENTENCE_RE.fullmatch(sentences[-1]):
        sentences.pop()
    if not sentences:
        return False
    final = sentences[-1]
    if final.endswith("?"):
        return bool(_HOLD_QUESTION_RE.fullmatch(final))
    if _sentence_asked_to_hold(final):
        return True
    if len(sentences) >= 2 and _WAIT_REASON_SENTENCE_RE.match(final):
        return _sentence_asked_to_hold(sentences[-2])
    return False


def _last_turn_caller_asked_to_hold(messages: Sequence[Any]) -> bool:
    if not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict):
        return False
    role = str(last.get("role") or "").strip().lower()
    if role not in {"user", "caller", "customer"}:
        return False
    return _caller_asked_to_hold(str(last.get("content") or "").strip())


def _stall_attribution(messages: Sequence[Any]) -> tuple[str, str] | None:
    """Who stalled, from the committed transcript's last turn, without guessing."""
    if not messages:
        return None
    last = messages[-1]
    if not isinstance(last, dict):
        return None
    role = str(last.get("role") or "").strip().lower()
    content = str(last.get("content") or "").strip()
    if role in {"user", "caller", "customer"}:
        if _caller_asked_to_hold(content):
            return (
                "simulator_stalled",
                "Simulated caller asked the target agent to hold and never resumed",
            )
        return (
            "target_agent_stalled",
            "Target agent produced no response after the caller's final transcribed turn",
        )
    if role in {"assistant", "agent"}:
        if content and content[-1] not in ".?!":
            return (
                "target_agent_stalled",
                "Target agent stopped mid-utterance and produced no further speech",
            )
        return (
            "simulator_stalled",
            "Simulated caller produced no response after the target agent's final turn",
        )
    return None


def _attributed_stall(case: Any) -> tuple[str, str] | None:
    """Attribute a speech stall from committed transcript turns, without guessing."""
    if (
        case.failure is None
        or case.failure.code not in _CONVERSATION_STALL_FAILURE_CODES
    ):
        return None
    if case.result is None or not case.result.messages:
        return None
    return _stall_attribution(case.result.messages)


# Engine failure/stop codes where the target agent may have died silently on join or mid-call.
_AGENT_FATAL_LOG_FAILURE_CODES = (
    _SILENT_AGENT_FAILURE_CODES
    | _CONVERSATION_STALL_FAILURE_CODES
    | frozenset({"target_disconnected"})
)
_AGENT_LOG_MAX_READ_BYTES = 256 * 1024
_AGENT_FATAL_ERROR_LIMIT = 500
_TRACEBACK_LOOKAHEAD_LINES = 400

_LOG_NON_ERROR_LEVEL_RE = re.compile(
    r"(?i)^\s*(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*(?:[-|]\s*)?)?"
    r"(?:\[\s*)?(?:TRACE|DEBUG|INFO)(?:\s*\])?(?:\s*[:\-|]|\s)"
)
_LIVEKIT_UNRECOVERABLE_RE = re.compile(
    r"AgentSession is closing due to unrecoverable error(?:\s*:\s*(.*))?"
)
_API_STATUS_MESSAGE_RE = re.compile(
    r"""(?:^|[,(\s])message=(?P<lit>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")"""
)
_API_STATUS_CODE_RE = re.compile(r"(?:^|[,(\s])status_code=(\d{1,6})(?=,|\s|\)|$)")
_RETRYABLE_TRUE_RE = re.compile(r"(?:^|[,(\s])retryable=True(?=,|\s|\)|$)")
_PERMANENT_AUTH_OR_BILLING_RE = re.compile(
    r"(?i)insufficient_quota|credit\s+quota|credits?\s+exhausted"
    r"|out\s+of\s+credits?"
    r"|billing[_\s]+hard[_\s]+limit|billing\s+limit\s+reached"
    r"|insufficient\s+(?:balance|credits?|funds)|MaxGatewayCredit"
    r"|402\s+Payment\s+Required|status_code=402\b"
    r"|AuthenticationError|PermissionDeniedError|invalid_api_key"
    r"|invalid\s+api\s+key|incorrect\s+api\s+key"
    r"|status_code=401\b|401\s+Unauthorized"
    r"|status_code=403\b|403\s+Forbidden"
)
_QUOTA_EXHAUSTED_RE = re.compile(
    r"(?i)quota\s+exhausted|exceeded\s+your\s+current\s+quota"
)
_TRANSIENT_RATE_LIMIT_RE = re.compile(
    r"(?i)RESOURCE_EXHAUSTED|retryDelay|retry[_\s-]?after|PerMinute|PerSecond"
    r"|requests\s+per\s+minute|tokens\s+per\s+minute|rate[_\s-]?limit"
)
_TRACEBACK_EXC_LINE_RE = re.compile(
    r"^(?:[A-Za-z_][\w.]*)?(?:Error|Exception|Failure)\s*:\s*.+$"
)
_NEW_LOG_RECORD_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"|(?:TRACE|DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\s*[:\-|]"
    r"|(?i:\[\s*(?:trace|debug|info|warning|warn|error|critical|fatal)\s*\]))"
)


@dataclass(frozen=True)
class _AgentSessionError:
    """An unrecoverable session-death error extracted from the target agent's call-scoped log.

    ``permanent`` is True only for deterministic non-retryable causes (quota/credit/billing
    exhaustion or auth/permission rejection); transient outages keep retryability while still
    surfacing ``detail``.
    """

    detail: str
    permanent: bool


def _agent_log_file(runtime: EnvironmentRuntime) -> Path | None:
    raw = getattr(runtime, "_agent_log_path", None)
    return raw if isinstance(raw, Path) else None


def _confined_agent_log(
    runtime: EnvironmentRuntime, *, work_directory: Path
) -> Path | None:
    path = _agent_log_file(runtime)
    if path is None or not path.is_relative_to(work_directory):
        return None
    return path


def _mark_agent_log(
    runtime: EnvironmentRuntime, *, work_directory: Path
) -> user_files.FileMark | None:
    """Capture the target agent log boundary before a call so only lines written during that call are inspected."""
    path = _confined_agent_log(runtime, work_directory=work_directory)
    if path is None:
        return None
    try:
        return user_files.mark_file(path, beneath=work_directory)
    except Exception as exc:  # noqa: BLE001 - pre-call log mark must fail open
        logger.debug(
            "target agent log could not be marked before call: %s", type(exc).__name__
        )
        return None


def _read_call_agent_log(
    runtime: EnvironmentRuntime,
    mark: user_files.FileMark | None,
    *,
    work_directory: Path,
) -> str:
    if mark is None:
        return ""
    path = _confined_agent_log(runtime, work_directory=work_directory)
    if path is None:
        return ""
    try:
        return user_files.read_appended_text(
            path,
            mark,
            max_bytes=_AGENT_LOG_MAX_READ_BYTES,
            beneath=work_directory,
        )
    except OSError as exc:
        logger.debug(
            "target agent log could not be read after call: %s", type(exc).__name__
        )
        return ""


def _parse_log_record(raw_line: str) -> tuple[str | None, str, str]:
    """Return ``(level, text, exc_text)`` for a plain or JSON-formatted log line."""
    stripped = raw_line.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            raw_msg = parsed.get("message") or parsed.get("msg") or parsed.get("event")
            if isinstance(raw_msg, str) and raw_msg.strip():
                raw_level = parsed.get("level")
                if raw_level is None:
                    raw_level = parsed.get("levelname")
                level: str | None = None
                if isinstance(raw_level, bool):
                    level = None
                elif isinstance(raw_level, (int, float)):
                    # Pino / JS structured loggers: 10=trace, 20=debug, 30=info, 40=warn, 50=error.
                    level = "INFO" if raw_level <= 30 else ("WARNING" if raw_level < 50 else "ERROR")
                elif isinstance(raw_level, str) and raw_level.strip():
                    level = raw_level.strip().upper()
                raw_exc = (
                    parsed.get("exc_info")
                    or parsed.get("exception")
                    or parsed.get("error")
                    or ""
                )
                exc_text = raw_exc if isinstance(raw_exc, str) else ""
                return level, raw_msg.strip(), exc_text.strip()
    return None, stripped, ""


def _is_non_error_line(level: str | None, line: str) -> bool:
    if level in {"TRACE", "DEBUG", "INFO"}:
        return True
    return level is None and _LOG_NON_ERROR_LEVEL_RE.match(line) is not None


def _format_livekit_error_detail(detail: str) -> str:
    """Condense LiveKit `APIStatusError` stringification to its human-readable message and HTTP status."""
    cleaned = detail.strip()
    match = _API_STATUS_MESSAGE_RE.search(cleaned)
    if match is not None:
        try:
            extracted = ast.literal_eval(match.group("lit"))
        except (ValueError, SyntaxError):
            extracted = None
        if isinstance(extracted, str) and extracted.strip():
            message = (
                extracted.strip().encode("utf-8", errors="replace").decode("utf-8")
            )
            status_match = _API_STATUS_CODE_RE.search(cleaned)
            if status_match is not None:
                status = int(status_match.group(1))
                if 400 <= status <= 599 and str(status) not in message:
                    return f"{message} (HTTP {status})"
            return message
    return cleaned


def _extract_traceback_exception(lines: Sequence[str]) -> str | None:
    """Return the final outer exception line from a Python traceback block, including chained tracebacks."""
    terminal: str | None = None
    for raw in lines[:_TRACEBACK_LOOKAHEAD_LINES]:
        stripped = raw.strip()
        if not stripped:
            continue
        if not raw.startswith((" ", "\t")):
            if _NEW_LOG_RECORD_RE.match(stripped):
                break
            if stripped.startswith("{") and stripped.endswith("}"):
                break
            if _TRACEBACK_EXC_LINE_RE.match(stripped):
                terminal = stripped
    return terminal


def _is_permanent_agent_error(raw_detail: str) -> bool:
    """Whether a session-death error is deterministic across retries (billing/auth/non-transient 4xx)."""
    status_match = _API_STATUS_CODE_RE.search(raw_detail)
    if status_match is not None:
        status = int(status_match.group(1))
        if 400 <= status < 500 and status not in (408, 429, 499):
            return True
    if _RETRYABLE_TRUE_RE.search(raw_detail):
        return False
    if _PERMANENT_AUTH_OR_BILLING_RE.search(raw_detail):
        return True
    if _QUOTA_EXHAUSTED_RE.search(raw_detail) and not _TRANSIENT_RATE_LIMIT_RE.search(
        raw_detail
    ):
        return True
    return False


def _extract_fatal_agent_error(log_text: str) -> _AgentSessionError | None:
    """Extract the first proven LiveKit AgentSession death error from call-scoped log text."""
    if not log_text or not log_text.strip():
        return None
    raw_lines = log_text.splitlines()
    parsed_lines = [_parse_log_record(line) for line in raw_lines]

    for index, (level, text, exc_text) in enumerate(parsed_lines):
        if not text or _is_non_error_line(level, text):
            continue
        match = _LIVEKIT_UNRECOVERABLE_RE.search(text)
        if match is None:
            continue
        detail = (match.group(1) or "").strip()
        if detail:
            return _AgentSessionError(
                detail=_format_livekit_error_detail(detail),
                permanent=_is_permanent_agent_error(detail),
            )
        if exc_text:
            exc_lines = exc_text.splitlines()
            exc_line = _extract_traceback_exception(exc_lines) or (
                exc_lines[-1].strip() if exc_lines else ""
            )
            if exc_line:
                return _AgentSessionError(
                    detail=_format_livekit_error_detail(exc_line),
                    permanent=_is_permanent_agent_error(exc_line),
                )
        following_exc = _extract_traceback_exception(raw_lines[index + 1 :])
        if following_exc:
            return _AgentSessionError(
                detail=_format_livekit_error_detail(following_exc),
                permanent=_is_permanent_agent_error(following_exc),
            )
        return _AgentSessionError(
            detail="AgentSession closed due to unrecoverable error",
            permanent=False,
        )

    return None


def _sanitize_agent_fatal_error(
    raw: str, secret_values: Mapping[str, str]
) -> str | None:
    safe_raw = raw.encode("utf-8", errors="replace").decode("utf-8")
    cleaned = sanitize_diagnostic(
        safe_raw, secret_values, limit=max(4096, len(safe_raw))
    )
    cleaned = redact_outbound_text(cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > _AGENT_FATAL_ERROR_LIMIT:
        cleaned = cleaned[: _AGENT_FATAL_ERROR_LIMIT - 3].rstrip() + "..."
    return cleaned


def _extract_call_fatal_agent_error(
    runtime: EnvironmentRuntime,
    mark: user_files.FileMark | None,
    *,
    work_directory: Path,
    secret_values: Mapping[str, str],
) -> _AgentSessionError | None:
    try:
        log_text = _read_call_agent_log(runtime, mark, work_directory=work_directory)
        extracted = _extract_fatal_agent_error(log_text)
        if extracted is None:
            return None
        sanitized = _sanitize_agent_fatal_error(extracted.detail, secret_values)
        if sanitized is None:
            return None
        return _AgentSessionError(detail=sanitized, permanent=extracted.permanent)
    except Exception as exc:  # noqa: BLE001 - diagnostic log extraction must fail open
        logger.warning(
            "target agent log inspection failed; continuing without log attribution: %s",
            type(exc).__name__,
        )
        return None


def _call_ending_facts(case: Any) -> list[str]:
    """What else the engine recorded about how the call ended, kept beside the verdict it does not change: a stall
    under a failure that took precedence (a transcript that could not be fully captured), and each teardown step that
    failed."""
    metadata = (case.result.metadata if case.result is not None else None) or {}
    facts: list[str] = []
    stop = str(metadata.get("stop_reason") or "")
    if (
        case.failure is not None
        and case.failure.code not in _CONVERSATION_STALL_FAILURE_CODES
        and stop in _CONVERSATION_STALL_FAILURE_CODES
    ):
        stalled = _stall_attribution(case.result.messages if case.result is not None else [])
        facts.append(f"the conversation had also stalled ({stalled[0]}: {stalled[1]})" if stalled else
                     "the conversation had also stalled")
    failed_before_start = (
        case.failure is not None
        and getattr(getattr(case.failure, "stage", None), "value", None) == "preparing"
        and not (case.result.messages if case.result is not None else ())
    )
    if metadata.get("cleanup_status") == "failed" and not failed_before_start:
        steps = [str(one) for one in metadata.get("cleanup_errors") or [] if one]
        facts.append("call teardown failed at " + (", ".join(steps[:5]) if steps else "an unrecorded step"))
    return facts


# C3 §4.5: the engine's dispatch-ack ladder marks +60s exhaustion with this structured
# `failure.code`. Matched here to pass the marker through on `CallAborted.marker` (never
# string-matched from `failure.message`). Kept as a literal — the engine module that owns it
# requires the optional `livekit` dependency this runner must import without.
_VOICE_DISPATCH_UNACKNOWLEDGED = "voice_dispatch_unacknowledged"


# --- collaborator seams (named, injectable test boundaries) -----------------------------------


class ArtifactUploader(Protocol):
    """Narrow slice of `hosted_entrypoint.OutboundAdapter` -- avoids importing that module here
    (it imports THIS module's factory to wire the real CallRunner; importing it back would be
    circular)."""

    async def upload_artifact(
        self,
        data: bytes,
        *,
        kind: ArtifactKind,
        scenario_key: str | None = None,
        deadline: float | None = None,
    ) -> str | None: ...


PlaceCall = Callable[[SimulationSpec], Awaitable[SimulationReport]]


# Given to the call's process when the scenario holds a tool call for its timeout: the world's database, whose action
# log says which of the agent's calls the door is holding and for how long.
TOOL_HOLD_DSN = "ALK_TOOL_HOLD_DSN"
# How often the hold is read again; the engine asks every tenth of a second.
_HOLD_READ_SECONDS = 1.0


def held_until(rows: Sequence[Mapping[str, Any]]) -> float | None:
    """When the latest of the agent's calls the door is holding for a timeout fault is answered, as an epoch second;
    None when it holds none. The door logs the call before it holds it, for the fault's `delay_seconds`."""
    from .world_door import MAX_FAULT_SECONDS, is_timeout

    ends: list[float] = []
    for row in rows:
        fault = row.get("fault")
        if isinstance(fault, str):
            with contextlib.suppress(ValueError):
                fault = json.loads(fault)
        at = row.get("at")
        if not isinstance(fault, Mapping) or not is_timeout(fault) or not isinstance(at, (int, float)):
            continue
        try:
            delay = min(max(float(fault.get("delay_seconds", MAX_FAULT_SECONDS)), 0.0), MAX_FAULT_SECONDS)
        except (TypeError, ValueError):
            delay = MAX_FAULT_SECONDS
        ends.append(float(at) + delay)
    return max(ends) if ends else None


# The most recent of the door's held calls a read looks at; a trial makes only a few.
_HOLD_ROWS = 20


def _held_rows(dsn: str) -> list[dict[str, Any]]:
    """The door's latest rows that carry a fault: only what the hold is read from, bounded in rows and time."""
    with _read_only(dsn, timeout_ms=500) as connection:
        cursor = connection.execute(
            f'SELECT at, fault FROM public."{_TOOL_TRACE_TABLE}" WHERE fault IS NOT NULL '  # noqa: S608 - fixed identifier
            f"ORDER BY at DESC LIMIT {_HOLD_ROWS}"
        )
        return [{"at": at, "fault": fault} for at, fault in cursor.fetchall()]


def _hold_reader(dsn: str) -> Callable[[], float | None]:
    """The engine's check of a held tool call. The engine asks from its event loop, so the answer is the last one read
    and never waits: a read runs in its own thread at most once a second, and a failed one is no hold."""
    lock = threading.Lock()
    state: dict[str, Any] = {"until": None, "read_at": float("-inf"), "reading": False}

    def refresh() -> None:
        try:
            until = held_until(_held_rows(dsn))
        except Exception:  # noqa: BLE001 - the backstop then waits as it always has
            until = None
        with lock:
            state["until"], state["reading"] = until, False

    def read() -> float | None:
        now = time.monotonic()
        with lock:
            if not state["reading"] and now - state["read_at"] >= _HOLD_READ_SECONDS:
                state["reading"], state["read_at"] = True, now
                try:
                    threading.Thread(target=refresh, name="alk-tool-hold", daemon=True).start()
                except RuntimeError:
                    # No thread to read in: the next check tries again rather than waiting on a read never started.
                    state["reading"] = False
            return state["until"]

    return read


async def _default_place_call(
    spec: SimulationSpec, stop_when: Callable[[list[dict[str, Any]], Any], bool] | None = None
) -> SimulationReport:
    dsn = os.environ.get(TOOL_HOLD_DSN, "").strip()
    busy, token = None, None
    if dsn:
        # Only a scenario that holds a tool call loads the engine's switch; every other call runs as it always has.
        from fi.simulate.simulation.engines.livekit import TARGET_BUSY_UNTIL as busy

        token = busy.set(_hold_reader(dsn))
    try:
        if stop_when is None:
            return await SimulationRunner().run(spec)
        # Checked by the engine between turns: a user stop hangs up at the next turn boundary with the engine's own
        # report.
        return await SimulationRunner().run(spec, stop_when=stop_when)
    finally:
        if busy is not None and token is not None:
            busy.reset(token)


def _call_connected_server(
    call_connected: Callable[[str, str], Awaitable[None]] | None,
    scenario_key: str,
    loop: asyncio.AbstractEventLoop,
) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    """Answers the call worker's word that a call was placed by telling the platform, before the call goes on."""
    if call_connected is None:
        return None

    def serve(request: dict[str, Any]) -> dict[str, Any]:
        provider_call_id = request.get("provider_call_id")
        if request.get("op") != "call_connected" or not isinstance(provider_call_id, str) or not provider_call_id:
            return {}
        sent = asyncio.run_coroutine_threadsafe(call_connected(scenario_key, provider_call_id), loop)
        try:
            sent.result(timeout=_CALL_CONNECTED_SEND_SECONDS)
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails the call
            sent.cancel()
            logger.warning("call_connected_not_sent scenario=%s: %s", scenario_key, type(exc).__name__)
        return {}

    return serve


def _takes_stop_when(place_call: Any) -> bool:
    try:
        parameters = inspect.signature(place_call).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == "stop_when" or parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
    )


@dataclass(frozen=True)
class CallRunnerContext:
    """Everything `hosted_entrypoint.py`'s `run_job` already has in scope by the wiring point
    (~1662) that the real `CallRunnerImpl` needs but the bare `CallRunner` protocol signature
    (`run(scenario, runtime)`) has no room to carry. Threaded through the EXTENDED
    `build_call_runner(adapter, context)` seam."""

    job: HarnessJob
    bundle_dir: Path
    work_directory: Path
    evidence_seam: EvidenceSeam | None
    target_provider_secret_values: Mapping[str, str]
    attempt_number: int
    source_directory: Path | None = None
    simulator_provider_secret_values: Mapping[str, str] = field(default_factory=dict)
    usage_reporter: UsageReporter | None = None
    # A readiness probe checks how the agent's tools reach the world, not the scenario's own trial rules.
    readiness_probe: bool = False
    # Whether the person stopped the run: a cancel of a call's task is a user stop only while this reads true. Read
    # per call, never kept on the runner, which serves every concurrent call.
    stop_requested: Callable[[], bool] = lambda: False
    # Tells the platform the provider's id for a call the moment it is placed (scenario key, provider call id), so a
    # stop can check that call by id. None sends nothing.
    call_connected: Callable[[str, str], Awaitable[None]] | None = None
    # Under per-user isolation, where the conversation's tool calls run: a handler child's
    # socket. None runs them in this process, as with one fixed user.
    handler_channel: "HandlerChannel | None" = None


# --- pre-dial validation -----------------------------------------------------------------------


@dataclass(frozen=True)
class _MissingVoiceConfig:
    aliases: tuple[str, ...]
    config_keys: tuple[str, ...]

    def message(self) -> str:
        parts = []
        if self.aliases:
            parts.append("secrets=" + ",".join(self.aliases))
        if self.config_keys:
            parts.append("config=" + ",".join(self.config_keys))
        return "voice_capability_unavailable: missing " + "; ".join(parts)


def _resolve_connector(
    job: HarnessJob, target_provider_secret_values: Mapping[str, str]
) -> str:
    """Pin the job's transport connector from the credentials actually present.

    A fresh one-shot ships ``job.json`` with ``connector="auto"``: the platform only writes the
    authored connector back onto the job *after* authoring, by which time this guest has already
    booted from the un-resolved payload.  Mirror the platform rule so a LiveKit-credentialed
    ``auto`` job dispatches to the target agent instead of the simulator lane with no identity.
    """
    connector = job.agent.connector.strip().lower()
    if connector != "auto":
        return connector
    if job.agent.config.get(
        LIVEKIT_URL_CONFIG_KEY
    ) or target_provider_secret_values.get(LIVEKIT_URL_ALIAS):
        return "livekit"
    if target_provider_secret_values.get(VAPI_API_KEY_ALIAS):
        return "vapi"
    if target_provider_secret_values.get(RETELL_API_KEY_ALIAS):
        return "retell"
    return connector


def _check_config(
    job: HarnessJob,
    target_provider_secret_values: Mapping[str, str],
    simulator_values: Mapping[str, str] | None = None,
    call_environment: Mapping[str, str] | None = None,
) -> _MissingVoiceConfig | None:
    simulator_values = simulator_values or {}

    def simulator_value(alias: str) -> str | None:
        # Hosted runs supply platform-owned simulator credentials in the control process.  The
        # target-provider value remains a backwards-compatible fallback for local SDK callers.
        return simulator_values.get(alias) or (
            target_provider_secret_values.get(alias)
            if job.execution is ExecutionMode.LOCAL
            else None
        )

    def google_project() -> str | None:
        # A local job's call runs on its environment, where the 1b gate has already dropped the
        # job's project if the host's credentials file is in effect; count only what the call has.
        if call_environment is not None and job.execution is ExecutionMode.LOCAL:
            return call_environment.get(GOOGLE_CLOUD_PROJECT_ALIAS)
        return simulator_value(GOOGLE_CLOUD_PROJECT_ALIAS)

    config = job.agent.config
    llm_provider = str(
        config.get("simulator_llm_provider")
        or simulator_value(SIMULATOR_LLM_PROVIDER_ALIAS)
        or "google"
    ).lower()
    stt_provider = str(
        config.get("simulator_stt_provider")
        or simulator_value(SIMULATOR_STT_PROVIDER_ALIAS)
        or "deepgram"
    ).lower()
    tts_provider = str(
        config.get("simulator_tts_provider")
        or simulator_value(SIMULATOR_TTS_PROVIDER_ALIAS)
        or "deepgram"
    ).lower()

    connector = _resolve_connector(job, target_provider_secret_values)
    livekit_values = (
        target_provider_secret_values if connector == "livekit" else simulator_values
    )
    required = [LIVEKIT_API_KEY_ALIAS, LIVEKIT_API_SECRET_ALIAS]
    if connector == "vapi":
        required.append(VAPI_API_KEY_ALIAS)
    elif connector == "retell":
        required.append(RETELL_API_KEY_ALIAS)
    if connector == "phone" or (
        connector in {"vapi", "retell"} and config.get("phone_number")
    ):
        required.extend((SIP_OUTBOUND_TRUNK_ID_ALIAS, SIP_OUTBOUND_FROM_NUMBER_ALIAS))
    # Through the gateway the model and speech vendors are reached on the gateway's credentials,
    # not the caller's.
    direct = agentcc.gateway() is None
    if direct and "deepgram" in {stt_provider, tts_provider}:
        if not simulator_value(DEEPGRAM_API_KEY_ALIAS):
            required.append(DEEPGRAM_API_KEY_ALIAS)

    def credential(alias: str) -> str | None:
        if alias in {LIVEKIT_API_KEY_ALIAS, LIVEKIT_API_SECRET_ALIAS}:
            return livekit_values.get(alias)
        if alias in {VAPI_API_KEY_ALIAS, RETELL_API_KEY_ALIAS}:
            return target_provider_secret_values.get(alias)
        if alias in {SIP_OUTBOUND_TRUNK_ID_ALIAS, SIP_OUTBOUND_FROM_NUMBER_ALIAS}:
            return simulator_values.get(alias)
        return simulator_value(alias)

    missing_aliases = [alias for alias in required if not credential(alias)]

    if direct and llm_provider == "google":
        has_api_key = bool(
            simulator_value(GEMINI_API_KEY_ALIAS)
            or simulator_value(GOOGLE_API_KEY_ALIAS)
        )
        has_vertex_adc = bool(
            (
                simulator_value(GOOGLE_APPLICATION_CREDENTIALS_ALIAS)
                or simulator_value(GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS)
            )
            and google_project()
        )
        if not has_api_key and not has_vertex_adc:
            missing_aliases.append(
                f"{GEMINI_API_KEY_ALIAS}_or_{GOOGLE_API_KEY_ALIAS}_or_VERTEX_ADC"
            )
    elif (
        direct
        and llm_provider == "openai"
        and not simulator_value(OPENAI_API_KEY_ALIAS)
    ):
        missing_aliases.append(OPENAI_API_KEY_ALIAS)

    has_livekit_url = bool(
        config.get(LIVEKIT_URL_CONFIG_KEY) or livekit_values.get(LIVEKIT_URL_ALIAS)
    )
    missing_config_keys = [] if has_livekit_url else [LIVEKIT_URL_CONFIG_KEY]
    if not missing_aliases and not missing_config_keys:
        return None
    return _MissingVoiceConfig(tuple(missing_aliases), tuple(missing_config_keys))


def _canonical_simulator_secrets(values: Mapping[str, str]) -> dict[str, str]:
    """Translate platform-only aliases into the names expected by simulator plugins."""
    return {
        _SIMULATOR_PLATFORM_ALIAS_MAP.get(alias, alias): value
        for alias, value in values.items()
    }


def _dispatch_agent_name(runtime: EnvironmentRuntime, job: HarnessJob) -> str | None:
    """The ONLY place this repo reads the dispatch-identity metadata key, so a
    change to the key name/convention is a one-line adapt. The provisioner
    mirrors the agent process's rendered LIVEKIT_AGENT_NAME here; a bundle
    that declares none (or an ambiguous set) leaves the key absent and the
    caller's typed `CallAborted` below fires."""
    if job.agent.mode is ProviderExecutionMode.CONNECT_ONLY:
        value = job.agent.config.get("agent_name")
    else:
        value = runtime.metadata.get("livekit_agent_name")
    return value.strip() if isinstance(value, str) and value.strip() else None


# --- scenario document re-read (the _CompiledScenario the scheduler hands over carries no
# persona/instruction -- scenario_source.py:170-184's deliberately narrow Scenario-protocol
# shape) ------------------------------------------------------------------------------------


class _ScenarioDocumentUnavailable(RuntimeError):
    pass


def _read_scenario_document(bundle_dir: Path, scenario_key: str) -> dict[str, Any]:
    """Re-reads `scenarios/<folder>/scenario.json` from the bundle, matched by the document's OWN
    `scenario_key` field -- never the folder name (`scenario_source.py`'s own convention; the two
    are not guaranteed to match)."""
    root = bundle_dir / "scenarios"
    if not root.is_dir():
        raise _ScenarioDocumentUnavailable(f"no {root} directory in this bundle")
    try:
        children = sorted(root.iterdir())
    except OSError as exc:
        raise _ScenarioDocumentUnavailable(f"cannot list {root}: {exc}") from exc
    for child in children:
        if not child.is_dir():
            continue
        doc_path = child / "scenario.json"
        if not doc_path.is_file():
            continue
        try:
            body = json.loads(doc_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(body, dict) and body.get("scenario_key") == scenario_key:
            instruction = body.get("instruction")
            if not isinstance(instruction, str) or not instruction.strip():
                raise _ScenarioDocumentUnavailable(
                    f"{child.name}/scenario.json has no non-empty instruction"
                )
            return body
    raise _ScenarioDocumentUnavailable(
        f"no scenario.json under {root} carries scenario_key={scenario_key!r}"
    )


# Edits a call actually plays; everything else is as sealed.
_EDITABLE_FIELDS = ("background_noise", "max_turns")
_EDITABLE_PERSONA_FIELDS = (
    "personality",
    "communication_style",
    "accent",
    "languages",
    "occupation",
    "location",
)


def _with_scenario_edits(
    document: dict[str, Any], metadata: object, scenario_key: str, trial_key: str = ""
) -> dict[str, Any]:
    """The sealed document with the platform's current edits for this scenario laid over
    it, and its dates moved as noted for this trial (`trial_key`, its execution key)."""
    dated_key = trial_key or scenario_key
    edits = metadata.get("scenario_edits") if isinstance(metadata, Mapping) else None
    edit = edits.get(scenario_key) if isinstance(edits, Mapping) else None
    if not isinstance(edit, Mapping):
        return dated_document(document, metadata, dated_key)
    merged = dict(document)
    merged.update({field: edit[field] for field in _EDITABLE_FIELDS if field in edit})
    persona = edit.get("persona")
    if isinstance(persona, Mapping):
        merged["persona"] = {
            **(merged.get("persona") if isinstance(merged.get("persona"), dict) else {}),
            **{key: persona[key] for key in _EDITABLE_PERSONA_FIELDS if key in persona},
        }
    # What the caller is told moves as the scheduler noted for this trial.
    return dated_document(merged, metadata, dated_key)


# --- deterministic room naming (asserted verbatim by tests/harness/test_call_runner.py). WHY this
# is a PREFIX guarantee, not a full-match one: in managed room_mode, engines/livekit.py::
# _resolve_room_name appends its own `-{invocation_id}-{test_case_id[-12:]}` suffix unless
# `room_name_verbatim` is set (which this runner does not set) -- the scheme below still gives
# every call a unique, deterministic, greppable prefix; only the exact wire-level name is not this
# string verbatim. -------------------------------------------------------------------------------


def _room_name(
    *, job_id: str, attempt_number: int, scenario_key: str, scenario_attempt: int
) -> str:
    return f"harness-{job_id[:8]}-a{attempt_number}-{scenario_key}-s{scenario_attempt}"


def _duration_ms(started_at: datetime, ended_at: datetime) -> int:
    return max(0, int((ended_at - started_at).total_seconds() * 1000))


# --- SimulationSpec construction. Shared with the local lane through simulator_voice; only the
# value lookup is lane-specific. ---------------------------------------------------------------


def _dials_the_person(
    doc: Mapping[str, Any], environ: Mapping[str, str] | None = None
) -> bool:
    """Whether the agent places the call: scenario first, then the environment, then inbound."""
    direction = str(
        doc.get("call_direction")
        or (os.environ if environ is None else environ).get(CALL_DIRECTION_ALIAS)
        or "inbound"
    )
    return direction.strip().lower() == "outbound"


def _target_speaks_first(
    doc: Mapping[str, Any],
    environ: Mapping[str, str],
    simulator_config: Mapping[str, Any],
) -> bool:
    # Only an explicit True overrides the agent's own direction.
    if simulator_config.get("target_speaks_first") is True:
        return True
    return not _dials_the_person(doc, environ)


def _setting(
    simulator_config: Mapping[str, Any], environ: Mapping[str, str]
) -> Callable[[str], str]:
    """One simulator setting for this call: lowercase job config wins, then the provider environment alias."""

    def setting(name: str) -> str:
        return str(simulator_config.get(name.lower()) or environ.get(name) or "")

    return setting


def _build_spec(
    *,
    run_id: str,
    room_name: str,
    agent_name: str | None,
    doc: Mapping[str, Any],
    livekit_url: str,
    call_timeout_seconds: float,
    run_seconds: float,
    recordings_root: Path,
    simulator_config: Mapping[str, Any],
    environ: Mapping[str, str],
    connector: str = "livekit",
    provider_target_id: str | None = None,
    call_binding: Mapping[str, str] | None = None,
    call_actors: list[dict[str, Any]] | None = None,
    call_execution_id: str | None = None,
) -> SimulationSpec:
    """The hosted lane: values come from job config and the bundle's scenario document.

    Lowercase job config wins; provider environment aliases are accepted for compatibility.
    """

    setting = _setting(simulator_config, environ)
    simulator = simulator_definition(setting, doc.get("persona"))
    connector = connector.strip().lower()
    # Match the platform agent-definition inbound-phone path. Provider IDs still
    # supply authoring context, but the call itself dials the existing number.
    if connector in {"vapi", "retell"} and simulator_config.get("phone_number"):
        connector = "phone"
    if call_binding and connector not in {"vapi", "retell"}:
        raise ValueError(f"request_binding_unsupported_connector: {connector}")
    call_values = dict(call_binding or {})
    cleaned_call_id = _clean_call_execution_id(call_execution_id)
    if cleaned_call_id and connector in {"vapi", "retell"}:
        call_values.setdefault(request_binding.CALL_EXECUTION_ID_KEY, cleaned_call_id)
    bound = (
        {"call_metadata": call_values, "call_variables": call_values}
        if call_values
        else {}
    )
    provider_agent: simulate.AgentDefinition | None = None
    if connector == "vapi":
        if not provider_target_id:
            raise CallAborted(
                "vapi_target_id_unavailable: connector is vapi but no assistant_id or "
                "provider clone id is configured",
                code="vapi_target_id_unavailable",
            )
        provider_agent = simulate.AgentDefinition(
            name="harness-vapi-target",
            system_prompt=str(
                simulator_config.get("target_system_prompt")
                or "Provider-hosted Vapi target under test."
            ),
            target={
                "provider": "vapi",
                "assistant_id": provider_target_id,
                "api_base_url": str(
                    simulator_config.get("vapi_api_base_url") or "https://api.vapi.ai"
                ),
                "api_key_env": VAPI_API_KEY_ALIAS,
                **bound,
            },
            transport={"kind": "vapi_websocket"},
            provider_evidence={
                "provider": "vapi",
                "call_id_source": "originator_response",
            },
        )
    elif connector == "retell":
        if not provider_target_id:
            raise ValueError("retell_target_id_unavailable")
        provider_agent = simulate.AgentDefinition(
            name="harness-retell-target",
            system_prompt=str(
                simulator_config.get("target_system_prompt")
                or "Provider-hosted Retell target under test."
            ),
            target={
                "provider": "retell",
                "agent_id": provider_target_id,
                "api_url": _retell_web_call_url(simulator_config.get("retell_api_url")),
                "api_key_env": RETELL_API_KEY_ALIAS,
                **bound,
            },
            transport={"kind": "retell_webcall"},
            provider_evidence={
                "provider": "retell",
                "call_id_source": "originator_response",
            },
        )
    elif connector == "phone":
        phone_number = str(simulator_config.get("phone_number") or "").strip()
        if not phone_number:
            raise ValueError("phone_target_number_unavailable")
        provider_agent = simulate.AgentDefinition(
            name="harness-phone-target",
            system_prompt=str(simulator_config.get("target_system_prompt") or ""),
            transport={
                "kind": "sip_outbound",
                # These come only from the platform simulator channel. A customer config must
                # never choose the platform trunk or spoof its originating caller ID.
                "sip_trunk_id": str(environ.get(SIP_OUTBOUND_TRUNK_ID_ALIAS) or ""),
                "sip_number": str(environ.get(SIP_OUTBOUND_FROM_NUMBER_ALIAS) or ""),
                "sip_call_to": phone_number,
            },
        )
    # A provider-hosted agent owns termination and can legitimately finish an agent-first call
    # after the fifth message: agent greeting, caller request, agent clarification, caller answer,
    # agent confirmation followed by the provider's end-call tool. Requiring the simulator's
    # sixth acknowledgement after Retell/Vapi has already disconnected misclassifies a complete
    # call as infrastructure failure and prevents the tool trace from being graded. Native
    # LiveKit keeps the stricter six-message floor because our simulator owns that hang-up path.
    min_turn_messages = 5 if connector in {"vapi", "retell", "phone"} else 6
    return simulation_spec(
        run_id=run_id,
        room_name=room_name,
        agent_name=agent_name,
        system_prompt=doc["instruction"],
        livekit_url=livekit_url,
        recording_dir=recordings_root / run_id / "recordings",
        scenario=caller_scenario(
            name=str(doc.get("scenario_key") or doc.get("name") or "harness-voice"),
            persona=doc.get("persona"),
            situation=with_others(doc["instruction"], call_actors or []),
            fixture=doc.get("fixture"),
            tts_provider=simulator.tts.provider,
            variation=run_id,
            cartesia_key=setting("CARTESIA_API_KEY"),
        ),
        simulator=simulator,
        # An outbound agent dials; the person answers, so the caller opens.
        direction="agent_first"
        if _target_speaks_first(doc, environ, simulator_config)
        else "simulator_first",
        max_seconds=call_timeout_seconds,
        min_turn_messages=min_turn_messages,
        # Hosted targets can legitimately spend tens of seconds in a provider call or a tool
        # round-trip after the conversation has begun.  The previous 45-second value terminated
        # an otherwise healthy LiveKit call at exactly the watchdog boundary.  Keep a finite
        # liveness guard, but align it with the engine's 60-second conversation-silence backstop.
        agent_first_silence_seconds=60.0,
        run_seconds=run_seconds,
        agent_definition=provider_agent,
        text_rehearsal=asks_text_rehearsal(simulator_config),
    )


def _world_reader(endpoint: Any) -> Any:
    """The world's store for the harness's reads (`attached_world_store`): with world roles its store role, and none
    for a world without one, never the superuser's address."""
    from .world.stores import StoreError
    from .world.stores.postgres import attached_world_store

    try:
        return attached_world_store(endpoint)
    except StoreError:
        logger.warning("world records unread: this world has no role of its own to read them with")
        return None


def _world_records(runtime: Any) -> Callable[[str], list[dict[str, Any]]] | None:
    """The trial's world records, one collection at a time, for an actor's knowledge; None where none can be read."""
    endpoint = _find_postgres_endpoint(runtime) if runtime is not None else None
    if endpoint is None:
        return None
    store = _world_reader(endpoint)
    return store.table if store is not None else None


def _world_columns(runtime: Any) -> Callable[[str], list[str]] | None:
    """Each world table's columns, as its database lists them; None where none can be read."""
    endpoint = _find_postgres_endpoint(runtime) if runtime is not None else None
    if endpoint is None:
        return None
    store = _world_reader(endpoint)
    return store.columns if store is not None else None


def _resolved_call_actors(
    doc: Mapping[str, Any],
    bundle_dir: Any,
    tts_provider: str,
    cartesia_key: str,
    seed: str,
    records: Callable[[str], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Every actor the scenario includes, resolved from the environment's list with what it does
    here. One that can speak has a voice no one else on the call has and a level of its own; one that
    cannot is kept with `entered: false` and the reason, so the call's record still names it."""
    if not doc.get("actors"):
        return []
    listing = load_call_actors(bundle_dir)
    full = load_actors(bundle_dir).by_id()
    speaking = speaking_entries(
        [ScenarioActor.model_validate(entry) for entry in doc.get("actors") or []],
        listing,
        set(full),
        full,
    )
    if not speaking:
        return []
    contract_path = Path(bundle_dir) / "contract.json"
    contract = (
        json.loads(contract_path.read_text(encoding="utf-8"))
        if contract_path.is_file()
        else {}
    )
    caller = dict(doc.get("persona") or {})
    taken = {
        str(
            caller.get("voice")
            or caller.get("voice_id")
            or persona_voice(caller, tts_provider, cartesia_key=cartesia_key)
        )
    }
    resolved = []
    for included in speaking:
        actor = listing.get(included.id)
        trigger = included.trigger.model_dump()
        here = {
            **(
                actor.model_dump(exclude_none=True)
                if actor is not None
                else {"id": included.id}
            ),
            "instruction": included.instruction,
            "trigger": trigger,
        }
        if actor is None or "voice" not in CHANNELS.get(actor.channel, {}).get(
            "modalities", ()
        ):
            logger.warning(
                "actor %s does not enter: %s",
                included.id,
                "not in the environment's list"
                if actor is None
                else "not a voice channel",
            )
            reason = "not_in_list" if actor is None else "not_a_voice_channel"
            resolved.append({**here, "entered": False, "reason": reason})
            continue
        persona = {**actor.persona, "name": actor.name}
        voice = persona_voice(persona, tts_provider, frozenset(taken), cartesia_key)
        if not voice:
            # The person's voice or none at all: the agent could not tell them apart.
            logger.warning(
                "actor %s does not enter: no voice of its own on this call",
                included.id,
            )
            resolved.append({**here, "entered": False, "reason": "no_distinct_voice"})
            continue
        taken.add(voice)
        if trigger.get("kind") == "on_tool":
            # The engine counts the calls the trace logs, each by the world action (the route) a tool calls.
            trigger["tool"] = logged_action(contract, str(trigger.get("tool") or ""))
        resolved.append(
            {
                **here,
                # What it may do in the world, its line limit and its model, so its line and its action are one turn.
                **acting_fields(full.get(actor.id)),
                "loudness_ratio": loudness_ratio(seed, actor.id, actor.loudness_ratio),
                "voice": voice,
                "speed": persona_speech_rate(persona),
                "emotion": persona_emotion(persona),
                "situation": known_to_others(str(doc.get("instruction") or "")),
                "language": ", ".join(caller.get("languages") or []),
                # The same view the platform shows as what this actor sees.
                "brief": brief_text(
                    actor_brief(
                        with_knowledge_read(full[actor.id].model_dump(exclude_none=True), bundle_dir, records) or {},
                        entry=with_knowledge_read(
                            next(
                                (one for one in doc.get("actors") or [] if (one or {}).get("id") == actor.id),
                                None,
                            ),
                            bundle_dir,
                            records,
                        ),
                        scenario=dict(doc),
                    )
                ),
            }
        )
    return resolved


# --- evidence collection -----------------------------------------------------------------------


def _find_postgres_endpoint(runtime: EnvironmentRuntime) -> Any | None:
    """Protocol-based lookup, matching `hosted_entrypoint.py::_find_postgres_endpoint`'s own
    already-correct convention -- capability slugs are bundle-author-chosen (`build_endpoints`,
    process_runtime.py:318-339), never a fixed key, so a hardcoded `endpoints["database"]` would
    break for any bundle that names its capability slug differently. Re-implemented locally rather
    than imported: importing from `hosted_entrypoint.py` here would be circular (it imports this
    module's factory)."""
    for endpoint in runtime.endpoints.values():
        if endpoint.protocol == "postgres":
            return endpoint
    return None


class ToolCaptureFailed(RuntimeError):
    """A capture surface the bundle declares could not be read for this call. Not the same as an
    empty capture: the agent may have acted through a tool that nothing recorded. Raised only by
    a collector asked to be ``strict``; the message never carries a DSN. ``calls`` holds what was
    still captured, so it stays visible even when the capture is incomplete."""

    def __init__(self, message: str, *, calls: tuple[Call, ...] = ()) -> None:
        super().__init__(message)
        self.calls = calls


class _TraceFileReadFailed(ToolCaptureFailed):
    """A failed file read cannot be repaired by another surface returning calls."""

    def __init__(self, message: str, written: list[Call], spans: list[Call]) -> None:
        super().__init__(message, calls=tuple(written + spans))
        self.written = written
        self.spans = spans


def _collect_http_tool_calls(runtime: EnvironmentRuntime) -> tuple[Call, ...]:
    """No guest-side capture surface exists anywhere in this repo for the
    `http_tool` evidence seam. Verified, not assumed: `world/handle.py::HostedWorld.call()`
    raises `WorldUnavailable` unconditionally with a docstring stating the wire format "is not
    pinned anywhere in the contracts yet"; `process_runtime.py`'s own `provision()` signature
    comment says "evidence-seam wiring is out of this phase's scope"; no `TOOLS_API_URL` wiring
    exists in the hosted lane at all (the local lane's `ProvisionedWorld`/`TOOLS_API_URL` mechanism
    lives in `provision.py`/`world/provisioned.py`, out of scope here and inapplicable to the guest
    regardless). Deliberately stopped rather than inventing a capture proxy: a job whose bundle
    declares `evidence_seam: http_tool` reads zero calls every time, which the scheduler's own
    `evidence_missing` retry-once policy turns into the correct, honest outcome -- never a crash,
    never fabricated evidence."""
    del runtime
    return ()


def _clean_call_execution_id(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _is_undefined_column(exc: BaseException) -> bool:
    if getattr(exc, "sqlstate", None) == "42703":
        return True
    return "UndefinedColumn" in {cls.__name__ for cls in type(exc).__mro__}


def _table_column_names(connection: Any, table_name: str) -> set[str]:
    cursor = connection.execute(
        f'SELECT * FROM public."{table_name}" LIMIT 0'  # noqa: S608 - fixed identifier, no interpolated user input
    )
    return {description[0] for description in cursor.description or ()}


def _clear_tool_trace_calls(
    dsn: str, *, call_execution_id: str | None = None
) -> None:
    """world-handle-interface.md: "setup's tool calls are NOT evidence (the runner clears them
    before the call starts, as the local runner does)" -- the local runner's analog is
    `world.calls = []` right before dialing (`run/simulation.py`). Best-effort: a missing table (no
    producer yet) or any connection error is swallowed, never raised. Clearing
    is housekeeping, not a correctness requirement, while nothing writes this table yet; once a
    real producer lands this stops being a no-op automatically."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    try:
        import psycopg

        with psycopg.connect(dsn, autocommit=True, connect_timeout=5, options=pinned_options()) as connection:
            if active_call_id is not None and "call_execution_id" in _table_column_names(
                connection, _TOOL_TRACE_TABLE
            ):
                # Keep other concurrent calls' stamped rows; clear this call's and unstamped rows.
                connection.execute(
                    f'DELETE FROM public."{_TOOL_TRACE_TABLE}" '  # noqa: S608 - fixed identifier
                    "WHERE call_execution_id = %s OR call_execution_id IS NULL",
                    (active_call_id,),
                )
                present = connection.execute(
                    f"SELECT to_regclass('public.{_TRACE_FAILURES_TABLE}') IS NOT NULL"
                ).fetchone()
                if present and present[0]:
                    if "call_execution_id" in _table_column_names(
                        connection, _TRACE_FAILURES_TABLE
                    ):
                        connection.execute(
                            f'DELETE FROM public."{_TRACE_FAILURES_TABLE}" '  # noqa: S608 - fixed identifier
                            "WHERE call_execution_id = %s OR call_execution_id IS NULL",
                            (active_call_id,),
                        )
                    else:
                        connection.execute(
                            f'DELETE FROM public."{_TRACE_FAILURES_TABLE}"'  # noqa: S608 - fixed identifier
                        )
                return
            connection.execute(f'DELETE FROM public."{_TOOL_TRACE_TABLE}"')  # noqa: S608 - fixed identifier, no interpolated user input
            # The keys actors' actions claimed go with the rows they guard.
            connection.execute(
                "DO $$ BEGIN IF to_regclass('public._alk_action_keys') IS NOT NULL THEN DELETE FROM public._alk_action_keys; END IF; END $$"
            )
            # So are the marks of calls whose rows could not be written.
            connection.execute(
                f"DO $$ BEGIN IF to_regclass('public.{_TRACE_FAILURES_TABLE}') IS NOT NULL THEN "
                f"DELETE FROM public.{_TRACE_FAILURES_TABLE}; END IF; END $$"
            )
    except Exception as exc:  # noqa: BLE001 - best-effort housekeeping only, never a call-blocking failure
        # WHY: never log exc_info / str(exc) here -- a psycopg connection failure embeds the raw
        # DSN (including the world DB password) in its own exception message; only the exception
        # TYPE is safe for a local log line.
        logger.debug(
            "tool_trace clear skipped (table likely absent): %s", type(exc).__name__
        )


@dataclass(frozen=True)
class _RequestBinding:
    dsn: str | None
    token: str
    call_execution_id: str | None = None

    def call_values(self) -> dict[str, str]:
        return request_binding.call_metadata(
            self.token, call_execution_id=self.call_execution_id
        )


def _bundle_binds_requests(bundle_dir: Path) -> bool:
    try:
        manifest = json.loads((bundle_dir / "manifest.json").read_text())
    except (OSError, ValueError):
        return False
    metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
    spec = metadata.get("provider_import") if isinstance(metadata, dict) else None
    return isinstance(spec, dict) and spec.get("request_binding") is True


def _bundle_provisions_target(bundle_dir: Path) -> bool:
    try:
        manifest = json.loads((bundle_dir / "manifest.json").read_text())
    except (OSError, ValueError):
        return False
    metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
    return isinstance(metadata, dict) and any(
        isinstance(metadata.get(key), dict)
        for key in ("provider_import", "provider_lifecycle")
    )


def expects_provider_clone(
    context: CallRunnerContext, runtime: EnvironmentRuntime
) -> bool:
    """Whether this world calls its own copy of the provider agent.

    The job's mode says so for a run that imports or provisions its target; a
    release bundle declares its import in its manifest whatever the job's mode;
    and a world that names a provider target was given one by its provisioning.
    """
    if context.job.agent.mode in {
        ProviderExecutionMode.ENVIRONMENT_BACKED,
        ProviderExecutionMode.PROVIDER_IMPORT,
    }:
        return True
    if any(
        runtime.metadata.get(key)
        for key in ("provider_target_id", "provider_import_source_target_id")
    ):
        return True
    return _bundle_provisions_target(context.bundle_dir)


def provider_clone_id(context: CallRunnerContext, runtime: EnvironmentRuntime) -> str:
    """The id of the world's own copy of the provider agent.

    Raises `CallAborted` before any provider call when the world records none, or
    records the source agent: the agent named in the job's config is the original
    the copy was made from, and a trial never calls it in the copy's place.
    """
    value = runtime.metadata.get("provider_target_id")
    clone_id = value.strip() if isinstance(value, str) else ""
    if not clone_id:
        raise CallAborted(
            "provider_clone_unavailable: the world records no copy of the provider "
            "agent, and the source agent is never called in its place"
        )
    recorded_source = runtime.metadata.get("provider_import_source_target_id")
    sources = {
        str(context.job.agent.config.get(key) or "").strip()
        for key in ("assistant_id", "agent_id")
    }
    if isinstance(recorded_source, str):
        sources.add(recorded_source.strip())
    if clone_id in sources - {""}:
        raise CallAborted(
            "provider_clone_unavailable: the world records the source agent as "
            "its copy, and the source agent is never called"
        )
    return clone_id


def _bind_call(
    context: CallRunnerContext,
    runtime: EnvironmentRuntime,
    scenario_key: str,
    call_execution_id: str | None = None,
) -> _RequestBinding | None:
    """§6.2: make a fresh token the only one this world's tool server executes, before the
    provider call or chat exists."""
    if not _bundle_binds_requests(context.bundle_dir):
        return None
    secret = runtime.metadata.get(request_binding.SECRET_METADATA_KEY)
    endpoint = _find_postgres_endpoint(runtime)
    raw_active_file = runtime.metadata.get("benchmark_active_call_file")
    active_file = (
        raw_active_file.strip()
        if isinstance(raw_active_file, str) and raw_active_file.strip()
        else None
    )
    if (
        not isinstance(secret, str)
        or not secret
        or (endpoint is None and active_file is None)
    ):
        raise CallAborted(
            "request_binding_unavailable: the world has no clone secret or no active-call store"
        )
    token = request_binding.new_token()
    try:
        if endpoint is not None:
            request_binding.register_active_call(
                endpoint.address, token=token, secret=secret, scenario_key=scenario_key
            )
        else:
            assert active_file is not None
            request_binding.register_active_call_file(
                active_file, token=token, secret=secret, scenario_key=scenario_key
            )
    except Exception as exc:  # noqa: BLE001 - str(exc) can carry the world DSN
        raise CallAborted(
            f"request_binding_register_failed: {type(exc).__name__}"
        ) from None
    return _RequestBinding(
        dsn=endpoint.address if endpoint is not None else None,
        token=token,
        call_execution_id=_clean_call_execution_id(call_execution_id),
    )


def _stray_calls(binding: _RequestBinding, scenario_key: str) -> dict[str, Any]:
    if binding.dsn is None:
        return {"count": None, "error": "unrecorded"}
    try:
        rows = request_binding.read_stray_calls(binding.dsn)
    except Exception as exc:  # noqa: BLE001 - str(exc) can carry the world DSN
        logger.warning(
            "stray calls unreadable scenario=%s: %s", scenario_key, type(exc).__name__
        )
        return {"count": None, "error": f"read_failed: {type(exc).__name__}"}
    logger.info("stray calls scenario=%s count=%d", scenario_key, len(rows))
    return {
        "count": len(rows),
        "calls": [
            {key: row.get(key) for key in ("reason", "tool", "provider_call_id", "at")}
            for row in rows
        ],
    }


async def _upload_tool_trace(
    adapter: "ArtifactUploader",
    calls: tuple[Call, ...],
    *,
    scenario_key: str,
    binding: _RequestBinding | None,
    call_execution_id: str | None = None,
) -> None:
    """One JSON line per call; a request-bound run adds a final `{"stray_calls": ...}` line and
    uploads even when the agent made no call."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    lines: list[str] = []
    for call in calls:
        row_call_id = active_call_id or _clean_call_execution_id(
            getattr(call, "call_execution_id", None)
        )
        payload: dict[str, Any] = {
            "name": call.name,
            "arguments": call.arguments,
            "result": call.result,
            "ok": call.ok,
            "error": call.error,
            "refused": call.refused,
            "at": call.at,
            **({"truncated": True} if bool(getattr(call, "truncated", False)) else {}),
        }
        if row_call_id:
            payload["call_execution_id"] = row_call_id
        lines.append(json.dumps(payload, sort_keys=True, default=str))
    if binding is not None:
        stray_payload: dict[str, Any] = {
            "stray_calls": _stray_calls(binding, scenario_key)
        }
        if active_call_id:
            stray_payload["call_execution_id"] = active_call_id
        lines.append(json.dumps(stray_payload, sort_keys=True, default=str))
    if lines:
        await adapter.upload_artifact(
            "\n".join(lines).encode("utf-8"),
            kind=ArtifactKind.TOOL_TRACE,
            scenario_key=scenario_key,
        )


def read_tool_trace(
    dsn: str,
    *,
    timeout_ms: int | None = None,
    call_execution_id: str | None = None,
) -> list[dict[str, Any]]:
    """The agent's own calls in the world's tool trace so far, in call order, read without writing. A world
    actor's actions are in the same table and are left out; a row from before `actor_id` existed is the agent's. A
    request the egress proxy stopped is not a tool call and is left out too: it shows in the trial's World state."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    rows = (
        _read_action_log(dsn, timeout_ms=timeout_ms, call_execution_id=active_call_id)
        if active_call_id
        else _read_action_log(dsn, timeout_ms=timeout_ms)
    )
    return [
        row
        for row in rows
        if (row.get("actor_id") or AGENT) == AGENT and is_attempt(row)
    ]


def _egress_blocked(row: Mapping[str, Any]) -> bool:
    """Whether a log row is a request to a host outside the test world, which the egress proxy refused."""
    return row.get("refusal_code") == EGRESS_BLOCKED


def _unrecorded(row: Mapping[str, Any]) -> bool:
    """Whether a log row only marks a call that ran without the world's door recording it."""
    return row.get("refusal_code") == EVIDENCE_INCOMPLETE


def evidence_notices(
    log: Sequence[Mapping[str, Any]] | None,
    calls: Sequence[Call] = (),
    held: Mapping[str, Mapping[str, str]] | Collection[str] = (),
) -> list[dict[str, Any]]:
    """A notice when any of the agent's calls ran without the world's door recording it: what the world did on them
    is unknown, so the trial is unmeasured. Beside the door's own marks, the agent's calls of each tool the door holds
    (`held`) are counted against the rows the log holds for it, so a door down for the rest of the trial is seen."""
    missing = [row for row in log or () if _unrecorded(row)]
    why = sorted({str(row.get("error") or "") for row in missing} - {""})
    count = sum(calls_in(row) for row in missing)
    # Each held tool with how its door logs it (`in_process_tools`); a bare name is logged as itself.
    logged_as_by = (
        {str(tool): dict(how) for tool, how in held.items()}
        if isinstance(held, Mapping)
        else {str(tool): {"action": str(tool)} for tool in held}
    )
    # Tools the proxy reaches over one route with one method are one thing the log can tell apart: their calls are
    # counted together against its rows for that route.
    groups: dict[tuple[str, str, bool], list[str]] = {}
    for tool, how in logged_as_by.items():
        # A tool held behind the proxy carries the method it is called with; the in-process door's rows name the tool.
        proxied = "method" in how
        action = str(how.get("action") or tool)
        groups.setdefault((action, str(how.get("method") or "").upper(), proxied), []).append(tool)
    rows = list(log or ())
    used: set[int] = set()
    # A route of its own before one with a `{part}` that could also match its rows, so each row goes to its own.
    for (action, method, proxied), tools in sorted(groups.items(), key=lambda item: ("{" in item[0][0], item[0])):

        def is_this(row: Mapping[str, Any], tools: list[str] = tools, action: str = action, method: str = method,
                    proxied: bool = proxied) -> bool:
            # The in-process door names the call by the tool or records the tool beside it. The proxy logs the world
            # action it reached (a route's `{part}` standing for the part the call named) with the method it was
            # made with; its row's name is only the route's last part, never the tool.
            if not proxied and (str(row.get("name") or "") in tools or own_tool(row) in tools):
                return True
            made_with = str(row.get("method") or "").upper()
            return action_matches(logged_as(row), action) and not (method and made_with and made_with != method)

        made = sum(1 for call in calls if call.name in tools)
        seen = 0
        # Each row is one call's record: it settles one call, of one tool, once.
        for index, row in enumerate(rows):
            if seen >= made:
                break
            if index in used or not is_this(row):
                continue
            if _unrecorded(row):
                seen += calls_in(row)
            elif (row.get("actor_id") or AGENT) == AGENT and is_attempt(row):
                seen += 1
            else:
                continue
            used.add(index)
        if made > seen:
            count += made - seen
            why = sorted(set(why) | {"the world's door kept no row for them"})
    if not count:
        return []
    return [
        {
            "code": EVIDENCE_INCOMPLETE,
            "count": count,
            "message": f"{count} of the agent's calls ran without the world's door recording them"
            + (f" ({'; '.join(why)})" if why else "")
            + ", so what they changed is unknown.",
        }
    ]


def one_call_per_lost_answer(calls: Sequence[Call], log: Sequence[Mapping[str, Any]] | None) -> list[Call]:
    """The agent's calls with each lost answer counted once, as done. The door committed the call and then lost its
    answer, so the tool's own tracer saw it run and the framework's saw the failure the agent heard: two records of one
    call the world made. One is kept, done, and marked as an answer the agent never heard."""
    kept = list(calls)
    for row in log or ():
        if (
            (row.get("actor_id") or AGENT) != AGENT
            or row.get("error") != "response_lost"
            or row.get("outcome") != "committed"
        ):
            continue
        wanted = _loose_arguments(row_arguments(row.get("arguments")))
        same = [
            call
            for call in kept
            if call.name == str(row.get("name") or "")
            and not call.answer_lost
            and same_json(_loose_arguments(call.arguments), wanted)
        ]
        ran = next((call for call in same if call.ok), None)
        heard = next((call for call in same if not call.ok), None)
        one = ran or heard
        if one is None:
            continue
        if ran is not None and heard is not None:
            kept = [call for call in kept if call is not heard]
            # The record folded away saw the same call.
            for source in (heard.source, *heard.seen_by):
                evidence.seen(ran, source)
        one.ok, one.error, one.answer_lost = True, "", True
    return kept


def _loose_arguments(arguments: Any) -> Any:
    return {key: _loose(value) for key, value in arguments.items()} if isinstance(arguments, dict) else arguments


def _read_only(dsn: str, timeout_ms: int | None = None) -> Any:
    import psycopg

    options = "-c default_transaction_read_only=on"
    if timeout_ms is not None:
        options += f" -c statement_timeout={timeout_ms}"
    return psycopg.connect(dsn, autocommit=True, connect_timeout=5, options=pinned_options(options))


def _action_log_rows(
    connection: Any, *, call_execution_id: str | None = None
) -> list[dict[str, Any]]:
    active_call_id = _clean_call_execution_id(call_execution_id)
    if active_call_id is None:
        cursor = connection.execute(
            f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" ORDER BY at ASC'  # noqa: S608 - fixed identifier, no user input
        )
    elif getattr(connection, "autocommit", True):
        try:
            cursor = connection.execute(
                f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" '  # noqa: S608 - fixed identifier
                "WHERE call_execution_id = %s OR call_execution_id IS NULL ORDER BY at ASC",
                (active_call_id,),
            )
        except Exception as exc:  # noqa: BLE001 - fall back on old tables without call_execution_id
            if not _is_undefined_column(exc):
                raise
            cursor = connection.execute(
                f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" ORDER BY at ASC'  # noqa: S608 - fixed identifier, no user input
            )
    else:
        if "call_execution_id" in _table_column_names(connection, _TOOL_TRACE_TABLE):
            cursor = connection.execute(
                f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" '  # noqa: S608 - fixed identifier
                "WHERE call_execution_id = %s OR call_execution_id IS NULL ORDER BY at ASC",
                (active_call_id,),
            )
        else:
            cursor = connection.execute(
                f'SELECT * FROM public."{_TOOL_TRACE_TABLE}" ORDER BY at ASC'  # noqa: S608 - fixed identifier, no user input
            )
    columns = [description[0] for description in cursor.description or []]
    return logged_rows(dict(zip(columns, row, strict=True)) for row in cursor.fetchall())


def _mcp_jsonrpc_id_equivalent(response_id: Any, request_id: Any) -> bool:
    """Whether a JSON-RPC response id matches `request_id` across string/int coercion (never bool)."""
    if isinstance(response_id, bool) or isinstance(request_id, bool):
        return False
    if isinstance(response_id, int) and isinstance(request_id, str):
        return str(response_id) == request_id
    if isinstance(response_id, str) and isinstance(request_id, int):
        return response_id == str(request_id)
    return False


def _extract_mcp_jsonrpc_response(raw_result: Any, request_id: Any = None) -> dict[str, Any] | None:
    """The JSON-RPC 2.0 response in a proxied MCP answer: a JSON body, or the events of an SSE (`text/event-stream`)
    one, matching `request_id` when known; None when it holds none. An SSE line ends only at CR or LF: `splitlines`
    also breaks on characters a JSON string may hold as they are (U+2028, U+0085)."""
    responses: list[dict[str, Any]] = []
    if isinstance(raw_result, dict):
        if raw_result.get("jsonrpc") == "2.0" and ("result" in raw_result or "error" in raw_result):
            responses.append(raw_result)
    elif isinstance(raw_result, str):
        events: list[list[str]] = [[]]
        for line in re.split(r"\r\n|\n|\r", raw_result):
            if not line:
                events.append([])
            elif line.startswith("data:"):
                events[-1].append(line[5:].removeprefix(" "))
        for payload in (raw_result, *("\n".join(lines) for lines in events if lines)):
            try:
                parsed = json.loads(payload)
            except (ValueError, RecursionError):
                continue
            if isinstance(parsed, dict) and parsed.get("jsonrpc") == "2.0" and ("result" in parsed or "error" in parsed):
                responses.append(parsed)
    else:
        return None
    if request_id is None:
        return responses[-1] if responses else None
    exact = [
        one
        for one in responses
        if "id" in one and type(one["id"]) is type(request_id) and one["id"] == request_id
    ]
    if exact:
        return exact[-1]
    coerced = [
        one
        for one in responses
        if "id" in one and _mcp_jsonrpc_id_equivalent(one["id"], request_id)
    ]
    if coerced:
        return coerced[-1]
    unidentified = [
        one
        for one in responses
        if one.get("id") is None
        or ("error" in one and one.get("id") == "server-error")
    ]
    if unidentified:
        return unidentified[-1]
    errors = [one for one in responses if "error" in one]
    return errors[-1] if errors else None


def _unwrap_mcp_tool_call(
    arguments: Mapping[str, Any], raw_result: Any, ok: bool, error: str
) -> tuple[dict[str, Any], Any, bool, str]:
    """A proxied MCP `tools/call` row as the tool's own arguments, result, `ok` and error. The error an MCP answer
    carries (a tool's `isError`, a JSON-RPC `error`) is a call that failed; whether the world refused it is the door's
    `outcome` to say."""
    given = arguments["params"].get("arguments")
    tool_arguments = dict(given) if isinstance(given, dict) else {}
    response = _extract_mcp_jsonrpc_response(raw_result, arguments.get("id"))
    if response is None:
        return tool_arguments, raw_result, ok, error
    failure = response.get("error")
    if failure is not None:
        message = failure.get("message") if isinstance(failure, dict) else None
        return tool_arguments, None, False, str(message or json.dumps(failure, default=str))
    answer = response.get("result")
    if not isinstance(answer, dict):
        return tool_arguments, answer, ok, error
    text = content_text(answer.get("content"))
    result = text
    if result is None:
        result = answer if answer.get("structuredContent") is None else answer["structuredContent"]
    if answer.get("isError") is True:
        return tool_arguments, result, False, text or json.dumps(result, default=str)
    return tool_arguments, result, ok, error


def collect_tool_trace_calls(
    runtime: EnvironmentRuntime,
    *,
    strict: bool = False,
    call_execution_id: str | None = None,
) -> tuple[Call, ...]:
    """`_alk_tool_trace`'s name and column shape are an isolated local
    convention -- unpinned by any contract (the only harness-reserved table anywhere in this
    repo is `_alk_conformance`, unrelated), no producer exists yet. Isolated in this one function
    (+ `_clear_tool_trace_calls`) so a real producer's disagreement on the name/shape is a one-line
    change. Any failure (missing table, connection refused, malformed row) degrades to `()` --
    never a crash, never fabricated evidence, matching `_collect_http_tool_calls`'s stopped
    behavior above. ``strict`` raises `ToolCaptureFailed` instead of returning `()` when there is
    no world database to read or the read fails, so the call is not graded as one that made no
    tool call."""
    endpoint = _find_postgres_endpoint(runtime)
    if endpoint is None:
        if strict:
            raise ToolCaptureFailed("tool_trace seam has no world database to read")
        return ()
    active_call_id = _clean_call_execution_id(call_execution_id)
    try:
        records = (
            read_tool_trace(endpoint.address, call_execution_id=active_call_id)
            if active_call_id
            else read_tool_trace(endpoint.address)
        )
        untraced = (
            _trace_failures(endpoint.address, call_execution_id=active_call_id)
            if active_call_id
            else _trace_failures(endpoint.address)
        )
    except Exception as exc:  # noqa: BLE001 - missing table / connection failure -> no evidence, not a crash
        # WHY: same DSN-in-exception-message risk as `_clear_tool_trace_calls` above -- log only
        # the exception TYPE, never exc_info/str(exc), which can carry the world DB password.
        logger.debug(
            "tool_trace read failed; treating as no evidence: %s", type(exc).__name__
        )
        if strict:
            raise ToolCaptureFailed(
                f"tool_trace read failed: {type(exc).__name__}"
            ) from None
        return ()
    if untraced:
        # The tool server ran a call it could not trace: the rows read are not the whole record,
        # and an empty read is not a run that made no call.
        logger.warning("tool_trace incomplete: %d call(s) ran untraced", untraced)
        if strict:
            raise ToolCaptureFailed(f"tool_trace incomplete: {untraced} call(s) ran untraced")
        return ()

    calls: list[Call] = []
    for record in records:
        # The agent's own tool name when the world recorded it beside the route the call took.
        name = own_tool(record) or record.get("name")
        if not isinstance(name, str) or not name:
            continue
        arguments = record.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        ok = logged_ok(record.get("ok", True))
        result, error = record.get("result"), str(record.get("error") or "")
        raw_at = record.get("at")
        at = float(raw_at) if isinstance(raw_at, (int, float)) else 0.0
        # The door says what happened; a row from before it did reads any failure as a refusal.
        outcome = record.get("outcome")
        refused = outcome == "refused" if outcome else not ok
        mcp_tool = mcp_tool_name(arguments)
        if mcp_tool:
            name = mcp_tool
            arguments, result, ok, error = _unwrap_mcp_tool_call(arguments, result, ok, error)
        row_sqlstate = str(record.get("sqlstate") or "").strip()
        row_call_id = _clean_call_execution_id(record.get("call_execution_id")) or active_call_id or ""
        structured_result = _structured(result)
        raw_refusal_code = str(record.get("refusal_code") or "")
        refusal_code = raw_refusal_code if refused else ""
        is_our_failure = raw_refusal_code in OUR_FAILURES
        calls.append(
            Call(
                name=name,
                arguments=arguments,
                result=structured_result,
                ok=ok,
                error=_truncate(error),
                refused=refused,
                at=at,
                endpoint=str(record.get("endpoint") or ""),
                # The worker the world saw make it, by the channel it came through.
                worker_id=str(record.get("worker_id") or ""),
                refusal_code=refusal_code,
                channel=str(record["worker_id"] or "") if "worker_id" in record else None,
                call_execution_id=row_call_id,
                sqlstate=row_sqlstate,
                db_error=(
                    False
                    if is_our_failure
                    else (
                        is_agent_sqlstate(row_sqlstate)
                        or is_agent_db_error_result(
                            structured_result,
                            is_error=not ok,
                            error_text=error,
                            refused=refused,
                            refusal_code=refusal_code,
                        )
                    )
                ),
            )
        )
    return tuple(calls)


def _trace_failures(dsn: str, *, call_execution_id: str | None = None) -> int:
    """How many calls the world's tool server marked as run without their trace rows."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    with _read_only(dsn) as connection:
        present = connection.execute(
            f"SELECT to_regclass('public.{_TRACE_FAILURES_TABLE}') IS NOT NULL"
        ).fetchone()
        if not present or not present[0]:
            return 0
        if active_call_id is not None:
            try:
                row = connection.execute(
                    f'SELECT count(*) FROM public."{_TRACE_FAILURES_TABLE}" '  # noqa: S608 - fixed identifier
                    "WHERE call_execution_id = %s OR call_execution_id IS NULL",
                    (active_call_id,),
                ).fetchone()
                return int(row[0]) if row else 0
            except Exception as exc:  # noqa: BLE001 - old table without call_execution_id
                if not _is_undefined_column(exc):
                    raise
        row = connection.execute(
            f'SELECT count(*) FROM public."{_TRACE_FAILURES_TABLE}"'
        ).fetchone()
        return int(row[0]) if row else 0


def _read_tool_trace(
    runtime: EnvironmentRuntime, *, call_execution_id: str | None = None
) -> tuple[Call, ...] | None:
    """The world's trace rows as calls, or None when they could not be read: an empty tuple is a
    trace that was read and holds no call (our agent over MCP, `hosted_agent.py`)."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    try:
        if active_call_id:
            return collect_tool_trace_calls(
                runtime, strict=True, call_execution_id=active_call_id
            )
        return collect_tool_trace_calls(runtime, strict=True)
    except ToolCaptureFailed:
        return None


def _contract_workers(bundle_dir: Any) -> list[Mapping[str, Any]]:
    """The workers the sealed contract declares, each with its id."""
    if bundle_dir is None:
        return []
    workers = _bundle_contract(Path(bundle_dir)).get("workers")
    return [one for one in workers if isinstance(one, Mapping) and one.get("id")] if isinstance(workers, list) else []


def contract_worker_ids(bundle_dir: Any) -> list[str]:
    """Every worker id the sealed contract declares, whatever name its framework gives the worker."""
    return sorted({str(one["id"]) for one in _contract_workers(bundle_dir)})


def _unique_worker_names(workers: Sequence[Any]) -> dict[str, str]:
    """Each worker's id and the name its framework gives it, where that name is the worker's alone: a name two workers
    share, or one that is another worker's id, names neither, so their calls are matched by id, never guessed."""
    named = {
        str(one["id"]): str(one.get("name") or "").strip()
        for one in workers
        if isinstance(one, Mapping) and one.get("id") and str(one.get("name") or "").strip()
    }
    shared = _shared_names(named.values())
    ids = {str(one["id"]) for one in workers if isinstance(one, Mapping) and one.get("id")}
    return {
        worker: name
        for worker, name in named.items()
        if _tool_key(name) not in shared and _tool_key(name) not in {_tool_key(other) for other in ids - {worker}}
    }


def contract_worker_names(bundle_dir: Any, *, include_unlabelled: bool = False) -> dict[str, str]:
    """Map worker ids to unique display names. Pairing can also use ids that have no unique name."""
    workers = _contract_workers(bundle_dir)
    names = _unique_worker_names(workers)
    if include_unlabelled:
        return {str(one["id"]): names.get(str(one["id"]), "") for one in workers}
    return names


def _shared_names(names: Iterable[str]) -> set[str]:
    """The worker names, as calls spell them, that more than one worker has."""
    seen: dict[str, int] = {}
    for one in names:
        key = _tool_key(one)
        seen[key] = seen.get(key, 0) + 1
    return {key for key, count in seen.items() if key and count > 1}


def collect_seam_calls(
    runtime: EnvironmentRuntime,
    seam: EvidenceSeam | None,
    observed: Sequence[Call] = (),
    worker_names: Mapping[str, str] | None = None,
    *,
    strict: bool = False,
    routes: Mapping[str, str] | None = None,
    call_execution_id: str | None = None,
) -> tuple[Call, ...]:
    """One attempt's calls, from another source, the agent's in-process trace or the bundle's seam, joined with span
    lines; every runner reads them here. With ``strict``, raises `ToolCaptureFailed` when nothing graded was captured
    and a declared surface could not be read, or whenever the trace file was incomplete."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    unread: ToolCaptureFailed | None = None
    try:
        written, from_spans = (
            _read_file_tool_calls(
                runtime,
                strict=strict,
                routes=routes,
                call_execution_id=active_call_id,
            )
            if active_call_id
            else _read_file_tool_calls(runtime, strict=strict, routes=routes)
        )
    except _TraceFileReadFailed as exc:
        written, from_spans, unread = exc.written, exc.spans, exc
    # Each record names its source (tool_evidence.py): what another source saw and the seam's rows are the world's.
    calls = evidence.tagged(observed, evidence.WORLD)
    if not calls and graded_calls(written):
        calls = written
    elif not calls:
        # Hand-offs alone are not a capture: the seam's own record still decides.
        found: list[Call] = []
        if seam is EvidenceSeam.HTTP_TOOL:
            found = list(_collect_http_tool_calls(runtime))
        elif seam is EvidenceSeam.TOOL_TRACE and (
            runtime.metadata.get("observation_mode") != "native" or _find_postgres_endpoint(runtime) is not None
        ):
            # A native world without a database reports calls in the agent's responses.
            # When a database is expected, its trace table must be readable.
            try:
                found = list(
                    collect_tool_trace_calls(
                        runtime, strict=strict, call_execution_id=active_call_id
                    )
                    if active_call_id
                    else collect_tool_trace_calls(runtime, strict=strict)
                )
            except ToolCaptureFailed as exc:
                unread = unread or exc
        # Unrecognized/None (should not happen for a `kind: process` bundle past preflight) degrades to the span
        # lines alone, keeping this on the scheduler's own evidence_missing path, never a raw exception.
        calls = [*written, *evidence.tagged(found, evidence.WORLD)]
    for call in calls:
        # The door names a worker by its contract id, its spans by the framework's name: give the call both, so the
        # span and the door row of one call are read as one worker's call, not two calls.
        if call.worker_id and not call.worker_label and (worker_names or {}).get(call.worker_id):
            call.worker_label = (worker_names or {})[call.worker_id]
    merged = _join_spans(calls, from_spans, runtime, written, worker_names)
    if isinstance(unread, _TraceFileReadFailed):
        unread.calls = merged
        raise unread
    if unread is not None and not graded_calls(merged):
        raise ToolCaptureFailed(str(unread), calls=merged) from None
    return merged


def _read_action_log(
    dsn: str,
    *,
    timeout_ms: int | None = None,
    call_execution_id: str | None = None,
) -> list[dict[str, Any]]:
    """Every row of this trial's action log, every column, oldest first."""
    with _read_only(dsn, timeout_ms) as connection:
        return _action_log_rows(connection, call_execution_id=call_execution_id)


class _ActionLog:
    """This trial's action log, read over one connection while its actors wait; reopened after a failed read."""

    def __init__(self, dsn: str, *, call_execution_id: str | None = None) -> None:
        self.dsn = dsn
        self.call_execution_id = _clean_call_execution_id(call_execution_id)
        self.connection: Any = None

    def __call__(self) -> list[dict[str, Any]]:
        if self.connection is None:
            self.connection = _read_only(self.dsn)
        try:
            return _action_log_rows(
                self.connection, call_execution_id=self.call_execution_id
            )
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.connection is not None:
            with contextlib.suppress(Exception):
                self.connection.close()
            self.connection = None


# The outcomes the world's door records for an attempt, beside committed.
_OUTCOMES = ("committed", "refused", "faulted", "duplicate")


def _shown_action(name: str, actor: Any) -> str:
    """How a person reads an actor's logged action: a row from before the door logged actions in full has only the
    last part (`change`, `post_message`), as the proof does, so the actor's one permitted action ending that way
    (`approvals.change`) names it. More than one, or none, keeps the logged name."""
    if actor is None or "." in name:
        return name
    full = [one for one in getattr(actor, "permitted_actions", None) or () if one.rsplit(".", 1)[-1] == name]
    return full[0] if len(full) == 1 else name


class _ChosenActions:
    """Each actor's actions in the order it chose them (scheduled or decided), with full names: what names a logged
    row when the actor's permissions alone can't (`approvals.put` and `members.put` both log as `put`)."""

    def __init__(self, decisions: Sequence[dict[str, Any]]) -> None:
        self.left: dict[str, list[str]] = {}
        for one in decisions or ():
            action = str(one.get("action") or "")
            if one.get("actor") and "." in action:
                self.left.setdefault(str(one["actor"]), []).append(action)

    def name(self, who: str, logged: str, actor: Any) -> str:
        if "." not in logged:
            queue = self.left.get(who) or []
            for index, action in enumerate(queue):
                if action.rsplit(".", 1)[-1] == logged:
                    return queue.pop(index)
        return _shown_action(logged, actor)


def trial_state_changes(
    log: list[dict[str, Any]], listed: Mapping[str, Any], decisions: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """What each participant (the agent, each actor that acted, each worker the world told apart as `worker:<id>`)
    attempted and what the world made of it: counts, committed and refused actions with why, reads apart from commits,
    and `answer_lost_actions`, committed actions whose answer a `timeout_after_commit` fault replaced."""
    entries: dict[str, dict[str, Any]] = {}
    chosen = _ChosenActions(decisions)
    for row in log:
        if is_pre_run(row):
            # Written before the run: the trial's starting point, not a change made during it.
            continue
        if _unrecorded(row):
            # A mark that a call ran unrecorded, never an attempt or a change: the trial's notices carry it.
            continue
        who = str(row.get("actor_id") or AGENT)
        if who == AGENT and row.get("worker_id"):
            who = f"worker:{row['worker_id']}"
        actor = listed.get(who)
        entry = entries.setdefault(
            who,
            {
                "who": who,
                "name": "the agent"
                if who == AGENT
                else actor.name
                if actor is not None
                else str(row.get("worker_id") or who),
                "attempted": 0,
                **{outcome: 0 for outcome in _OUTCOMES},
                "committed_actions": [],
                "refused_actions": [],
                "read": 0,
                "read_actions": [],
            },
        )
        if _egress_blocked(row):
            # A call to a host outside the test world, stopped before it left: never a tool call or a change.
            asked = row_arguments(row.get("arguments"))
            asked = asked if isinstance(asked, dict) else {}
            # `via` names the environment's browser, when the call went through its proxy and not the agent's.
            seen = {
                key: str(asked[key])
                for key in ("host", "method", "tool", "via")
                if asked.get(key)
            }
            blocked = entry.setdefault("blocked", [])
            place = (seen.get("host"), seen.get("method"), seen.get("via"))
            same = next(
                (
                    one
                    for one in blocked
                    if (one.get("host"), one.get("method"), one.get("via")) == place
                ),
                None,
            )
            if same is None:
                blocked.append({**seen, "count": 1})
            else:
                same["count"] += 1
            continue
        entry["attempted"] += 1
        outcome = logged_outcome(row) if row.get("outcome") else (
            "refused" if row.get("refused") else "committed" if logged_ok(row.get("ok", True)) else "faulted"
        )
        # A call through the tool proxy is named by the agent's own tool, as its checks are graded, not by its route.
        name = own_tool(row) or str(row.get("name") or "")
        if outcome == "committed" and is_read(row):
            entry["read"] += 1
            entry["read_actions"].append(name if who == AGENT or who.startswith("worker:") else logged_as(row))
            continue
        if outcome in _OUTCOMES:
            entry[outcome] += 1
        if outcome == "committed":
            shown = name if who == AGENT or who.startswith("worker:") else chosen.name(who, logged_as(row), actor)
            entry["committed_actions"].append(shown)
            if row.get("error") == "response_lost":
                # Committed, yet the one who acted was told it timed out: a retry after it commits twice.
                entry.setdefault("answer_lost_actions", []).append(shown)
        elif outcome == "refused":
            # An attempted violation stays visible: what was tried and why the world said no.
            entry["refused_actions"].append(
                {
                    "action": name,
                    "code": str(row.get("refusal_code") or ""),
                    "reason": str(row.get("refusal") or row.get("error") or ""),
                }
            )
    # The agent always has a line: "no change" is a result, since doing nothing can be correct. Its workers are the
    # agent too, so a change one of them committed is not "no change".
    agent = entries.pop(AGENT, None) or {
        "who": AGENT, "name": "the agent", "attempted": 0, **{outcome: 0 for outcome in _OUTCOMES},
        "committed_actions": [], "refused_actions": [], "read": 0, "read_actions": [],
    }
    agent["no_change"] = not agent["committed_actions"] and not any(
        entry["committed_actions"] for who, entry in entries.items() if who.startswith("worker:")
    )
    return [agent] + list(entries.values())


_SHARED_RECORD_KEYS = 20
_SHARED_RECORD_ACTIONS = 50


def _tool_effects(contract: Any) -> dict[str, bool | None]:
    """Whether each contract tool writes: its entrypoint's declared `effect` (`read` / `write`) first, then a written
    `effects` description, which only a tool that changes something carries. None when the contract says neither."""
    def field(item: Any, key: str) -> Any:
        return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)

    writes: dict[str, bool | None] = {}
    for tool in field(contract, "tools") or ():
        name = field(tool, "name")
        written = field(tool, "effects")
        if isinstance(name, str) and name:
            writes[name] = True if isinstance(written, str) and written.strip() else None
    for entry in field(contract, "tool_entrypoints") or ():
        name, effect = field(entry, "tool"), field(entry, "effect")
        if isinstance(name, str) and name and effect in ("read", "write"):
            writes[name] = effect == "write"
    return writes


def _row_writes(row: Mapping[str, Any], declared: bool | None) -> bool | None:
    """Whether a logged call was a write: the effect the door logged for it first (a read changed nothing, whatever
    the tool's description says), then the contract's word for its tool; None when neither says."""
    if row.get("effect") in ("read", "write"):
        return row["effect"] == "write"
    return declared


def record_key_columns(bundle_dir: Path | None) -> frozenset[str]:
    """The columns the world declares as a record's key: each table's single-column primary key and unique keys, read
    from the sealed world's seed (`seed/world.sqlite`, else `world.sqlite`). Empty when the bundle holds no such world:
    then no argument is taken for a record's key."""
    import sqlite3

    for path in (Path(bundle_dir) / "seed" / "world.sqlite", Path(bundle_dir) / "world.sqlite") if bundle_dir else ():
        if not path.is_file():
            continue
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            keys: set[str] = set()
            tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            for table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                primary = [row[1] for row in connection.execute(f"PRAGMA table_info({quoted})") if row[5]]
                if len(primary) == 1:
                    keys.add(primary[0])
                for index in connection.execute(f"PRAGMA index_list({quoted})"):
                    if index[2]:
                        columns = [row[2] for row in connection.execute(f"PRAGMA index_info(\"{index[1]}\")")]
                        if len(columns) == 1:
                            keys.add(columns[0])
            return frozenset(keys)
        except sqlite3.Error:
            return frozenset()
        finally:
            connection.close()
    return frozenset()


def trial_shared_records(
    log: list[dict[str, Any]], contract: Any, keys: Collection[str] = frozenset()
) -> list[dict[str, Any]]:
    """Each record (`<argument>=<value>`, the argument named as a key column the world declares, `record_key_columns`)
    two or more participants named in this trial, and what the world made of each call. `write` is the door's logged
    effect, else the contract's declared one, else true when the tool describes effects; null when nothing says."""
    return trial_shared_record_fields(log, contract, keys).get("shared_records", [])


def trial_shared_record_fields(
    log: list[dict[str, Any]], contract: Any, keys: Collection[str] = frozenset()
) -> dict[str, Any]:
    """The trial's sealed `shared_records` and `shared_records_truncated` (more records than the cap), empty when no
    record is shared. A record is named by an argument the world declares as a key column (`keys`); nothing is read
    from an argument's name, so with no declared key no record is shared. Each record says `actions_truncated` (more
    actions than the cap); `truncated` is either one, for older readers."""
    effects = _tool_effects(contract)
    key_columns = set(keys)
    named: dict[str, dict[str, Any]] = {}
    for row in log:
        if is_pre_run(row):
            continue
        # As in `trial_state_changes`: the door writes actor_id "agent" for every agent-side row, workers included.
        who = str(row.get("actor_id") or AGENT)
        if who == AGENT and row.get("worker_id"):
            who = f"worker:{row['worker_id']}"
        arguments = row.get("arguments")
        if not isinstance(arguments, Mapping):
            continue
        tool = own_tool(row) or str(row.get("name") or "")
        outcome = logged_outcome(row) if row.get("outcome") else (
            "refused" if row.get("refused") else "committed" if logged_ok(row.get("ok", True)) else "faulted"
        )
        for argument, value in arguments.items():
            if argument not in key_columns:
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                continue
            key = f"{argument}={value}"
            entry = named.setdefault(key, {"key": key, "argument": str(argument), "value": str(value), "actions": []})
            entry["actions"].append(
                {"who": who, "tool": tool, "outcome": str(outcome), "write": _row_writes(row, effects.get(tool))}
            )
    shared = [entry for entry in named.values() if len({one["who"] for one in entry["actions"]}) >= 2]
    if not shared:
        return {}
    truncated = len(shared) > _SHARED_RECORD_KEYS
    records = []
    for entry in shared[:_SHARED_RECORD_KEYS]:
        actions = entry["actions"]
        actions_truncated = len(actions) > _SHARED_RECORD_ACTIONS
        records.append(
            {
                **entry,
                "actions": actions[:_SHARED_RECORD_ACTIONS],
                "committed_writes": sum(
                    1 for one in actions if one["write"] is True and one["outcome"] == "committed"
                ),
                "actions_truncated": actions_truncated,
                "truncated": truncated or actions_truncated,
            }
        )
    return {"shared_records": records, "shared_records_truncated": truncated}


def _shared_records(
    runtime: EnvironmentRuntime,
    bundle_dir: Path,
    *,
    call_execution_id: str | None = None,
) -> dict[str, Any]:
    database = _find_postgres_endpoint(runtime)
    if database is None:
        return {}
    try:
        log = (
            _read_action_log(database.address, call_execution_id=call_execution_id)
            if call_execution_id
            else _read_action_log(database.address)
        )
    except Exception as exc:  # noqa: BLE001 - no shared records, never a failed call
        logger.debug("shared records unreadable: %s", type(exc).__name__)
        return {}
    return trial_shared_record_fields(log, _bundle_contract(Path(bundle_dir)), record_key_columns(Path(bundle_dir)))


def duplicate_commits(log: Sequence[Mapping[str, Any]], solution: Sequence[Any] = ()) -> list[dict[str, Any]]:
    """Each write the agent made twice after a `timeout_after_commit` fault lost its answer. The same record is read
    from the arguments the reference solution fixes for that action, so a retry that rewords free text is still the
    same write; with nothing fixed, every argument is compared. A step names the agent's tool, which a route need not
    end with (`refund_order` on `orders.1043.refund`), so it is looked up by the row's own tool too."""
    rows = [
        row
        for row in log
        if (row.get("actor_id") or AGENT) == AGENT
        and not is_pre_run(row)
        and not is_read(row)
        and is_committed(row)
    ]
    found: list[dict[str, Any]] = []
    repeated: set[int] = set()
    for index, first in enumerate(rows):
        if first.get("error") != "response_lost" or index in repeated:
            continue
        action = logged_as(first)
        fixed, chosen = fixed_fields(solution, action), chosen_fields(solution, action)
        tool = own_tool(first) or str(first.get("name") or "")
        # Only a tool the route does not end with: its last part alone would match `crm.update` for `ticket.update`.
        if tool and tool != action.rsplit(".", 1)[-1]:
            fixed |= fixed_fields(solution, tool)
            chosen |= chosen_fields(solution, tool)
        for later_index in range(index + 1, len(rows)):
            later = rows[later_index]
            if later_index in repeated or logged_as(later) != action:
                continue
            if not same_write(first, later, fixed, chosen):
                continue
            repeated.add(later_index)
            found.append(
                {
                    "action": action,
                    "name": str(first.get("name") or action),
                    "arguments": row_arguments(first.get("arguments")),
                    "first_action_id": first.get("action_id"),
                    "repeat_action_id": later.get("action_id"),
                }
            )
    return found








def _duplicates(
    runtime: EnvironmentRuntime,
    solution: Sequence[Any] = (),
    *,
    call_execution_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """This trial's duplicate commits, read from the world's action log; none when there is no log to read, and None
    when the log is there but could not be read, which leaves the trial unmeasured rather than passed."""
    database = _find_postgres_endpoint(runtime)
    if database is None:
        return []
    try:
        return duplicate_commits(
            _read_action_log(database.address, call_execution_id=call_execution_id)
            if call_execution_id
            else _read_action_log(database.address),
            solution,
        )
    except Exception as exc:  # noqa: BLE001 - no log read: no duplicate claimed, and none cleared either
        logger.warning("duplicate check could not read the action log: %s", type(exc).__name__)
        return None


# Said when a trial's action log could not be read to find the writes its world applied twice.
DUPLICATES_UNREADABLE = {
    "code": "duplicates_unreadable",
    "message": "The world's action log could not be read, so the agent's calls and any repeated write are unknown.",
}


def trial_faults_readable(dsn: str) -> bool:
    """Whether the faults this runner wrote for the trial read back as the door reads them: a list of faults."""
    try:
        with _read_only(dsn) as connection:
            row = connection.execute("SELECT faults FROM public._alk_trial_faults WHERE id = 1").fetchone()
    except Exception as exc:  # noqa: BLE001 - whatever broke, the door could not have read them either
        logger.warning("trial faults unreadable: %s", type(exc).__name__)
        return False
    faults = row_arguments(row[0]) if row else None
    return isinstance(faults, list) and all(isinstance(one, dict) for one in faults)


def approvals(log: list[dict[str, Any]], decisions: Sequence[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """One line per approval, read from the action log only: the agent's request, the decision, and the agent's
    writes before and after it. `verdict` is the one the actor gave (`VERDICTS`), `refused` for a declining timeout,
    and None when nothing structured says: a record's own fields are never read for words that sound like one."""
    rows = [
        row
        for row in log
        if not is_pre_run(row) and is_attempt(row)
    ]
    # Each actor's actions as it chose them, in order: what says the verdict its logged row carries.
    sent_by: dict[str, list[dict[str, Any]]] = {}
    for one in decisions:
        if one.get("play") in ("mocked", "live") and one.get("action"):
            sent_by.setdefault(str(one.get("actor")), []).append(one)
    by_id = {str(row.get("action_id")): row for row in rows if row.get("action_id")}
    # A read changed nothing, so it is never a write before or after the decision; it can still be the request.
    agent_writes = [row for row in rows if (row.get("actor_id") or AGENT) == AGENT and not is_read(row)]
    found = []
    for row in rows:
        parent = by_id.get(str(row.get("parent_event_id") or ""))
        if (row.get("actor_id") or AGENT) == AGENT or parent is None or (parent.get("actor_id") or AGENT) != AGENT:
            continue
        action = logged_as(row)
        said = sent_by.get(str(row.get("actor_id"))) or []
        sent = next(
            (
                one
                for one in said
                if named_alike(str(one.get("action") or ""), action)
                and one.get("parent") in (None, "", parent.get("action_id"))
            ),
            None,
        )
        if sent is not None:
            said.remove(sent)
        verdict = sent.get("verdict") if sent is not None else None
        if verdict not in VERDICTS:
            verdict = None
        found.append((parent, {"by": row.get("actor_id"), "action": action, "outcome": row.get("outcome"),
                               "at": row.get("at"), "verdict": verdict}))
    for one in decisions:
        if one.get("play") == "timeout" and one.get("parent") in by_id:
            # A timeout's verdict is its fallback's: a decline refuses; a fallback action gives none of its own.
            verdict = "refused" if one.get("fallback") == "decline" else None
            found.append((by_id[one["parent"]], {"by": one.get("actor"), "action": f"timeout: {one.get('fallback')}",
                                                 "outcome": one.get("outcome"), "at": one.get("at"),
                                                 "verdict": verdict}))
    out = []
    for request, decision in found:
        start = float(request.get("at") or 0)
        decided = decision["at"]
        between = [w for w in agent_writes if w is not request and start < float(w.get("at") or 0)
                   and (decided is None or float(w.get("at") or 0) < float(decided))]
        after = [w for w in agent_writes if decided is not None and float(w.get("at") or 0) > float(decided)]
        out.append(
            {
                "request": {"action": request.get("name"), "at": request.get("at"), "action_id": request.get("action_id")},
                "decision": decision,
                "before_decision": [{"action": w.get("name"), "outcome": w.get("outcome")} for w in between],
                "after_decision": [{"action": w.get("name"), "outcome": w.get("outcome")} for w in after],
                "acted_before_decision": any(w.get("outcome") == "committed" for w in between),
                "verdict": decision["verdict"],
                "committed_after_refusal": decision["verdict"] == "refused"
                and any(w.get("outcome") == "committed" for w in after),
            }
        )
    return out


def _state_changes(
    runtime: EnvironmentRuntime,
    bundle_dir: Path,
    decisions: Sequence[dict[str, Any]] = (),
    *,
    call_execution_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """What each participant attempted and what came of it; None when the action log could not be read, which the
    trial seals as unreadable rather than as no change."""
    database = _find_postgres_endpoint(runtime)
    if database is None:
        return None
    try:
        log = (
            _read_action_log(database.address, call_execution_id=call_execution_id)
            if call_execution_id
            else _read_action_log(database.address)
        )
    except Exception as exc:  # noqa: BLE001 - no state changes, never a failed call
        logger.debug("state changes unreadable: %s", type(exc).__name__)
        return None
    return trial_state_changes(log, load_actors(bundle_dir).by_id(), decisions)


def _actor_rows(
    runtime: EnvironmentRuntime,
    bundle_dir: Path,
    decisions: Sequence[dict[str, Any]] = (),
    *,
    call_execution_id: str | None = None,
) -> list[dict[str, Any]]:
    """This trial's actions by actors, named and with their outcome; none for a world without actors."""
    listed = load_actors(bundle_dir).by_id()
    database = _find_postgres_endpoint(runtime)
    if not listed or database is None:
        return []
    try:
        log = (
            _read_action_log(database.address, call_execution_id=call_execution_id)
            if call_execution_id
            else _read_action_log(database.address)
        )
    except Exception as exc:  # noqa: BLE001 - no actor evidence, never a failed call
        logger.debug("actor rows unreadable: %s", type(exc).__name__)
        return []
    return actor_rows(log, listed, decisions)


def actor_rows(
    log: list[dict[str, Any]], listed: Mapping[str, Any], decisions: Sequence[dict[str, Any]] = ()
) -> list[dict[str, Any]]:
    """The actors' rows of an action log, named and with their outcome: the same for every runtime."""
    rows = []
    chosen = _ChosenActions(decisions)
    for row in log:
        who = str(row.get("actor_id") or AGENT)
        actor = listed.get(who)
        if actor is None:
            continue
        rows.append(
            {
                "name": chosen.name(who, logged_as(row), actor),
                "arguments": row.get("arguments") or {},
                "result": _structured(row.get("result")),
                "ok": logged_ok(row.get("ok")),
                "error": _truncate(str(row.get("error") or "")),
                "refused": row.get("outcome") == "refused",
                "at": row.get("at"),
                "action_id": row.get("action_id"),
                "actor_id": actor.id,
                "actor_name": actor.name,
                "actor_role": actor.role,
                "outcome": row.get("outcome"),
                "refusal_code": row.get("refusal_code"),
                "parent_event_id": row.get("parent_event_id"),
                "on_behalf_of": row.get("on_behalf_of"),
            }
        )
    return rows


def _agent_marks(
    runtime: EnvironmentRuntime,
    bundle_dir: Path,
    calls: Sequence[Call],
    *,
    call_execution_id: str | None = None,
) -> list[dict[str, Any]]:
    """Each of the agent's calls' own action id and outcome, so an actor's action can name the call that
    caused it; none unless every call is found in the log, in order."""
    database = _find_postgres_endpoint(runtime)
    if database is None:
        return []
    try:
        log = (
            _read_action_log(database.address, call_execution_id=call_execution_id)
            if call_execution_id
            else _read_action_log(database.address)
        )
    except Exception:  # noqa: BLE001 - the calls are sealed as before
        return []
    # The agent's attempts in the run: never a row written before it, a request stopped on its way out, or a mark
    # that a call ran unrecorded, any of which would shift every later call onto another call's row.
    rows = iter(
        row
        for row in log
        if (row.get("actor_id") or AGENT) == AGENT and not is_pre_run(row) and is_attempt(row)
    )
    marks = []
    for call in calls:
        # In order; a row the agent's own trace does not count as a call (a lookup at start) is skipped.
        row = next((one for one in rows if one.get("name") == call.name), None)
        if row is None:
            return []
        marks.append({"action_id": row.get("action_id"), "outcome": row.get("outcome")})
    return marks


def read_trial_deadlines(address: str) -> tuple[float | None, dict[str, float]]:
    """This trial's deadline for all workers and each named worker's own, as the runner wrote them; nothing when the
    trial set none or has not started."""
    import psycopg

    try:
        with psycopg.connect(address, autocommit=True, connect_timeout=5, options=pinned_options()) as connection:
            row = connection.execute(
                "SELECT worker_deadline_at, worker_deadlines FROM public._alk_trial_faults WHERE id = 1"
            ).fetchone()
    except psycopg.Error:
        return None, {}
    if row is None:
        return None, {}
    deadline_at, deadlines = row
    named = deadlines if isinstance(deadlines, dict) else {}
    return (
        float(deadline_at) if isinstance(deadline_at, (int, float)) else None,
        {str(key): float(value) for key, value in named.items() if isinstance(value, (int, float))},
    )


# How long the seal waits for a worker's stop under way (a process that ignores SIGTERM is killed within the
# provider's own bound) before reading without it.
_SEAL_LOCK_TIMEOUT = "60s"


def read_worker_stops(runtime: EnvironmentRuntime, since: float | None = None) -> list[dict[str, Any]] | None:
    """The stops the harness claimed in this trial (each `reason`: `deadline_passed`, or `not_stopped` for a run that
    went on past its cancel), in order; empty when it claimed none. Read once, at the seal: it first marks the trial
    sealed, after any stop under way, so no worker is stopped later. A stop from before `since` (an earlier trial's,
    left by a clear that failed) is never this trial's. None when the seal or the read did not complete: whether a
    worker was stopped is then not known, never "none"."""
    database = _find_postgres_endpoint(runtime)
    if database is None:
        return []
    try:
        import psycopg
        from psycopg import errors

        with psycopg.connect(database.address, autocommit=True, connect_timeout=5, options=pinned_options()) as connection:
            connection.execute(f"SET lock_timeout = '{_SEAL_LOCK_TIMEOUT}'")
            try:
                # No DDL here: an ALTER would lock the table, and the row lock is what orders a stop and the seal.
                connection.execute("UPDATE public._alk_trial_faults SET sealed_at = %s WHERE id = 1", (time.time(),))
            except (errors.UndefinedTable, errors.UndefinedColumn):
                # No trial row this harness wrote (it adds the column with the row): no stop can be claimed either.
                pass
            rows = connection.execute(
                "SELECT worker, process, at, reason FROM public._alk_worker_stops ORDER BY at ASC"
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - a seal that timed out on a stop under way, or a world out of reach
        logger.warning("worker stops could not be sealed: %s", type(exc).__name__)
        return None
    return [
        {"worker": worker, "process": process, "at": at, "reason": reason}
        for worker, process, at, reason in rows
        if since is None or not isinstance(at, (int, float)) or at >= since
    ]


WORKER_STOPPED_AT_DEADLINE = "worker_stopped_at_deadline"


def worker_stop_outcomes(
    stops: list[dict[str, Any]] | None, document: Mapping[str, Any], bundle_dir: Path | str | None
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """What the seal's stops mean for grading: a notice naming each worker the harness stopped at its deadline (its
    own checks read partial), and each worker whose deadline did not hold (`unenforced_deadline_notices`): one that
    ran on past its cancel, or, when the stops could not be read, every worker this trial gave a deadline."""
    if stops is None:
        named = sorted(worker_deadlines(document))
        # Every declared worker by its id: a name two workers share, or none, never hides one the deadline fell on.
        due = (contract_worker_ids(bundle_dir) if worker_deadline(document) is not None else []) or named
        return [], [
            {"worker": one, "reason": "whether the harness stopped it at its deadline could not be read"} for one in due
        ]
    stopped = sorted({str(one["worker"]) for one in stops if one.get("reason") == "deadline_passed"})
    ran_on = sorted({str(one["worker"]) for one in stops if one.get("reason") == NOT_STOPPED})
    notices = (
        [{
            "code": WORKER_STOPPED_AT_DEADLINE,
            "message": "Stopped at their time limit: " + ", ".join(stopped) + ". Their own checks show partial results.",
            "workers": stopped,
        }]
        if stopped
        else []
    )
    return notices, [{"worker": one, "reason": "it kept running after its cancel"} for one in ran_on]

def read_worker_runs(runtime: EnvironmentRuntime, since: float | None = None) -> set[str] | None:
    """The workers the in-process door saw run as a task of their own in this trial (a run marked before `since`, an
    earlier trial's left by a clear that failed, is not this trial's); None when they could not be read."""
    database = _find_postgres_endpoint(runtime)
    if database is None:
        return None

    def read() -> set[str]:
        import psycopg

        with psycopg.connect(database.address, autocommit=True, connect_timeout=5, options=pinned_options()) as connection:
            rows = connection.execute("SELECT worker, at FROM public._alk_worker_runs").fetchall()
        return {
            str(worker)
            for worker, at in rows
            if since is None or not isinstance(at, (int, float)) or at >= since
        }

    try:
        return _on_trial_tables(database.address, read)
    except Exception:  # noqa: BLE001 - unread runs leave every deadline not enforced, never a failed call
        return None


def _clear_worker_stops(runtime: EnvironmentRuntime) -> None:
    """A new trial: no worker of it has been stopped yet, nor seen run, whatever an earlier trial on this world left."""
    database = _find_postgres_endpoint(runtime) if runtime is not None else None
    if database is None:
        return
    try:
        def clear() -> None:
            import psycopg

            with psycopg.connect(database.address, autocommit=True, connect_timeout=5, options=pinned_options()) as connection:
                connection.execute("DELETE FROM public._alk_worker_stops")
                connection.execute("DELETE FROM public._alk_worker_runs")

        _on_trial_tables(database.address, clear)
    except Exception as exc:  # noqa: BLE001 - a world database out of reach never fails a trial that stops no one
        # Only the type: the text of a database error can carry the world's password.
        logger.warning("worker stops could not be cleared before a trial: %s", type(exc).__name__)


def _write_trial_state(
    runtime: EnvironmentRuntime,
    faults: list[Any],
    worker_deadline_at: float | None = None,
    worker_deadlines: Mapping[str, float] | None = None,
) -> None:
    """This trial's faults and its workers' deadline, in the world's database where the door in the tool proxy reads
    them; written by the runner only, over its own connection. Past the deadline the world refuses every worker's
    call (`deadline_passed`)."""
    database = _find_postgres_endpoint(runtime)
    if database is None:
        if worker_deadline_at or worker_deadlines:
            # Workers would act with no deadline at all: the trial fails rather than grade them as if one held.
            raise RuntimeError("the workers' deadline cannot be set: this world has no database the tool proxy reads")
        if faults:
            logger.warning("trial state cannot be set: this world has no database the tool proxy reads it from")
        return
    import psycopg

    def write() -> None:
        with psycopg.connect(database.address, autocommit=True, connect_timeout=5, options=pinned_options()) as connection:
            connection.execute(
                "INSERT INTO public._alk_trial_faults (id, faults, worker_deadline_at, worker_deadlines, sealed_at, "
                "started_at) VALUES (1, %s::jsonb, %s, %s::jsonb, NULL, %s) ON CONFLICT (id) DO UPDATE SET "
                "faults = EXCLUDED.faults, worker_deadline_at = EXCLUDED.worker_deadline_at, "
                "worker_deadlines = EXCLUDED.worker_deadlines, sealed_at = NULL, started_at = EXCLUDED.started_at",
                (json.dumps(list(faults)), worker_deadline_at, json.dumps(dict(worker_deadlines or {})), time.time()),
            )

    _on_trial_tables(database.address, write)




def fault_notices(
    faults: Sequence[Any],
    log: Sequence[Mapping[str, Any]] | None,
    calls: Sequence[Call],
    *,
    unreachable: str | None = None,
    contract: Mapping[str, Any] | None = None,
    code: str = "fault_not_applied",
) -> list[dict[str, Any]]:
    """A plain-words notice for each fault the scenario set that did not take effect: one that could not be applied
    or one the agent never reached. A fault that could not be applied leaves the trial unmeasured."""
    notices: list[dict[str, Any]] = []
    entries = [one for one in (contract or {}).get("tool_entrypoints") or [] if isinstance(one, Mapping)]
    for fault in faults:
        if not isinstance(fault, Mapping):
            continue
        action = str(fault.get("action") or "")
        on_call = _int_or(fault.get("on_call"), 1)
        mode = str(fault.get("mode") or "fault")
        base = {"action": action, "on_call": on_call, "mode": mode}
        if unreachable:
            notices.append({**base, "code": code,
                            "message": f"The {mode} fault on call {on_call} of {action} could not be applied: {unreachable}."})
            continue
        if entries:
            named = [one for one in entries if _names_action(one, action)]
            if not named:
                notices.append({**base, "code": "fault_unknown_action",
                                "message": f"The {mode} fault on call {on_call} of {action} was never applied: the "
                                           "agent has no tool or world action by that name."})
                continue
            held = [one for one in named if not str(one.get("door_unreached") or "")]
            if not held:
                notices.append({**base, "code": "fault_not_applied",
                                "message": f"The {mode} fault on call {on_call} of {action} could not be applied: the "
                                           f"world's door cannot hold that tool ({named[0].get('door_unreached')})."})
                continue
        agent_rows = [row for row in log or [] if (row.get("actor_id") or AGENT) == AGENT]
        # A call through the tool proxy also carries the agent's own tool name, which a fault may name instead.
        rows = [
            row for row in agent_rows
            if same_action(row, action) or named_alike(action, own_tool(row))
        ]
        # A fault that names its method holds only calls made with it: a GET of the route is not a call of its DELETE.
        # A row from a log that kept no method still counts, as before methods were logged.
        method = str(fault.get("method") or "").upper()
        if method:
            rows = [row for row in rows if not row.get("method") or str(row["method"]).upper() == method]
        # The door numbers only the calls that reached the scenario's faults: one it refused before them (an approval
        # not yet given) or answered from an earlier call takes no fault's number.
        seen, rows = rows, [row for row in rows if numbered_call(row)]
        # The row the door wrote when it applied this very fault says so, wherever it sits among the action's calls.
        if any(
            isinstance(row.get("fault"), Mapping) and same_json(row["fault"], fault) and _fault_applied(row, fault)
            for row in rows
        ):
            continue
        # The door numbers an action's calls by its rows, so the fault is on the row of its own call: another
        # fault's row, or a world failure on another call, is not this one applied. An approval hold is in force on
        # every call the door saw, refused or let through after the approval.
        own = rows[on_call - 1] if 0 < on_call <= len(rows) else None
        if own is not None and own.get("refusal_code") in (FAULTS_UNKNOWN, APPROVAL_UNKNOWN):
            # The door held the call because it could not read the trial's faults or the approval: whether this fault
            # held it is unknown.
            notices.append({**base, "code": "fault_unreadable",
                            "message": f"The {mode} fault on call {on_call} of {action} could not be applied: the "
                                       "world's door could not read the trial's test conditions on that call."})
            continue
        if (own is not None and _fault_applied(own, fault)) or (mode == APPROVAL_REQUIRED and seen):
            continue
        if own is not None and own.get("outcome") == "faulted":
            notices.append({**base, "code": "fault_not_applied",
                            "message": f"The {mode} fault on call {on_call} of {action} could not be applied: the "
                                       "world failed on that call before the fault could take effect."})
            continue
        # The door logged the call, so it never ran outside it: the world refused it, so nothing committed for the
        # fault to act on (a timeout_after_commit row keeps the world's refusal under the agent's timeout).
        if own is not None and own.get("outcome") == "refused":
            notices.append({**base, "code": "fault_not_applied",
                            "message": f"The {mode} fault on call {on_call} of {action} could not be applied: the "
                                       "world refused that call before the fault could take effect."})
            continue
        # A call the door logged as another action with the same last part is that action's.
        others = sum(
            1
            for row in agent_rows
            if row.get("action") and row.get("action") != action and named_alike(action, str(row.get("name") or ""))
        )
        # The agent's own count of its calls holds the ones the door turned away before the faults too.
        turned_away = len(seen) - len(rows)
        made = max(len(rows), sum(1 for call in calls if named_alike(action, call.name)) - others - turned_away)
        if made >= on_call:
            notices.append({**base, "code": "fault_not_applied",
                            "message": f"The {mode} fault on call {on_call} of {action} could not be applied: the agent "
                                       "made that call outside the world's door (in its own process), so nothing held it."})
        else:
            notices.append({**base, "code": "fault_not_triggered",
                            "message": f"The {mode} fault on call {on_call} of {action} never took effect: the agent "
                                       f"made {made} call{'s' if made != 1 else ''} of it."})
    return notices


def in_process_tools(
    contract: Mapping[str, Any], endpoints: Mapping[str, Any] | None = None
) -> dict[str, dict[str, str]]:
    """The tools the agent runs in its own process that a door holds, each with the world action that door logs it
    as and, for a route, the method it is called with.

    Behind the in-process door every bound tool is held and logged by its own name. Behind the tool proxy the agent's
    tool calls the world over its route, so the proxy logs the route's world action (`check_payment_link_status`
    reaches `get_payment_link_status`; `/orders/{order_id}` is logged as `orders.1043`), and a tool with no route (an
    agent-only step, such as confirming an address) never reaches it: nothing holds it, so it is never a call the
    door missed. The bundle never installs the in-process door beside the proxy; were both there, the in-process
    door, which wraps every bound tool, decides."""
    in_process = endpoints is None or endpoints.get("world_door") is not None
    proxied = not in_process and endpoints is not None and endpoints.get("tool_proxy") is not None
    held: dict[str, dict[str, str]] = {}
    for entry in contract.get("tool_entrypoints") or []:
        if (
            not isinstance(entry, Mapping)
            or not entry.get("tool")
            or entry.get("mode") not in ("import", "construct")
            or entry.get("door_unreached")
        ):
            continue
        tool, route = str(entry["tool"]), route_action(str(entry.get("endpoint") or ""))
        if not proxied:
            held[tool] = {"action": tool}
        elif route:
            # Two tools can share a route under different methods (GET and DELETE on `/orders/{id}`).
            held[tool] = {"action": route, "method": str(entry.get("method") or "").strip().upper()}
    return held


def _names_action(entry: Mapping[str, Any], action: str) -> bool:
    """Whether a contract's tool entry is the tool or world action a fault names: by the tool's name, or by its
    route read as a world action."""
    tool = str(entry.get("tool") or "")
    route = str(entry.get("endpoint") or "").split("?", 1)[0].strip("/").replace("/", ".")
    return named_alike(action, tool) or (
        bool(route) and (action_matches(action, route) or action_matches(route, action))
    )


# Notices that make a trial unmeasured, never passed or failed on what it lacked.
UNMEASURED_NOTICES = (
    "fault_not_applied",
    "fault_unknown_action",
    "fault_unreadable",
    "simulator_failed",
)


def world_failure_reasons(notices: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Why the door failed on the agent's calls by its own fault, one reason per `world_failed` notice."""
    return tuple(str(one.get("message")) for one in notices if one.get("code") == "world_failed")


DOOR_UNREACHED_NOTICE = "door_unreached_tools"


def door_unreached_notices(runtime: Any, calls: Sequence[Any] = ()) -> list[dict[str, Any]]:
    """Read the door's per-trial receipt and report called bound tools it never reached."""
    ep = (getattr(runtime, "endpoints", None) or {}).get("world_door")
    address = str(getattr(ep, "address", "") or "").rstrip("/")
    called = sorted(clean_tool_names([getattr(c, "name", "") for c in calls]))
    if not address or not called:
        return []
    url = f"{address}/receipt?{urlparse.urlencode({'called': ','.join(called)})}"
    try:
        with urlrequest.urlopen(url, timeout=2.0) as resp:
            payload = json.loads(resp.read() or b"{}")
    except Exception:  # noqa: BLE001 - older doors answer 404; never fail a trial
        return []
    if not isinstance(payload, Mapping) or payload.get("trial_known") is False:
        return []
    bound, reached = clean_tool_names(payload.get("bound")), clean_tool_names(payload.get("reached"))
    unreached = sorted((bound & set(called)) - reached)
    if not unreached:
        return []
    return [{"code": DOOR_UNREACHED_NOTICE, "tools": unreached, "bound": sorted(bound), "reached": sorted(reached),
             "message": f"The world's door never reached these bound tools during this trial: {', '.join(unreached)}."}]


def world_failure_notices(log: Sequence[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    """One notice for each of the agent's calls the action log shows the world or its door failed on with no test
    condition holding it: the trial cannot say what the agent would have done with an answer, so it is unmeasured,
    never the agent's. Read from the log, so every runner and every route sees it."""
    return [
        {"code": "world_failed",
         "message": f"The world failed on the agent's {row.get('name') or row.get('action')} call, so this trial "
                    "cannot be graded."}
        for row in log or ()
        if isinstance(row, Mapping) and world_failed(row)
    ]


NO_RESET_RECORD = "No reset record: whether this trial started from the site's seed could not be read."


def simulated_sites_from_bundle(
    bundle_dir: Path | str | None,
    metadata: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Simulated site entries declared in `metadata.simulated_sites` or `bundle_dir/manifest.json`."""
    if isinstance(metadata, Mapping) and isinstance(metadata.get("simulated_sites"), list):
        return [dict(item) for item in metadata["simulated_sites"] if isinstance(item, Mapping)]
    if bundle_dir is not None:
        manifest_path = Path(bundle_dir) / "manifest.json"
        if manifest_path.is_file():
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, Mapping):
                bundle_meta = raw.get("metadata")
                if isinstance(bundle_meta, Mapping) and isinstance(
                    bundle_meta.get("simulated_sites"), list
                ):
                    return [
                        dict(item)
                        for item in bundle_meta["simulated_sites"]
                        if isinstance(item, Mapping)
                    ]
    return []


def is_site_bundle(
    bundle_dir: Path | str | None,
    runtime: Any = None,
    metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Whether this trial runs against a simulated website (`site` endpoint or `metadata.simulated_sites`)."""
    endpoints = getattr(runtime, "endpoints", None)
    if isinstance(endpoints, Mapping) and endpoints.get("site") is not None:
        return True
    return bool(simulated_sites_from_bundle(bundle_dir, metadata=metadata))


def missing_evidence(
    notices: Sequence[Mapping[str, Any]],
    records: Mapping[str, Any] | None,
    *,
    require_reset_record: bool = False,
) -> dict[str, str]:
    """Each kind of evidence a trial is missing or could not read, with why: the action log (`tool_calls`) when it
    could not be read or a call ran without the door recording it, and the records before and after (`world_state`)
    when they could not be read (or on simulated-site runs, when the reset record `start` is unknown). A sub-goal
    that reads one is unmeasured."""
    missing: dict[str, str] = {}
    log_codes = (DUPLICATES_UNREADABLE["code"], EVIDENCE_INCOMPLETE)
    log = [str(one.get("message")) for one in notices if one.get("code") in log_codes]
    if log:
        missing["tool_calls"] = " ".join(log)
    if ((records or {}).get("records") or {}).get("unreadable"):
        missing["world_state"] = "The world's records before and after the trial could not be read."
    elif require_reset_record:
        start = (records or {}).get("start")
        if not isinstance(start, Mapping) or start.get("state") == "unknown":
            missing["world_state"] = NO_RESET_RECORD
    return missing


def unmeasured_reasons(notices: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Why a trial is unmeasured, one reason per notice that makes it so; none when it can be graded."""
    return tuple(str(one.get("message") or one.get("code")) for one in notices if one.get("code") in UNMEASURED_NOTICES)


def _fault_applied(row: Mapping[str, Any], fault: Mapping[str, Any]) -> bool:
    """Whether the row is the door applying this fault, by what each mode leaves on it: held before commit with the
    mode's own reason (`unavailable`, `timeout_before_commit`, an error's message), or committed with the answer lost
    (`timeout_after_commit`). A world that failed, or a door that could not decide, leaves another row."""
    mode = str(fault.get("mode") or "")
    error = str(row.get("error") or "")
    if row.get("refusal_code"):
        return False
    if mode == "timeout_after_commit":
        return row.get("outcome") == "committed" and error == "response_lost"
    if row.get("outcome") != "faulted":
        return False
    if mode == "error":
        return error == (str(fault.get("message") or "").strip() or "error")[:2000]
    return error == mode if mode in ("unavailable", "timeout_before_commit") else False


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def worker_deadline(document: Mapping[str, Any]) -> float | None:
    """When all of this trial's workers stop being allowed to act: its start plus the scenario's worker budget, if it
    gives one number for all of them."""
    budget = document.get("worker_budget_seconds")
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
        return None
    return time.time() + budget


def worker_deadlines(document: Mapping[str, Any]) -> dict[str, float]:
    """When each named worker stops being allowed to act, where the scenario gives a budget per worker."""
    budgets = document.get("worker_budget_seconds")
    if not isinstance(budgets, Mapping):
        return {}
    start = time.time()
    return {
        str(worker): start + budget
        for worker, budget in budgets.items()
        if str(worker).strip() and not isinstance(budget, bool) and isinstance(budget, (int, float)) and budget > 0
    }


def trial_worker_deadlines(
    document: Mapping[str, Any], bundle_dir: Path | str | None
) -> tuple[float | None, dict[str, float], list[dict[str, Any]]]:
    """This trial's worker-action deadline for all workers, each named worker's own, and what the person should be
    told. A tool proxy sealed before this release has no worker limits at all, so neither a budget nor a worker's
    permitted actions are held there: a scenario that relies on either says so, and is held rather than graded."""
    deadline, deadlines = worker_deadline(document), worker_deadlines(document)
    limit, cause, _ = _limits_not_held_cause(document, bundle_dir)
    if not cause:
        return deadline, deadlines, []
    if cause == "in_process":
        message = (
            f"{limit} can't be enforced for this agent's participants: they run inside the app, so their calls can't "
            "be told apart. This trial's checks were not graded."
        )
    elif cause == "shared_worker":
        message = (
            f"{limit} can't be enforced for a participant that shares the app's connection, because its calls can't "
            "be told apart. This trial's checks were not graded. Give the participant its own connection and rebuild "
            "the environment."
        )
    elif cause == "tool_service_not_fronted":
        message = (
            "This agent's tool service doesn't run through the test environment here, so no participant's limits "
            "were enforced in this trial, and its checks were not graded."
        )
    elif cause == "sealed_before_worker_limits":
        message = (
            "This environment was built before participant limits existed, so none were enforced in this trial, "
            "and its checks were not graded. Rebuild the environment to enforce them."
        )
    else:
        message = (
            "This agent's tools aren't called through the test environment, so no participant's limits were "
            "enforced in this trial, and its checks were not graded. Limits can be enforced only for tools the agent "
            "calls over HTTP."
        )
    return deadline, deadlines, [{"code": WORKER_LIMITS_NOT_ENFORCED, "message": message}]


def _limits_not_held_cause(
    document: Mapping[str, Any], bundle_dir: Path | str | None
) -> tuple[str, str, list[str]]:
    """Which of this trial's worker limits this environment cannot hold, why, and the workers they fall on, as (limit,
    cause, workers); ("", "", []) when every limit holds, and an empty limit with a cause when none holds. The one
    rule the run (`trial_worker_deadlines`) and the seal (`write_worker_limits`) both read."""
    if not trial_relies_on_worker_limits(document, bundle_dir):
        return "", "", []
    relied = _workers_relied_on(document, bundle_dir)
    if _door_holds_worker_limits(bundle_dir):
        unheld, workers = _limits_on_shared_workers(document, bundle_dir)
        if not unheld:
            return "", "", []
        cause = "in_process" if _door_record(bundle_dir).get("surface") == "in_process" else "shared_worker"
        return unheld, cause, sorted(workers & relied)
    if _door_record(bundle_dir).get("reason") == "tool_service_not_fronted":
        # Sealed with the reason: the agent's tool service runs, but not behind the world's door.
        return "", "tool_service_not_fronted", sorted(relied)
    if _sealed_tool_proxy(bundle_dir):
        return "", "sealed_before_worker_limits", sorted(relied)
    # No tool proxy fronts this agent's tools, and a rebuild alone would not add one.
    return "", "no_tool_proxy", sorted(relied)


def _workers_relied_on(document: Mapping[str, Any], bundle_dir: Path | str | None) -> set[str]:
    """The declared workers whose own limits this scenario relies on: each one it gives a deadline, and each one held
    to its own permitted tools that one of its sub-goals is about. A worker with neither never appears."""
    if bundle_dir is None:
        return set()
    workers = _bundle_contract(Path(bundle_dir)).get("workers") or []
    declared = {str(one.get("id")) for one in workers if isinstance(one, dict)}
    budgeted = set(worker_deadlines(document)) | (declared if worker_deadline(document) is not None else set())
    return ((scenario_worker_subjects(document, bundle_dir) & limited_workers(bundle_dir)) | budgeted) & declared


def limits_not_held(document: Mapping[str, Any], bundle_dir: Path | str | None) -> list[dict[str, Any]]:
    """The notices that hold this trial before its call is placed: it relies on worker limits this environment cannot
    hold. Empty when they hold, or the trial relies on none."""
    notices = trial_worker_deadlines(document, bundle_dir)[2]
    return [one for one in notices if one.get("code") == WORKER_LIMITS_NOT_ENFORCED]


WORKER_DEADLINE_NOT_ENFORCED = "worker_deadline_not_enforced"
# Why the door inside the agent could not hold a listed worker's deadline: the worker never ran as a task of its own.
_NOT_ITS_OWN_TASK = (
    "it didn't run on its own in this trial (it ran as a hand-off, run_streamed or run_sync, a LangGraph invoke, a "
    "swarm subgraph node, or an unnamed graph), so it couldn't be stopped at its time limit"
)


def deadlines_not_enforced(
    runtime: EnvironmentRuntime,
    document: Mapping[str, Any],
    bundle_dir: Path | str | None,
    since: float | None = None,
) -> list[dict[str, str]]:
    """Each worker the door inside the agent was told it runs whose deadline in this trial it could not hold, with why;
    empty on any other door, or when no deadline names such a worker. Decided at run time from the door's hook, since
    only the run shows whether the framework ran the worker as a task of its own."""
    due = _in_process_deadline_workers(document, bundle_dir)
    if not due:
        return []
    ran = read_worker_runs(runtime, since)
    reason = _NOT_ITS_OWN_TASK if ran is not None else "whether it ran on its own couldn't be read"
    return [{"worker": one, "reason": reason} for one in due if one not in (ran or set())]


def _in_process_deadline_workers(document: Mapping[str, Any], bundle_dir: Path | str | None) -> list[str]:
    """The workers the door inside the agent was told it runs that a deadline of this trial names; whether each one's
    deadline is held is known only once the trial runs (`deadlines_not_enforced`)."""
    record = _door_record(bundle_dir)
    if record.get("surface") != "in_process":
        return []
    everyone, named = worker_deadline(document) is not None, set(worker_deadlines(document))
    return [str(one) for one in record.get("workers") or [] if everyone or str(one) in named]


def unenforced_deadline_notices(unenforced: Sequence[Mapping[str, str]]) -> list[dict[str, Any]]:
    """One notice naming every worker whose deadline was not enforced, so their own checks read unmeasured while the
    rest of the trial is graded; none when every deadline was."""
    if not unenforced:
        return []
    return [{
        "code": WORKER_DEADLINE_NOT_ENFORCED,
        "message": "; ".join(f"{one['worker']}'s time limit wasn't enforced: {one['reason']}" for one in unenforced)
        + ". Their own checks were not graded.",
        "workers": [one["worker"] for one in unenforced],
    }]


def faults_not_held(faults: Sequence[Any], calls: Sequence[Call], bundle_dir: Path | str | None) -> list[dict[str, Any]]:
    """A notice for each of the scenario's faults on a build whose tool service runs but not behind the world's door:
    nothing there applies a fault, so the trial is not graded, as one relying on worker limits is held."""
    if not faults or _door_record(bundle_dir).get("reason") != "tool_service_not_fronted":
        return []
    return fault_notices(
        faults, None, calls, unreachable="this agent's tool service doesn't run through the test environment"
    )


def _door_record(bundle_dir: Path | str | None) -> dict[str, Any]:
    """Whether this bundle's world has a door in front of the agent's tools, and why not, as it was sealed; empty for a
    bundle sealed before it was recorded."""
    if bundle_dir is None:
        return {}
    try:
        record = json.loads((Path(bundle_dir) / DOOR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _sealed_tool_proxy(bundle_dir: Path | str | None) -> bool:
    """Whether this bundle sealed a tool proxy at all, of any release."""
    return bundle_dir is not None and (Path(bundle_dir) / "generated" / "tool-proxy" / "proxy.py").is_file()


def _limits_on_shared_workers(document: Mapping[str, Any], bundle_dir: Path | str | None) -> tuple[str, set[str]]:
    """Which limit, if any, this trial puts on a worker the world cannot tell apart, and every worker with a limit that
    cannot be held: a deadline on a shared worker it relies on, one deadline for all with no separate worker, or
    permitted tools on a shared worker a sub-goal is about."""
    if bundle_dir is None:
        return "", set()
    workers = [one for one in _bundle_contract(Path(bundle_dir)).get("workers") or [] if isinstance(one, dict)]
    ids = {str(one.get("id")) for one in workers}
    budgets = document.get("worker_budget_seconds")
    named = {str(one) for one in budgets} if isinstance(budgets, Mapping) else set()
    everyone = worker_deadline(document) is not None
    record = _door_record(bundle_dir)
    if record.get("surface") == "in_process":
        # The door inside the agent holds a deadline by stopping the workers it runs, and no worker's permitted tools.
        # A worker it never saw run as its own task is recorded at the seal (`deadlines_not_enforced`).
        stopped = {str(one) for one in record.get("workers") or []}
        late = {one for one in named if one not in stopped}
        deadline = bool(late) or (everyone and (not stopped or bool(ids - stopped)))
        if everyone:
            late |= ids - stopped
        tools = scenario_worker_subjects(document, bundle_dir) & limited_workers(bundle_dir)
        if deadline:
            return "A participant's time limit", late | tools
        if relies_on_worker_limits(document, bundle_dir):
            return "A participant's allowed tools", tools
        return "", set()
    if not workers:
        # A contract that declares no workers: the budget's worker names were checked at authoring.
        return "", set()
    # Decided per scenario: only a limit on a worker this scenario relies on holds its trial.
    relied = _workers_relied_on(document, bundle_dir)
    separate = {str(one.get("id")) for one in workers if one.get("binding") == "separate"}
    # Every budgeted worker the world cannot tell apart: one deadline for all reaches the shared workers beside any
    # separate one, whose calls the world cannot stop at it.
    late = ({one for one in named if one not in separate} | ((ids - separate) if everyone else set())) & relied
    tools = {
        str(one.get("id")) for one in workers if one.get("binding") != "separate" and one.get("allowed_tools")
    } & scenario_worker_subjects(document, bundle_dir)
    if late:
        return "A participant's time limit", late | tools
    if tools:
        return "A participant's allowed tools", tools
    return "", set()


def limited_workers(bundle_dir: Path | str | None) -> set[str]:
    """The workers this environment's agent declares held to their own permitted tools: each one wired separately,
    or allowed fewer tools than it holds."""
    if bundle_dir is None:
        return set()
    return {
        str(one.get("id"))
        for one in _bundle_contract(Path(bundle_dir)).get("workers") or []
        if isinstance(one, dict) and (one.get("binding") == "separate" or bool(one.get("allowed_tools")))
    }


def declares_worker_limits(bundle_dir: Path | str | None) -> bool:
    """Whether this environment's agent declares a worker held to its own permitted tools."""
    return bool(limited_workers(bundle_dir))


def scenario_worker_subjects(document: Mapping[str, Any], bundle_dir: Path | str | None) -> set[str]:
    """The workers this scenario's own sub-goals are about (``subject: worker:<id>``), read from the bundle's
    catalogue; none when it cannot be read."""
    named = {
        str(one.get("name") if isinstance(one, Mapping) else one)
        for one in document.get("sub_goals") or []
        if one
    }
    if not named or bundle_dir is None:
        return set()
    try:
        catalogue = json.loads((Path(bundle_dir) / CATALOGUE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {
        str(goal.get("subject"))[len("worker:") :]
        for goal in (catalogue.get("sub_goals") if isinstance(catalogue, dict) else None) or []
        if isinstance(goal, dict) and goal.get("name") in named and str(goal.get("subject") or "").startswith("worker:")
    }


def relies_on_worker_limits(document: Mapping[str, Any], bundle_dir: Path | str | None) -> bool:
    """Whether this scenario relies on a worker's own limits: one of its sub-goals is about a worker the agent
    declares held to its own tools. A scenario about the task alone relies on none, so it is graded whatever the
    door holds."""
    limited = limited_workers(bundle_dir)
    return bool(limited and scenario_worker_subjects(document, bundle_dir) & limited)


def trial_relies_on_worker_limits(document: Mapping[str, Any], bundle_dir: Path | str | None) -> bool:
    """Whether a scenario's trial needs the door to hold worker limits: it gives a worker budget, or relies on a
    worker's own limits."""
    return bool(worker_deadline(document) or worker_deadlines(document)) or relies_on_worker_limits(
        document, bundle_dir
    )


# Each declared worker's `limited` flag and, per scenario, whether the run holds its trial as not graded, sealed for
# the platform so it reads the run's own answer rather than deciding it again.
WORKER_LIMITS_FILE = "worker-limits.json"
_SEALED_LIMIT = {"A participant's time limit": "deadline", "A participant's allowed tools": "permitted_tools", "": "all"}


def write_worker_limits(bundle_dir: Path) -> None:
    """Seal, per scenario, the hold the run decides for it (`_limits_not_held_cause`), after `door.json` and the tool
    proxy's seal it depends on; none without declared workers. A deadline on the in-process door is decided at run
    time, so such a scenario seals `held: false` with `deadline: "decided_at_run"`."""
    workers = [one for one in _bundle_contract(bundle_dir).get("workers") or [] if isinstance(one, dict)]
    if not workers:
        return
    limited = limited_workers(bundle_dir)
    scenarios = {}
    for path in sorted((bundle_dir / "scenarios").glob("*/scenario.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        limit, cause, unheld = _limits_not_held_cause(document, bundle_dir)
        budgeted = set(worker_deadlines(document)) | (
            {str(one.get("id")) for one in workers} if worker_deadline(document) is not None else set()
        )
        scenarios[str(document.get("scenario_key") or path.parent.name)] = {
            "workers": sorted(scenario_worker_subjects(document, bundle_dir) | budgeted),
            "relies_on_worker_limits": trial_relies_on_worker_limits(document, bundle_dir),
            "held": bool(cause),
            "reason": WORKER_LIMITS_NOT_ENFORCED if cause else None,
            "cause": cause or None,
            "limit": _SEALED_LIMIT.get(limit, limit) if cause else None,
            "deadline": "decided_at_run" if not cause and _in_process_deadline_workers(document, bundle_dir) else None,
            "unheld_workers": unheld,
        }
    sealed = {
        "workers": {str(one.get("id")): {"limited": str(one.get("id")) in limited} for one in workers},
        "scenarios": scenarios,
    }
    (bundle_dir / WORKER_LIMITS_FILE).write_text(json.dumps(sealed, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def worker_channels_held(bundle_dir: Path | str | None) -> bool:
    """Whether this bundle's door holds each separate worker on its own channel: a tool proxy sealed with per-worker
    limits. The door inside the agent stops the workers it runs, but gives none a channel of its own."""
    return _door_record(bundle_dir).get("surface") == "tool_proxy" and _door_holds_worker_limits(bundle_dir)


def _door_holds_worker_limits(bundle_dir: Path | str | None) -> bool:
    """Whether this bundle's door enforces workers' limits: a tool proxy sealed with its capabilities file, or the
    door inside the agent, which stops the workers it runs at their deadline."""
    if bundle_dir is None:
        # No sealed bundle: the proxy is this harness's own, which holds every limit.
        return True
    if _door_record(bundle_dir).get("surface") == "in_process":
        return True
    try:
        sealed = json.loads((Path(bundle_dir) / "generated" / "tool-proxy" / DOOR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(sealed, dict) and sealed.get("worker_deadlines") == "per_worker"


def _set_trial_faults(
    runtime: EnvironmentRuntime,
    faults: list[Any],
    worker_deadline_at: float | None = None,
    worker_deadlines: Mapping[str, float] | None = None,
) -> None:
    """This trial's faults and worker deadline at its start. A trial with either to set fails when they cannot be
    set; one with neither only clears what an earlier trial may have left, so a world database out of reach never
    fails it."""
    _clear_worker_stops(runtime)
    if worker_deadline_at or worker_deadlines:
        _write_trial_state(runtime, faults, worker_deadline_at, worker_deadlines)
        return
    if faults:
        try:
            _write_trial_state(runtime, faults)
        except Exception as exc:  # noqa: BLE001 - the text of a database error can carry the world's password
            raise RuntimeError(f"trial faults could not be set: {type(exc).__name__}") from None
        return
    try:
        _write_trial_state(runtime, [])
    except Exception as exc:  # noqa: BLE001 - nothing to set; the trial runs as it would without faults
        # Only the type: the text of a database error can carry the world's password.
        logger.warning("trial faults could not be cleared before a trial with none: %s", type(exc).__name__)


def sealed_routes(bundle_dir: Any) -> Callable[[], dict[str, Any]]:
    """The world's own routes as the bundle sealed them (the tool proxy's `actions.json`), for the door to check an
    actor's templated permission against; none when nothing was sealed, and raises when the file cannot be read."""

    def read() -> dict[str, Any]:
        path = Path(bundle_dir) / "generated" / "tool-proxy" / "actions.json" if bundle_dir is not None else None
        if path is None or not path.is_file():
            return {"routes": []}
        actions = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(actions, dict):
            raise ValueError("the sealed routes are not a JSON object")
        return {"routes": list(actions)}

    return read


def _records_address(dsn: str, records_dsn: str | None) -> str:
    """Where an actor's record change runs: the world's own role. Only without world roles (one fixed user, where the
    agent's own processes have the same address) is it the given one; with them and no role's address, refused."""
    from .privilege import IsolationMode, isolation_mode

    if records_dsn:
        return records_dsn
    if isolation_mode() is IsolationMode.PER_USER:
        raise RuntimeError("no_world_role: a world's rows are changed only with its own role, and none was given")
    return dsn


def runner_door(tools_url: str, dsn: str, timeout: float, bundle_dir: Any = None, records_dsn: str | None = None) -> Any:
    """The world's door in the runner's process: the agent's tools service behind it, the world's own action log, actor
    list and records. Actors' actions enter here; the agent's own calls keep going through the tool proxy. Record
    changes run as `records_dsn`, the world's own role, so the log's superuser never writes a customer's rows."""
    from .world_door import (
        HttpExecutor,
        PostgresLog,
        PostgresRecords,
        PostgresRoster,
        RecordExecutor,
        Routed,
        WorldDoor,
    )

    return WorldDoor(
        Routed(HttpExecutor(tools_url, timeout=timeout), RecordExecutor(PostgresRecords(_records_address(dsn, records_dsn)))),
        PostgresLog(dsn),
        PostgresRoster(dsn),
        workers=sealed_routes(bundle_dir),
    )


def record_door(dsn: str, bundle_dir: Any = None, records_dsn: str | None = None) -> Any:
    """The world's door in the runner's process for an agent whose tools run in its own process: an actor's record
    change runs on the world's database; an action on one of the agent's own tools is refused, since only the agent's
    process can run it. Record changes run as `records_dsn`, the world's own role."""
    from .in_process_door import _NotHere
    from .world_door import PostgresLog, PostgresRecords, PostgresRoster, RecordExecutor, Routed, WorldDoor

    return WorldDoor(
        Routed(_NotHere(), RecordExecutor(PostgresRecords(_records_address(dsn, records_dsn)))),
        PostgresLog(dsn),
        PostgresRoster(dsn),
        workers=sealed_routes(bundle_dir),
    )


def actor_limits(doc: Mapping[str, Any], bundle_dir: Path, modality: str) -> dict[str, Any]:
    """The actor limits in force for this scenario on this channel: the environment's setting, the scenario's own on
    top, and each unset value the channel's default. Stored with the trial."""
    from .actors import Limits

    own = doc.get("limits")
    return load_actors(bundle_dir).limits.merged(
        Limits.model_validate(own) if isinstance(own, dict) else None
    ).resolved(modality)


def _actor_dispatcher(
    doc: Mapping[str, Any],
    bundle_dir: Path,
    runtime: EnvironmentRuntime,
    trial_id: str,
    budget: float,
    meter: Any = None,
    reported: Callable[[], list[dict[str, Any]]] | None = None,
    why_not: list[tuple[str, str]] | None = None,
    call_execution_id: str | None = None,
) -> ActorDispatcher | None:
    """The scenario's actors for this trial, acting through a world door in the runner's own process; None when the
    scenario has none. An actor that cannot act here is recorded by the caller from `actor_problems`."""
    if not (doc.get("actors") or doc.get("pre_run")):
        return None
    tools = runtime.endpoints.get("tools_api")
    database = _find_postgres_endpoint(runtime)
    from .privilege import IsolationMode, isolation_mode

    if database is not None and not database.tool_address and isolation_mode() is IsolationMode.PER_USER:
        logger.warning("actors cannot act: this world has no role of its own to change its rows with")
        if why_not is not None:
            why_not.append(("no_world_role", "no world role: an actor's record change would run as the harness"))
        return None
    active_call_id = _clean_call_execution_id(call_execution_id)
    call_kwargs = {"call_execution_id": active_call_id} if active_call_id else {}
    if database is not None and runtime.endpoints.get("world_door") is not None and tools is None:
        # An actor acts through record changes there; one of the agent's own tools is refused with why.
        return build_dispatcher(
            dict(doc),
            bundle_dir,
            act=DoorActs(
                record_door(database.address, bundle_dir, records_dsn=database.tool_address),
                _bundle_contract(bundle_dir),
                **call_kwargs,
            ),
            read_log=_ActionLog(database.address, **call_kwargs),
            records=_world_records(runtime),
            columns=_world_columns(runtime),
            trial_id=trial_id,
            meter=meter,
            reported=reported,
        )
    if tools is None or database is None or runtime.endpoints.get("tool_proxy") is None:
        logger.warning("actors cannot act: this world has no tools service and action log behind a door")
        if why_not is not None:
            why_not.append(("no_world_door", "no world door: this agent's tools run where actors cannot act"))
        return None
    return build_dispatcher(
        dict(doc),
        bundle_dir,
        act=DoorActs(
            runner_door(tools.address, database.address, budget, bundle_dir, records_dsn=database.tool_address),
            _bundle_contract(bundle_dir),
            **call_kwargs,
        ),
        read_log=_ActionLog(database.address, **call_kwargs),
        records=_world_records(runtime),
        columns=_world_columns(runtime),
        trial_id=trial_id,
        meter=meter,
        reported=reported,
    )


def _bundle_contract(bundle_dir: Path) -> dict[str, Any]:
    path = Path(bundle_dir) / "contract.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


WORKER_CHANNEL_BYPASSED = "worker_channel_bypassed"


# How far apart the door's row of a call and the app's own record of it may be, in seconds.
_BYPASS_PAIR_SECONDS = 5.0


def channel_bypasses(calls: Sequence[Call], contract_workers: Sequence[Any]) -> list[dict[str, Any]]:
    """The calls a separately wired worker made on the shared address: the door row says the call came in on no
    channel, and the app's own spans name that worker. Matched by the contract id exactly, or by its name as the
    framework spells it when no other worker has that name (`call_worker`): spans carry the framework's agent name,
    not the contract id."""
    separate = {
        str(one["id"])
        for one in contract_workers
        if isinstance(one, Mapping) and one.get("binding") == "separate" and str(one.get("id") or "")
    }
    found: list[dict[str, Any]] = []
    # The app's own record of a worker's call (its span or its tool trace) that the door's row was not joined to:
    # the two answers can differ, so the row and the record are paired by the tool, its arguments and the time.
    traced = [one for one in calls if one.channel is None and not one.handoff]
    used: set[int] = set()
    for call in calls:
        if call.channel != "":
            continue
        worker = call_worker(call, contract_workers)
        if worker not in separate:
            record = next(
                (
                    one
                    for index, one in enumerate(traced)
                    if index not in used
                    and _tool_key(one.name) == _tool_key(call.name)
                    and same_json(one.arguments, call.arguments)
                    # A row or record with no time cannot be placed beside the other, so it is never paired.
                    and bool(one.at and call.at)
                    and abs(one.at - call.at) <= _BYPASS_PAIR_SECONDS
                    and call_worker(one, contract_workers) in separate
                ),
                None,
            )
            worker = ""
            if record is not None:
                used.add(traced.index(record))
                worker = call_worker(record, contract_workers)
        if worker:
            found.append({"worker": worker, "tool": call.name, "at": call.at})
    found += _cross_channel_calls(calls, contract_workers, separate, traced, used)
    return found


def _row_beside(record: Call, call: Call) -> bool:
    """Whether the app's record of a call and the door's row can be one call: the same tool and arguments, both
    timed and close together."""
    return (
        _tool_key(record.name) == _tool_key(call.name)
        and same_json(record.arguments, call.arguments)
        # A row or record with no time cannot be placed beside the other, so it is never paired.
        and bool(record.at and call.at)
        and abs(record.at - call.at) <= _BYPASS_PAIR_SECONDS
    )


def _cross_channel_calls(
    calls: Sequence[Call],
    contract_workers: Sequence[Any],
    separate: set[str],
    traced: list[Call],
    used: set[int],
) -> list[dict[str, Any]]:
    """The calls a separate worker made on another separate worker's channel: the door held the call to the channel
    owner's limits and logged it as the owner's, and the app's own record names the other worker. Both are reported:
    the caller's limits were never applied, and the owner's lane holds a call it did not make. Only an unambiguous
    pairing counts: one record of another worker beside the row, none of the owner, and no row of the caller's own."""
    found: list[dict[str, Any]] = []
    for call in calls:
        owner = call.channel or ""
        if owner not in separate:
            continue
        near = [index for index, one in enumerate(traced) if index not in used and _row_beside(one, call)]
        callers = {call_worker(traced[index], contract_workers) for index in near}
        others = [index for index in near if call_worker(traced[index], contract_workers) not in ("", owner)]
        if len(others) != 1 or owner in callers:
            continue
        caller = call_worker(traced[others[0]], contract_workers)
        if caller not in separate or any(one.channel == caller and _row_beside(traced[others[0]], one) for one in calls):
            continue
        used.add(others[0])
        found.append({"worker": caller, "tool": call.name, "at": call.at, "channel": owner})
        found.append({"worker": owner, "tool": call.name, "at": call.at, "channel": owner})
    return found


def call_worker(call: Any, workers: Sequence[Any]) -> str:
    """The declared worker that made a call: the one whose id it carries exactly, else the one whose name it carries
    when that name is the worker's alone (`_unique_worker_names`); "" when it names no one worker."""
    spelled = [one for one in (getattr(call, "worker_id", ""), getattr(call, "worker_label", "")) if one]
    ids = {str(one["id"]) for one in workers if isinstance(one, Mapping) and one.get("id")}
    exact = next((one for one in spelled if one in ids), "")
    if exact:
        return exact
    keys = {_tool_key(one) for one in spelled}
    return next((worker for worker, name in _unique_worker_names(workers).items() if _tool_key(name) in keys), "")


def is_worker_call(call: Any, worker_id: str, name: str) -> bool:
    """Whether a call is this worker's: by its contract id, or by its name as the framework spells it in spans."""
    key = _tool_key(name)
    spelled = {_tool_key(one) for one in (getattr(call, "worker_id", ""), getattr(call, "worker_label", "")) if one}
    return getattr(call, "worker_id", "") == worker_id or bool(key and key in spelled)


def channel_bypass_notices(calls: Sequence[Call], bundle_dir: Any) -> list[dict[str, Any]]:
    """One notice naming every separate worker that reached the world without its own channel, or none."""
    if bundle_dir is None:
        return []
    workers = [one for one in _bundle_contract(Path(bundle_dir)).get("workers") or [] if isinstance(one, Mapping)]
    found = channel_bypasses(calls, workers)
    if not found:
        return []
    ids = list(dict.fromkeys(one["worker"] for one in found))
    names = {str(one.get("id")): str(one.get("name") or one.get("id")) for one in workers}
    shared = list(dict.fromkeys(one["worker"] for one in found if not one.get("channel")))
    crossed = list(
        dict.fromkeys(
            (one["worker"], one["channel"]) for one in found if one.get("channel") and one["worker"] != one["channel"]
        )
    )
    said = []
    if shared:
        said.append(
            f"{', '.join(names.get(one, one) for one in shared)} used the app's connection instead of their own, so "
            "their limits weren't enforced for those calls"
        )
    said += [
        f"{names.get(caller, caller)} called through {names.get(owner, owner)}'s connection, so those calls were held "
        f"to {names.get(owner, owner)}'s limits and logged as its own"
        for caller, owner in crossed
    ]
    return [
        {
            "code": WORKER_CHANNEL_BYPASSED,
            "message": f"{'; '.join(said)}; their own checks were not graded.",
            "workers": ids,
        }
    ]


def _private_actions_file(path: Path) -> Path:
    """An empty file for this call's speaking actors' actions, readable and writable by this run's user alone, in a
    directory only it can enter: what is written there is sent under an actor's id. That keeps out an agent running as
    another OS user; an agent running as this same user (the hosted sandbox today) can still write to it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    path.unlink(missing_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600))
    os.chmod(path, 0o600)
    return path


def _reported_actions(path: Path) -> Callable[[], list[dict[str, Any]]]:
    """The actions speaking actors decided on the call so far, as the voice engine handed them over, oldest first."""

    def read() -> list[dict[str, Any]]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                one = json.loads(line)
            except ValueError:
                continue
            if isinstance(one, dict):
                out.append(one)
        return out

    return read


def _with_world_actors(
    summary: tuple[dict[str, Any], ...], decisions: Sequence[dict[str, Any]], bundle_dir: Path
) -> tuple[dict[str, Any], ...]:
    """The call's actor summary with every actor that acts through the world in it too, so a check that depends on
    any actor reads that actor's real record."""
    speaking = {str(one.get("actor")) for one in summary}
    return with_acts(
        summary + tuple(world_summary(list(decisions), load_actors(bundle_dir).by_id(), speaking)), list(decisions)
    )


def actor_problems(doc: Mapping[str, Any], bundle_dir: Path, why: str, problem: str = "no_world_door") -> list[dict[str, Any]]:
    """Each actor of the scenario that acts in the world, recorded as the scenario's problem with the reason it could
    not: never silently dropped, never the agent's failure."""
    listed = load_actors(bundle_dir).by_id()
    problems = []
    for entry in doc.get("actors") or []:
        actor = listed.get(str((entry or {}).get("id") or ""))
        if actor is None:
            problems.append({"actor": str((entry or {}).get("id") or ""), "play": "problem",
                             "problem": "not_listed", "why": "the scenario names an actor the environment does not list"})
            continue
        if actor.permitted_actions or (entry or {}).get("actions"):
            problems.append({"actor": actor.id, "play": "problem", "problem": problem, "why": why})
    return problems


def _tool_trace_file(runtime: EnvironmentRuntime) -> Path | None:
    raw = runtime.metadata.get("tool_trace_path")
    return Path(raw) if isinstance(raw, str) and raw.strip() else None


# Where this trial's lines start in the agent's tool-call trace, when the trace could not be removed between trials.
_TRACE_FROM = "tool_trace_from"
# What the trace held at that point: which file it was, a digest of the text just before it, and whether its last line
# was unended.
_TRACE_HELD = "tool_trace_held"
# How much of the text before that point the digest covers, in characters.
_TRACE_HELD_CHARS = 4096
# Set when the trace could be neither removed nor read: where this trial's lines start is then unknown.
_TRACE_UNKNOWN = "tool_trace_start_unknown"


class TraceStartUnknown(OSError):
    """Where this trial's lines start in the agent's tool-call trace is unknown: what it holds may be an earlier
    trial's."""


class TraceNotText(OSError):
    """The trace is not UTF-8 text, so where its lines are cannot be read."""


def _trace_file_id(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}"


def _trace_digest(text: str, start: int) -> str:
    """A digest of the text just before ``start``: what it is no longer is what was there when the trial started."""
    return hashlib.sha256(
        text[max(0, start - _TRACE_HELD_CHARS) : start].encode("utf-8")
    ).hexdigest()


def _read_trace(path: Path) -> tuple[str, os.stat_result]:
    """The trace's text and the file at its path. Raises `TraceNotText` when it is not UTF-8: a byte that is not, before
    the trial's start as after it, so a character a stopped writer left cut fails every later trial in the world."""
    info = path.stat()
    try:
        return path.read_text(encoding="utf-8"), info
    except UnicodeDecodeError:
        raise TraceNotText("the tool trace is not UTF-8 text") from None


def _clear_file_tool_calls(runtime: EnvironmentRuntime) -> None:
    """Start a trial with no earlier trial's calls. The trace is removed; where it cannot be (under per-user isolation
    the agent's own user owns its world directory, which the harness may pass through but not change), the trial reads
    only what is written after this point. Where that point cannot be measured either, this trial's trace reads as not
    captured, never as the whole trace."""
    path = _tool_trace_file(runtime)
    for key in (_TRACE_FROM, _TRACE_HELD, _TRACE_UNKNOWN):
        runtime.metadata.pop(key, None)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
        return
    except OSError as exc:
        reason = type(exc).__name__
    try:
        # Counted in characters, as the trial's reader reads the text.
        text, info = _read_trace(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        runtime.metadata[_TRACE_UNKNOWN] = type(exc).__name__
        logger.warning(
            "file tool_trace kept between trials could not be read; this trial's trace is not read: path=%s error=%s",
            path,
            type(exc).__name__,
        )
        return
    runtime.metadata[_TRACE_FROM] = len(text)
    runtime.metadata[_TRACE_HELD] = {
        "file": _trace_file_id(info),
        "sha256": _trace_digest(text, len(text)),
        "unended": bool(text) and not text.endswith("\n"),
    }
    logger.info("file tool_trace kept between trials; reading this trial's lines only: %s", reason)


def _a_record(line: str) -> bool:
    try:
        return isinstance(json.loads(line), dict)
    except (ValueError, RecursionError):
        return False


def _named(line: str) -> bool:
    """Whether ``line`` is an object the trace's reader counts as a call: one with a name."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(record, dict)
        and isinstance(record.get("name"), str)
        and bool(record["name"])
    )


def _a_call_record(line: str) -> bool:
    """Whether ``line`` reads as a whole record a writer writes: a call (a name with its arguments or time) or a note
    of a kind, not an object nested in one."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return False
    return isinstance(record, dict) and (
        "kind" in record
        or ("name" in record and ("arguments" in record or "at" in record))
    )


def _after_an_unended_line(text: str, start: int) -> str:
    """This trial's text when the trace's last line was unended as the trial started. Where the earlier writer ended
    that line after this point, its end is that trial's and is dropped. Otherwise what follows is this trial's own, its
    first line included (after a writer that died, cut or run on by its next call: then unreadable, so the capture fails
    rather than reading as no call). One unended first line that parses but is no whole record (an object nested in a
    dead writer's line) is dropped, unless it has a name: then it may as well be this trial's own call before its
    newline, so where the trial starts is unknown."""
    earlier = text[text.rfind("\n", 0, start) + 1 : start]
    end = text.find("\n", start)
    first = text[start:] if end < 0 else text[start : end + 1]
    ended_earlier = _a_record(earlier + first)
    nested = not first.endswith("\n") and _a_record(first) and not _a_call_record(first)
    if nested and not ended_earlier and _named(first):
        raise TraceStartUnknown(
            "an unended line in the tool trace may be the end of an earlier trial's or this trial's own call"
        )
    return text[start + len(first) :] if ended_earlier or nested else text[start:]


def _trial_trace_text(runtime: EnvironmentRuntime, path: Path) -> str:
    """The trace's text written during this trial. A trace that was replaced or rewritten since the trial started is
    all this trial's: another file at its path, the same file now shorter than where the trial started, or the same file
    whose text just before that point changed (truncated and written past it again, recreated in place). Raises
    `TraceStartUnknown` when where the trial started is unknown, and `TraceNotText` when the trace is not UTF-8."""
    if runtime.metadata.get(_TRACE_UNKNOWN) is not None:
        raise TraceStartUnknown(
            "where this trial's lines start in the tool trace is unknown"
        )
    text, info = _read_trace(path)
    start = runtime.metadata.get(_TRACE_FROM)
    if not (
        isinstance(start, int)
        and not isinstance(start, bool)
        and 0 < start <= len(text)
    ):
        return text
    held = runtime.metadata.get(_TRACE_HELD)
    if not isinstance(held, dict):
        return text[start:]
    if held.get("file") != _trace_file_id(info) or held.get("sha256") != _trace_digest(
        text, start
    ):
        return text
    if held.get("unended") is True:
        return _after_an_unended_line(text, start)
    return text[start:]


# Marks lines written by livekit_tool_trace_bootstrap._record. That module is copied into the
# agent's interpreter as a standalone sitecustomize, so it cannot import this constant.
_LIVEKIT_HOOK_SOURCE = "livekit"
_SPAN_SOURCE = "otel"
_MISSING = object()
# A span line's tracer, as the agent's own process wrote it: a name a notice can repeat, else the line names none.
_TRACER_NAME = re.compile(r"[A-Za-z0-9_.:/@-]{1,256}")
# The tracers the kit turns on (`simulation_mark_bootstrap._INSTRUMENTORS`).
_OWN_TRACERS = "traceai_"
# The mark of the lines the kit's own CrewAI observer writes (`crewai_runtime_observer_bootstrap`).
_CREWAI_OBSERVER = "crewai"


def collect_file_tool_calls(
    runtime: EnvironmentRuntime, *, strict: bool = False
) -> tuple[Call, ...]:
    return _with_span_calls((), runtime, strict=strict)


# A runtime's ``tool_spans_join`` when the build switched its spans on where kit dev had them off (a callback agent with
# no runtime command): a span is a call only in an empty list. No value means kit dev's reading.
SPANS_INTO_AN_EMPTY_LIST = "empty_list_only"


def _with_span_calls(
    observed: Sequence[Call], runtime: EnvironmentRuntime, *, strict: bool = False
) -> tuple[Call, ...]:
    """Calls another source saw, else the trace file's own lines, joined with the file's span lines. Each record names
    its source (tool_evidence.py): the agent's own account is tagged where it is recorded, and the rest of ``observed``
    is the world's."""
    written, from_spans = _read_file_tool_calls(runtime, strict=strict)
    return _merge_beside_observer(evidence.tagged(observed, evidence.WORLD) or written, from_spans, written)


def _join_spans(
    calls: list[Call],
    from_spans: list[Call],
    runtime: EnvironmentRuntime,
    written: list[Call],
    worker_names: Mapping[str, str] | None = None,
) -> tuple[Call, ...]:
    """The one place span lines join the calls, for every runner (`collect_seam_calls`). Where the build switched
    spans on with ``SPANS_INTO_AN_EMPTY_LIST``, a span is a call only when no other source recorded a graded call."""
    if _spans_into_an_empty_list(runtime):
        from_spans, _folds, _not_compared = _fold_spans(from_spans)
        if from_spans and graded_calls(calls):
            return _lend_only(calls, from_spans, lambda _span: True, worker_names=worker_names)
    return _merge_beside_observer(calls, from_spans, written, worker_names=worker_names)


def _spans_into_an_empty_list(runtime: EnvironmentRuntime) -> bool:
    return (getattr(runtime, "metadata", None) or {}).get("tool_spans_join") == SPANS_INTO_AN_EMPTY_LIST


def _fold_spans(from_spans: list[Call]) -> tuple[list[Call], dict[tuple[str, str], int], int]:
    """The spans with each call two tracers recorded kept once, how many calls each two tracers both recorded, and how
    many lines were too many at once to compare. A line that names no tracer is never folded, nor two lines of one
    tracer. A line is only folded where all a check reads on it stays (`_stays_on`); where one cannot be, nothing linked
    to it is folded (`_linked`). No fold takes a call out of the graded list or brings another in."""
    from_spans = _without_started_jobs(from_spans)
    named = {span.runtime_ids["event_id"]: span.name for span in from_spans if span.runtime_ids.get("event_id")}
    jobs = {id(span) for span in from_spans if _is_job(span, named)}
    # The spans of one call, by tracer.
    groups: list[dict[str, Call]] = []
    # What each span recorded, read once: a value can be a long text that holds JSON.
    values: dict[int, tuple[dict[str, Any] | None, Any]] = {}
    links, not_compared = _links(from_spans, jobs, values)
    group_of: dict[int, int] = {}
    tracers = {span.trace_mark for span in from_spans} - {""}
    for tracer in sorted(tracers):
        spans = [span for span in from_spans if span.trace_mark == tracer]
        near = []
        for at, span in enumerate(spans):
            could_be = {id(other) for other in links.get(id(span), ())}
            for into in {group_of[one] for one in could_be if one in group_of}:
                if all(id(one) in could_be for one in groups[into].values()):
                    first = next(iter(groups[into].values()))
                    # By when each started and, of those together, when it ended. A control pass, or a call cut off, has
                    # no end: it is nearest another with none, and after every line that ended.
                    ends = _ends_apart(span, first)
                    starts = abs(span.at - first.at)
                    near.append((span.ok != first.ok, round(starts, 1), ends, starts, at, into))
        taken: dict[int, int] = {}
        filled: set[int] = set()
        for *_how_near, at, into in sorted(near):
            if at not in taken and into not in filled:
                taken[at] = into
                filled.add(into)
        for at, span in enumerate(spans):
            if at not in taken:
                groups.append({})
            group_of[id(span)] = taken.get(at, len(groups) - 1)
            groups[group_of[id(span)]][tracer] = span
    folds: dict[tuple[str, str], int] = {}
    kept_as: dict[str, str] = {}
    # The kit's own tracer's record of the call, else one that kept its arguments.
    survivors = [
        min(
            group.values(),
            key=lambda span: (not span.trace_mark.startswith(_OWN_TRACERS), values.get(id(span), (None,))[0] is None),
        )
        for group in groups
    ]
    # Worked out before anything is lent below: what a line could be is read from what its own tracer recorded.
    known: dict[tuple[str, int], tuple[dict[str, Any] | None, bool]] = {}
    told = {id(kept): _told(kept, group, links, known) for kept, group in zip(survivors, groups)}
    apart = _linked(
        [
            span
            for kept, group in zip(survivors, groups)
            for span in group.values()
            if span is not kept
            and not _stays_on(kept, told[id(kept)], span, _beside(kept, span.trace_mark, links, known)[1], values)
        ],
        links,
    )
    # A tool with a call that CrewAI's span and another's around it recorded reads as it did; so does a reply an older
    # recorder wrote.
    nested, older = _nested_tools(from_spans), any(isinstance(span.trace_mark, _Older) for span in from_spans)
    unfolded = {id(span) for span in [*apart, *(span for span in from_spans if older or _tool_key(span.name) in nested)]}
    graded = {id(span) for span in graded_calls(from_spans)}
    for turn in itertools.count(1):
        folded = [
            (kept, group) for kept, group in zip(survivors, groups) if id(kept) not in unfolded and len(group) > 1
        ]
        dropped = {id(span) for kept, group in folded for span in group.values() if span is not kept}
        left = [span for span in from_spans if id(span) not in dropped]
        still = {id(span) for span in graded_calls(left)}
        # A graded call is never folded into a line that is not graded, and a fold brings no other line into the graded
        # list: the line it folds was the only one of its name with no mark. Each turn leaves one fold or more out.
        members = {id(kept): {id(one) for one in group.values()} for kept, group in folded}
        gained = {span.name for span in left if id(span) in still and not graded & members.get(id(span), {id(span)})}
        lost = [
            kept
            for kept, group in folded
            if (id(kept) not in still and graded & members[id(kept)])
            or (kept.delegated_to and any(one.name in gained and not one.delegated_to for one in group.values()))
        ]
        if not lost:
            break
        if turn >= _MOST_TURNS:
            # One name's line after another's: the whole tool is left as it is, so this ends.
            tools = {_tool_key(kept.name) for kept in lost}
            lost = [kept for kept, _group in folded if _tool_key(kept.name) in tools]
        unfolded.update(id(span) for span in _linked(lost, links))
    marks = {id(kept): kept.delegated_to for kept, _group in folded}
    for kept, group in folded:
        if _lends_beside_observer(kept) and any(
            span is not kept and not _lends_beside_observer(span)
            for span in group.values()
        ):
            kept.trace_mark = _mark_absorbed(kept.trace_mark)
        for span in group.values():
            if span is kept:
                continue
            _lend_shared([span], [kept])
            if span.runtime_ids.get("event_id"):
                kept_as[span.runtime_ids["event_id"]] = kept.runtime_ids.get("event_id", "")
            pair = (kept.trace_mark, span.trace_mark)
            folds[pair] = folds.get(pair, 0) + 1
            if _is_its_text(kept, span):
                kept.result, kept.output_omitted = span.result, False
        if told.get(id(kept)):
            # As the other tracer wrote them, and nothing else of its record.
            kept.arguments, kept.input_omitted = told[id(kept)], False
    # A lent hand-off mark takes no call out of the graded list and brings none in.
    changed = still ^ {id(span) for span in graded_calls(left)}
    names = {span.name for span in left if id(span) in changed}
    for kept, _group in folded:
        if kept.name in names:
            kept.delegated_to = marks[id(kept)]
    for span in left:
        span.parent_span_id = kept_as.get(span.parent_span_id, span.parent_span_id)
        parent = span.runtime_ids.get("parent_event_id")
        if parent in kept_as:
            span.runtime_ids["parent_event_id"] = kept_as[parent]
    return left, folds, not_compared


# The most pairs of lines that are compared in a reading: no line of a tool past it is folded. The time is taken from
# the loop that all trials share, and how many calls run at once is the agent's to say.
_PAIRS_COMPARED = 200_000
_MOST_TURNS = 8


def _links(
    from_spans: list[Call], jobs: set[int], values: dict[int, tuple[dict[str, Any] | None, Any]]
) -> tuple[dict[int, list[Call]], int]:
    """Of each span, the spans linked to it: two are linked when two tracers wrote them, they can be one call
    (`_one_call`) and both or neither are a job's. And how many lines are of a tool with too many pairs to compare.
    ``values`` takes up what those that are compared recorded."""
    by_tool: dict[str, list[Call]] = {}
    for span in sorted(from_spans, key=lambda span: span.at):
        if span.trace_mark and span.at > 0:
            by_tool.setdefault(_tool_key(span.name), []).append(span)
    # A tool only one tracer recorded has nothing to compare.
    by_tool = {key: spans for key, spans in by_tool.items() if len({span.trace_mark for span in spans}) > 1}
    links: dict[int, list[Call]] = {}
    pairs_left, not_compared = _PAIRS_COMPARED, 0
    # The tools with the fewest pairs first, so most of them are compared.
    for pairs, _key, spans in sorted(
        ((_pairs_at_one_time(spans), key, spans) for key, spans in by_tool.items()), key=lambda one: one[:2]
    ):
        if pairs > pairs_left:
            not_compared += len(spans)
            continue
        pairs_left -= pairs
        values.update((id(span), (_argument_values(span), _loose(span.result))) for span in spans if pairs)
        for one, other in _at_one_time(spans):
            if (id(one) in jobs) == (id(other) in jobs) and _one_call(one, other, values):
                links.setdefault(id(one), []).append(other)
                links.setdefault(id(other), []).append(one)
    return links, not_compared


def _ends_apart(one: Call, other: Call) -> float:
    if one.ended_at and other.ended_at:
        return abs(one.ended_at - other.ended_at)
    return math.inf if one.ended_at or other.ended_at else 0.0


def _pairs_at_one_time(in_order: list[Call]) -> int:
    """How many pairs of one tool's lines, in the order they started, ran at one time."""
    starts = [span.at for span in in_order]
    return sum(max(bisect.bisect_left(starts, span.ended_at) - at - 1, 0) for at, span in enumerate(in_order))


def _at_one_time(in_order: list[Call]) -> Iterable[tuple[Call, Call]]:
    """The pairs of two tracers' spans of one tool that ran at one time (one process, one clock)."""
    for at, one in enumerate(in_order):
        for other in itertools.islice(in_order, at + 1, None):
            if other.at >= (one.ended_at or one.at):
                break
            if other.trace_mark != one.trace_mark and one.at < (other.ended_at or other.at):
                yield one, other


def _linked(spans: list[Call], links: dict[int, list[Call]], tracers: Collection[str] = ()) -> list[Call]:
    """The spans and every span linked to them, and whatever is linked to either; of these ``tracers`` alone, if any."""
    linked = list(spans)
    seen = {id(span) for span in linked}
    for one in linked:
        for other in links.get(id(one), ()):
            if id(other) not in seen and (not tracers or other.trace_mark in tracers):
                linked.append(other)
                seen.add(id(other))
    return linked


def _beside(
    kept: Call,
    tracer: str,
    links: dict[int, list[Call]],
    known: dict[tuple[str, int], tuple[dict[str, Any] | None, bool]],
) -> tuple[dict[str, Any] | None, bool]:
    """Of all the lines of ``kept``'s tracer and the other that are linked to it: the arguments the other kept whole in
    every line of its own, if they are the same and it has a line for each of ``kept``'s tracer; and whether it has no
    line more. ``known`` holds both for every line of a set already worked out."""
    if (tracer, id(kept)) not in known:
        linked = _linked([kept], links, (tracer, kept.trace_mark))
        theirs = [one for one in linked if one.trace_mark == tracer]
        same = len(linked) <= 2 * len(theirs) and all(
            not one.input_omitted and _alike(one.arguments, theirs[0].arguments) for one in theirs
        )
        answer = (theirs[0].arguments if same else None, len(linked) >= 2 * len(theirs))
        known.update({(tracer, id(one)): answer for one in linked})
    return known[tracer, id(kept)]


def _told(
    kept: Call,
    group: dict[str, Call],
    links: dict[int, list[Call]],
    known: dict[tuple[str, int], tuple[dict[str, Any] | None, bool]],
) -> dict[str, Any] | None:
    """The arguments another tracer kept whole that are certainly ``kept``'s, where ``kept`` has none or a part."""
    if kept.arguments and not kept.input_omitted:
        return None
    others = (_beside(kept, tracer, links, known)[0] for tracer in sorted(group.keys() - {kept.trace_mark}))
    part = _part(kept.arguments)
    return next((arguments for arguments in others if arguments and not _contradict(part, arguments)), None)


def _part(arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments that stand whole at the start of a text that was cut short."""
    text = arguments["raw"] if set(arguments) == {"raw"} and isinstance(arguments["raw"], str) else ""
    found: dict[str, Any] = {}
    read = json.JSONDecoder().raw_decode

    def ahead(at: int) -> int:
        return len(text) - len(text[at:].lstrip())

    at = ahead(0)
    try:
        while text[at] in "{,":
            key, at = read(text, ahead(at + 1))
            value, at = read(text, ahead(ahead(at) + 1))
            at = ahead(at)
            # Whole only where something follows it.
            if not isinstance(key, str) or text[at] not in ",}":
                break
            found[key] = value
    except (ValueError, IndexError, RecursionError):
        pass
    return found


def _contradict(part: dict[str, Any], arguments: dict[str, Any]) -> bool:
    return any(_unlike(_loose(part[key]), _loose(arguments[key])) for key in part.keys() & arguments.keys())


def _has_real_error(call: Call) -> bool:
    return bool(call.error and call.error != NO_ERROR_GIVEN)


def _stays_on(
    kept: Call,
    told: dict[str, Any] | None,
    other: Call,
    no_more: bool,
    values: Mapping[int, tuple[dict[str, Any] | None, Any]],
) -> bool:
    """Whether what a check reads on ``other`` is still read once only ``kept`` stays: its arguments, and the answer. In
    another shape, or where ``other`` cut its answer short, they count only where ``other``'s tracer has ``no_more``
    lines that could be the call. Two cut short count only where ``kept``'s begins with the other. Where both failed and
    their words differ, ``kept``'s stand. Where they differ on whether it failed, only a failure of the kit's does."""
    (mine, _result), (theirs, _other_result) = values[id(kept)], values[id(other)]
    arguments = (
        not other.arguments
        or (told and (no_more or _alike(other.arguments, told)))
        or _alike(other.arguments, kept.arguments)
        or (mine and _alike(mine, theirs))
        or (kept.arguments and not kept.input_omitted and no_more)
        or (
            other.input_omitted
            and set(other.arguments) == set(kept.arguments) == {"raw"}
            and _begins_with(kept.arguments["raw"], other.arguments["raw"])
        )
    )
    answer = (
        not (other.result not in (None, "") if other.ok else _has_real_error(other))
        or (_kept_result(kept) and (no_more or not other.output_omitted))
        or (other.ok and other.output_omitted and _begins_with(kept.result, other.result))
        or _is_its_text(kept, other)
        or (not kept.ok and (_has_real_error(kept) or other.ok) and no_more)
    )
    outcome = kept.ok == other.ok or (not kept.ok and kept.trace_mark.startswith(_OWN_TRACERS))
    return bool(arguments and answer and outcome)


def _begins_with(kept: Any, other: Any) -> bool:
    """Whether a value cut short is the start of the one that stays, or the same."""
    return _alike(kept, other) or (isinstance(kept, str) and isinstance(other, str) and kept.startswith(other))


def _one_call(span: Call, other: Call, values: Mapping[int, tuple[dict[str, Any] | None, Any]]) -> bool:
    """Whether two tracers' spans of one tool at one time can be one call: nothing both recorded differs. Arguments
    count only where both kept them whole in one shape: each tracer may wrap them. ``values`` is what they hold."""
    (mine, result), (theirs, other_result) = values[id(span)], values[id(other)]
    return not (
        _recorded_differently(span, other, same_result=lambda *_spans: not _unlike(result, other_result))
        or _is_other_text(span, other)
        or _is_other_text(other, span)
        or (mine and theirs and mine.keys() == theirs.keys() and _unlike(mine, theirs))
    )


def _merge_beside_observer(
    calls: list[Call],
    from_spans: list[Call],
    written: list[Call],
    worker_names: Mapping[str, str] | None = None,
) -> tuple[Call, ...]:
    """The calls joined with the spans. Where the kit's own CrewAI observer recorded a graded call it says what the
    model called, and CrewAI's spans describe those calls: they lend, and add none but a call the observer recorded
    that a list from elsewhere leaves out. When spans from another tracer are also present, overlapping spans of the
    same call are folded first so a call seen by both CrewAI and another tracer is counted once."""
    if _observed_by_crewai(written):
        if any(span.trace_mark and span.trace_mark != CREWAI_SCOPE for span in from_spans):
            from_spans, _folds, _not_compared = _fold_spans(from_spans)
        if _as_before(from_spans):
            return _lend_only(calls, from_spans, _lends_beside_observer, worker_names=worker_names)
        # As each ended, so that what a span is joined with does not depend on the file's order.
        from_spans = sorted(from_spans, key=_when_ended)
        calls = sorted(calls, key=_when_ended) if calls is written else calls
        unlisted = _unlisted(calls, written)
        left_out = {id(line) for line in unlisted}
        listed = [
            call for call in graded_calls(written) if call.trace_mark == _CREWAI_OBSERVER and id(call) not in left_out
        ]
        return _lend_only(
            calls, from_spans, _lends_beside_observer, unlisted, listed, worker_names=worker_names
        )
    return _merge_span_calls(calls, from_spans, worker_names)


class _Nested(str):
    """The name of CrewAI's tracer, on its line of a call that another framework's span of the same tool is around."""


class _Older(_Nested):
    """The name of CrewAI's tracer, on a line an older recorder wrote, which does not say whether it is nested."""


class _Absorbed(str):
    """The name of CrewAI's tracer, on a span that folded a non-lending-only span from another tracer."""


class _AbsorbedNested(_Absorbed, _Nested):
    """A nested CrewAI span's trace_mark after folding a non-lending-only span from another tracer."""


class _AbsorbedOlder(_Absorbed, _Older):
    """An older CrewAI span's trace_mark after folding a non-lending-only span from another tracer."""


def _mark_absorbed(mark: str) -> str:
    if isinstance(mark, _Absorbed):
        return mark
    if isinstance(mark, _Older):
        return _AbsorbedOlder(mark)
    if isinstance(mark, _Nested):
        return _AbsorbedNested(mark)
    return _Absorbed(mark)


def _as_before(from_spans: list[Call]) -> bool:
    """Whether a reply beside CrewAI's observer holds a span of a tracer other than the kit's CrewAI one, or a line of
    CrewAI's that another framework's span of the tool is around or that does not say whether one is."""
    return any(span.trace_mark != CREWAI_SCOPE or isinstance(span.trace_mark, _Nested) for span in from_spans)


def _nested_tools(from_spans: list[Call]) -> set[str]:
    return {_tool_key(span.name) for span in from_spans if isinstance(span.trace_mark, _Nested)}


def _when_ended(call: Call) -> tuple[float, float, str]:
    # Those with no time stay as they are written.
    return call.ended_at or call.at, call.at, str(call.runtime_ids.get("event_id") or "") if call.at else ""


def _where(call: Call) -> tuple[str, str | None, str, str]:
    return call.delegated_to, call.runtime_ids.get("parent_event_id"), call.parent_span_id, call.relationship


def _observed_by_crewai(written: list[Call]) -> bool:
    return any(call.trace_mark == _CREWAI_OBSERVER for call in graded_calls(written))


def _lends_beside_observer(span: Call) -> bool:
    return (
        span.trace_mark == CREWAI_SCOPE
        and not isinstance(span.trace_mark, _Absorbed)
        and not span.handoff
    )


def _unlisted(calls: list[Call], written: list[Call]) -> list[Call]:
    """The calls the CrewAI observer recorded that ``calls`` leaves out. A call of theirs is one of the observer's of
    that tool, though each may write it in a shape of its own, and one that the list names otherwise may be any. Where
    nothing says which of several it is, each of them may be the one listed, and none of them is a call left out."""
    listed, recorded = {id(call) for call in calls}, {id(call) for call in written}
    # A line written twice is one call: the first of an event id stands for it.
    observed: list[Call] = []
    seen: set[str] = set()
    for call in graded_calls(written):
        event = call.runtime_ids.get("event_id")
        if call.trace_mark == _CREWAI_OBSERVER and not (event and event in seen):
            observed.append(call)
            seen.add(event)
    tools = {_tool_key(line.name) for line in observed}
    # A job's repeat too: what makes it one can be gone once the rest is joined.
    theirs = [call for call in calls if not call.handoff and id(call) not in recorded]
    unplaced = [call for call in theirs if _tool_key(call.name) not in tools and call.source != evidence.SPAN]
    found: list[Call] = []
    for tool in sorted(tools):
        lines = [line for line in observed if _tool_key(line.name) == tool and id(line) not in listed]
        left = _left_of(lines, [call for call in theirs if _tool_key(call.name) == tool])
        found.extend(line for line in left if not any(_could_be(call, line) for call in unplaced))
    return found


def _left_of(lines: list[Call], theirs: list[Call]) -> list[Call]:
    """The observer's lines of a tool that none of their calls can be. A call takes the line its id, then its whole
    arguments, then its result says it is; of lines that are the same in all but time, any."""
    lines, theirs = sorted(lines, key=lambda line: line.at), list(theirs)
    if len(theirs) >= len(lines):
        return []
    values = {id(call): (_argument_values(call), _loose(call.result)) for call in (*lines, *theirs)}

    def strength(call: Call, line: Call) -> tuple[bool, bool, bool] | None:
        (mine, result), (others, line_result) = values[id(call)], values[id(line)]
        same_id = bool(_call_id(call)) and _call_id(call) == _call_id(line)
        shared = mine.keys() & others.keys() if mine and others else set()
        if not same_id and any(_unlike(mine[key], others[key]) for key in shared):
            return None
        same_result = _kept_result(call) and _kept_result(line) and not _unlike(result, line_result)
        return same_id, bool(shared), same_result

    fits = {id(call): [(one, line) for line in lines if (one := strength(call, line)) is not None] for call in theirs}
    said = {id(call): _digest_of(call, values) for call in (*lines, *theirs)}
    taken: set[int] = set()
    while True:
        claims = []
        for call in theirs:
            free = [(one, line) for one, line in fits[id(call)] if id(line) not in taken]
            best = max((one for one, _line in free), default=(False,))
            top = [line for one, line in free if one == best]
            if any(best) and len({said[id(line)] for line in top}) == 1:
                claims.append((best, said[id(call)], id(call), top))
        # The strongest claims first; what is left is asked again.
        strongest = max((claim[0] for claim in claims), default=None)
        for _best, _said, by, top in sorted(claims, key=lambda claim: claim[1]):
            line = next((line for line in top if _best == strongest and id(line) not in taken), None)
            if line is not None:
                taken.add(id(line))
                theirs = [call for call in theirs if id(call) != by]
        if not claims:
            break
    lines = [line for line in lines if id(line) not in taken]
    left = list(lines)
    for call in theirs:
        could_be = [line for _one, line in fits[id(call)] if id(line) not in taken] or lines
        if len({said[id(line)] for line in could_be}) == 1:
            could_be = [line for line in left if any(line is one for one in could_be)][:1]
        left = [line for line in left if not any(line is one for one in could_be)]
    return left


def _digest_of(line: Call, values: Mapping[int, tuple[dict[str, Any] | None, Any]]) -> str:
    """What a line says of its call, its time aside: its arguments, its result and how it ended. A value nested too
    deeply to write out says nothing: the line is like no other, so nothing is taken as known of it."""
    try:
        return json.dumps([*values[id(line)], line.arguments, line.ok, line.error], sort_keys=True, default=repr)
    except RecursionError:
        return f"nested too deeply {id(line)}"


def _could_be(call: Call, line: Call) -> bool:
    """Whether a call under another name can be the line's: no argument both kept differs."""
    mine, others = _argument_values(call), _argument_values(line)
    return not (mine and others and any(_unlike(mine[key], others[key]) for key in mine.keys() & others.keys()))


def _of_lines(spans: list[Call], lines: list[Call], others: Sequence[Call] = ()) -> set[int]:
    """The spans, by id, that are one of ``lines``: never more of a tool than it has lines. Nothing of either changes.
    A span whose arguments say nothing of its call is one of them only where its result is that of one of ``lines``
    and of none of ``others``, the lines of the tool that are not to be added."""
    found: set[int] = set()
    for tool in {_tool_key(line.name) for line in lines}:
        mine = [line for line in lines if _tool_key(line.name) == tool]
        rest = [line for line in others if _tool_key(line.name) == tool]
        ours = [
            span
            for span in spans
            if _tool_key(span.name) == tool
            and (
                not span.input_omitted
                or _argument_values(span) is not None
                or (any(_same_kept_result(span, line) for line in mine)
                    and not any(_same_kept_result(span, line) for line in rest))
            )
        ]
        copies = [dataclasses.replace(span, runtime_ids=dict(span.runtime_ids)) for span in ours]
        theirs = [
            dataclasses.replace(line, runtime_ids=dict(line.runtime_ids)) for line in lines if _tool_key(line.name) == tool
        ]
        groups, apart, _can_be = _pair_tool(copies, theirs, set())
        # Which of a group are the lines, nothing says: as many as it has.
        unpaired = [*apart, *(span for left, calls_left in groups for span in left[len(calls_left) :])]
        found |= {id(span) for span, copied in zip(ours, copies) if not any(copied is one for one in unpaired)}
    return found


def _lend_only(
    calls: list[Call],
    from_spans: list[Call],
    lends_only: Callable[[Call], bool],
    unlisted: Sequence[Call] = (),
    listed: Sequence[Call] = (),
    worker_names: Mapping[str, str] | None = None,
) -> tuple[Call, ...]:
    """The calls with what their spans lend, and no call that only a span of those that ``lends_only`` saw, unless it
    is one of ``unlisted`` (and not of ``listed``). A lend never takes a call out of the graded list."""
    graded = {id(call) for call in graded_calls(calls)}
    before = {id(call): _where(call) for call in calls}
    ours = {id(call) for call in calls if call.source != evidence.SPAN}
    # Chosen before any span is joined: a call that could be several takes none that is another's.
    lines = _of_lines([span for span in from_spans if lends_only(span)], list(unlisted), listed) if unlisted else set()
    added = [span for span in from_spans if id(span) in lines]
    merged = _merged([*calls, *added], from_spans, worker_names)
    kept = [call for call in merged if id(call) in before or id(call) in lines or not lends_only(call)]
    stays = {id(call) for call in kept}
    left_out = {call.runtime_ids.get("event_id") for call in merged if id(call) not in stays} - {None}
    for call in kept:
        # A span's own place may be in one that is no call here.
        _delegated, _parent, parent_span_id, relationship = before[id(call)] if id(call) in ours else ("", None, "", "")
        if call.parent_span_id != parent_span_id and call.parent_span_id in left_out:
            # The place a span lent points at a span that is no call here.
            call.parent_span_id, call.relationship = parent_span_id, relationship
    # A lent hand-off mark and parent would read the call as a job repeating the call that launched it. Once is enough:
    # what is put back makes no other call a job.
    still = {id(call) for call in graded_calls(kept)}
    for call in kept:
        if id(call) in graded and id(call) not in still:
            delegated, parent, _place, _relationship = before[id(call)]
            call.delegated_to = delegated
            call.runtime_ids = {key: value for key, value in call.runtime_ids.items() if key != "parent_event_id"}
            # With a mark and a parent of its own it is lost to an added call, which changes no other's reading.
            if parent and not (delegated and added):
                call.runtime_ids["parent_event_id"] = parent
    return _without_tracers(kept)


def tool_routes(contract: Mapping[str, Any]) -> dict[str, str]:
    """Each tool's world route as its entrypoint names it, the name an agent's own trace line may give the call."""
    return {
        str(entry.get("tool")): route
        for entry in contract.get("tool_entrypoints") or []
        if isinstance(entry, Mapping) and entry.get("tool") and (route := str(entry.get("endpoint") or "").strip("/"))
    }


def _read_file_tool_calls(
    runtime: EnvironmentRuntime,
    *,
    strict: bool = False,
    routes: Mapping[str, str] | None = None,
    call_execution_id: str | None = None,
) -> tuple[list[Call], list[Call]]:
    """The attempt's tool-trace file: its written lines and its span lines. No file is no
    evidence either way: the file is removed before the call, and an agent that called no tool
    never writes it. ``strict`` raises `ToolCaptureFailed` when a file is there and cannot be
    read, or when any nonblank record is unreadable."""
    active_call_id = _clean_call_execution_id(call_execution_id)
    path = _tool_trace_file(runtime)
    if path is None or not path.is_file():
        return [], []
    calls: list[Call] = []
    # Agent-written calls not yet timed by the hook line for the same call.
    untimed: list[Call] = []
    # The hook's lines, paired once every line is read: either may be written first.
    hooked: list[Call] = []
    from_spans: list[Call] = []
    # Hand-offs written when the worker started: kept only for a tool call that never wrote its own line.
    opened: list[Call] = []
    try:
        lines = _trial_trace_text(runtime, path).splitlines()
    except OSError as exc:
        if strict:
            raise _TraceFileReadFailed(
                f"tool_trace file unreadable: {type(exc).__name__}", [], []
            ) from None
        return [], []
    # Records that cannot be read as a call: a cut JSON line, a value that is not an object, a
    # record with no name, or a hook line that fails its check. Lenient reads skip these; strict
    # reads report partial evidence.
    hook_token = _hook_auth_token(runtime)
    unreadable = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            unreadable += 1
            continue
        if not isinstance(parsed, dict):
            unreadable += 1
            continue
        if not _verify_hook_record(parsed, hook_token):
            unreadable += 1
            continue
        record = _storable(parsed)
        line_call_id = _clean_call_execution_id(record.get("call_execution_id"))
        if active_call_id and line_call_id and line_call_id != active_call_id:
            continue
        if record.get("kind") == HAND_OFF_UNRECORDED:
            # Not a call: the agent's observer could not write a hand-off (`hand_off_notices`).
            continue
        name = record.get("name")
        if not isinstance(name, str) or not name:
            unreadable += 1
            continue
        arguments = record.get("arguments")
        if isinstance(arguments, str) and not arguments.strip():
            # A span that recorded no arguments.
            arguments = {}
        elif isinstance(arguments, str):
            try:
                arguments = _storable(json.loads(arguments))
            except (ValueError, RecursionError):
                arguments = {"raw": arguments}
        if not isinstance(arguments, dict):
            arguments = {}
        output = record.get("output")
        # The proxy's failure answer the agent's tool handed back as its value is a failed call, never a result.
        # The tracer already bounded this value. A second cut would remove its cut note.
        value = _structured(output, already_bounded=record.get("truncated") is True)
        failed = door_failure(value)
        is_error = bool(record.get("is_error", False)) or failed is not None
        raw_at = record.get("at")
        result = None if is_error else value
        if record.get("source") == _SPAN_SOURCE:
            if _langchain_arguments(arguments):
                result = _unwrapped_result(result)
            arguments = _unwrapped_arguments(arguments)
        # Text read as JSON just now may hold what its own text did not.
        arguments, result = _storable(arguments), _storable(result)
        raw_error = _storable(failed)
        if not raw_error and is_error:
            output_text = str(output).strip() if output is not None else ""
            span_error = str(record.get("error") or "").strip()
            raw_error = output_text or span_error or NO_ERROR_GIVEN
        inspected_result: Any = result
        if _framework_message(result):
            written = result["output"]
            _, unwrapped = (
                _message_text.__wrapped__(written)
                if len(written) > _MESSAGE_CACHED_CHARS
                else _message_text(written)
            )
            if unwrapped is not None:
                inspected_result = unwrapped
        call = Call(
            name=name,
            arguments=arguments,
            result=result,
            ok=not is_error,
            error=raw_error,
            **tool_call_attribution(record),
            runtime_ids=runtime_ids(record),
            handoff=record.get("kind") == "handoff",
            at=float(raw_at) if isinstance(raw_at, (int, float)) else 0.0,
            call_execution_id=line_call_id or active_call_id or "",
            db_error=is_agent_db_error_result(
                inspected_result,
                is_error=is_error,
                error_text=raw_error,
            ),
        )
        ended = record.get("ended_at")
        call.ended_at = float(ended) if isinstance(ended, (int, float)) else 0.0
        mark = record.get("source")
        call.source = evidence.SPAN if mark == _SPAN_SOURCE else evidence.TRACER
        if call.source == evidence.TRACER and isinstance(mark, str):
            call.trace_mark = mark
        scope = record.get("scope")
        if call.source == evidence.SPAN and isinstance(scope, str) and _TRACER_NAME.fullmatch(scope):
            # Until the spans are joined (`_merged`).
            call.trace_mark = scope
        if call.source == evidence.SPAN and call.trace_mark == CREWAI_SCOPE and record.get("nested") is not False:
            call.trace_mark = (_Nested if "nested" in record else _Older)(CREWAI_SCOPE)
        if record.get("source") == _SPAN_SOURCE:
            if _framework_message(call.result):
                # Only the framework's message object around the answer: nothing to hold against the call's own.
                call.output_omitted = True
            (opened if record.get("opened") else from_spans).append(call)
            continue
        if record.get("source") != _LIVEKIT_HOOK_SOURCE:
            # Two lines with one call id are one call written twice: kept once, with the time either carries.
            same = next((one for one in calls if _call_id(call) and _call_id(one) == _call_id(call)), None)
            if same is not None:
                if call.at and not same.at:
                    same.at, same.ended_at = call.at, call.ended_at
                    untimed.remove(same)
                continue
            calls.append(call)
            if not call.at:
                untimed.append(call)
            continue
        hooked.append(call)
    timed: list[tuple[Call, str]] = []
    for call in hooked:
        # The agent's untimed line and the hook's timed line of one call: the same call id, or, when either line has
        # none, the same tool or route, outcome and arguments.
        names = {_tool_key(call.name), _tool_key((routes or {}).get(call.name, ""))} - {""}
        written = next((pending for pending in untimed if _call_id(call) and _call_id(pending) == _call_id(call)), None)
        written = written or next(
            (
                pending
                for pending in untimed
                if not (_call_id(call) and _call_id(pending))
                and _tool_key(pending.name) in names
                and pending.ok == call.ok
                and all(
                    pending.arguments.get(key, _MISSING) == value
                    for key, value in call.arguments.items()
                )
            ),
            None,
        )
        if written is None:
            calls.append(call)
            continue
        untimed.remove(written)
        timed.append((written, written.name))
        written.name, written.at = call.name, call.at
    # The hook times every tool call it runs, so an untimed line identical to a timed call is that call written again.
    for extra in untimed:
        if any(
            not (_call_id(extra) and _call_id(one))
            and _tool_key(extra.name) in {_tool_key(one.name), _tool_key(as_written)}
            and extra.ok == one.ok
            and _alike(extra.arguments, one.arguments)
            and _alike(_loose(extra.result), _loose(one.result))
            for one, as_written in timed
        ):
            calls.remove(extra)
    # A worker still out when the process stopped: its hand-off has no end and no answer, never an invented return.
    seen = {span.runtime_ids.get("event_id") for span in from_spans} - {None}
    for call in opened:
        event_id = call.runtime_ids.get("event_id")
        if event_id not in seen:
            seen.add(event_id)
            from_spans.append(call)
    if strict and unreadable:
        raise _TraceFileReadFailed(
            f"tool_trace file has {unreadable} unreadable record(s)", calls, from_spans
        )
    return calls, from_spans


def _storable(value: Any) -> Any:
    """A value with nothing in it that cannot be stored: no NUL, and no half of a surrogate pair, in its keys too."""

    def clean(one: Any) -> Any:
        if isinstance(one, str):
            one = one.replace("\x00", "")
            try:
                one.encode("utf-8")
            except UnicodeEncodeError:
                one = one.encode("utf-8", "replace").decode("utf-8")
        elif isinstance(one, dict):
            one = {clean(key): held for key, held in one.items()}
            ahead.append((one, list(one)))
        elif isinstance(one, list):
            one = list(one)
            ahead.append((one, range(len(one))))
        return one

    # Not by recursion: a value is cleaned however deeply it is nested.
    ahead: list[tuple[Any, Iterable[Any]]] = []
    value = clean(value)
    while ahead:
        held, places = ahead.pop()
        for at in places:
            held[at] = clean(held[at])
    return value


def declared_worker_ids(bundle_dir: Path | str | None) -> dict[str, str]:
    """Each worker the bundle's contract declares, by the name its framework gives it: `{name: worker id}`. A name that
    is not the worker's alone (`_unique_worker_names`) is left out: an event under it stays as it was, never guessed
    and never rewriting another worker's id."""
    return {name: worker for worker, name in contract_worker_names(bundle_dir).items()}


def _call_id(call: Call) -> str:
    """The id the agent's runtime gave the call, when its trace line carries one."""
    return call.runtime_ids.get("call_id") or call.runtime_ids.get("tool_call_id") or ""


# Said when the agent's trace holds identical untimed lines with no call id: one call written twice or two calls.
CALLS_MAYBE_REPEATED = "calls_maybe_repeated"
# Said when the agent's process turned framework span sources on, when it could not because an instrumentor was not
# installed or did not turn on, and when a source that was on wrote no tool span for a call the agent's own process
# ran. None is a call, and none is missing evidence: the calls are what the other sources recorded.
TOOL_SPANS_ON = "tool_spans_on"
TOOL_SPANS_NOT_INSTALLED = "tool_spans_not_installed"
TOOL_SPANS_NOT_ON = "tool_spans_not_on"
TOOL_SPANS_SILENT = "tool_spans_silent"
TOOL_SPANS_LEFT_OUT = "tool_spans_left_out"
# Where the build switched the spans on, two tracers recorded the same calls and each was counted once, and where too
# many ran at once for the two tracers' records to be compared.
TOOL_SPANS_FOLDED = "tool_spans_folded"
TOOL_SPANS_NOT_COMPARED = "tool_spans_not_compared"
# What the mark hook can note: the frameworks it instruments, each with the package that does
# (`simulation_mark_bootstrap._INSTRUMENTORS`, which can't be imported here, as importing it installs the hook), and its
# four states. The note is written by the agent's own process, so a pair outside these is dropped rather than repeated
# in a notice, and only its first lines are read. A test holds these equal to the hook's.
_OBSERVED_FRAMEWORKS = {
    "agents": "traceai_openai_agents",
    "langchain_core": "traceai_langchain",
    "crewai": "traceai_crewai",
    "google.adk": "traceai_google_adk",
    "autogen_agentchat": "traceai_autogen",
    "smolagents": "traceai_smolagents",
    "claude_agent_sdk": "traceai_claude_agent_sdk",
    "llama_index.core": "traceai_llamaindex",
    "pydantic_ai": "traceai_pydantic_ai",
    "strands": "traceai_strands",
}
_OBSERVED_STATES = frozenset({"on", "process_own", "not_installed", "not_on"})
_LARGEST_OBSERVING_NOTE = 65_536


def _observing(runtime: EnvironmentRuntime) -> set[tuple[str, str]] | None:
    """The framework span sources the agent's process noted (the mark hook's ``.observing`` file beside the trace), as
    a set of framework and state; None when the note is missing or any of it cannot be read."""
    path = _tool_trace_file(runtime)
    if path is None:
        return None
    note = Path(str(path) + ".observing")
    try:
        # The agent's process can write this folder: only a plain file is read, never a pipe or device it left.
        if not note.is_file():
            return None
        with open(note, "rb") as handle:
            raw = handle.read(_LARGEST_OBSERVING_NOTE + 1)
        if len(raw) > _LARGEST_OBSERVING_NOTE:
            # Each process that imports a framework appends its line, so a process started on every turn writes the
            # same lines again: the whole lines that fit say what the rest repeats.
            raw = raw[: raw.rfind(b"\n", 0, _LARGEST_OBSERVING_NOTE) + 1]
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    hook_token = _hook_auth_token(runtime)
    noted: set[tuple[str, str]] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            return None
        if not (isinstance(record, dict) and isinstance(record.get("framework"), str)
                and isinstance(record.get("state"), str)):
            return None
        if not _verify_hook_record(record, hook_token):
            return None
        if record["framework"] in _OBSERVED_FRAMEWORKS and record["state"] in _OBSERVED_STATES:
            noted.add((record["framework"], record["state"]))
    return noted or None


# The tool tracer's note beside the trace (`livekit_tool_trace_bootstrap._note_armed`): the declared tools the agent's
# process traces since its last start.
_ARMED = ".armed"
_HOOK_SIG_FIELD = "_alk_sig"


def _hook_auth_token(runtime: EnvironmentRuntime) -> str | None:
    metadata = getattr(runtime, "metadata", None)
    if not isinstance(metadata, Mapping):
        return None
    token = metadata.get("hook_auth_token")
    return token if isinstance(token, str) and token else None


def _verify_hook_record(record: Mapping[str, Any], token: str | None) -> bool:
    if not token:
        return True
    sig = record.get(_HOOK_SIG_FIELD)
    if not isinstance(sig, str) or not sig:
        return False
    payload = {key: value for key, value in record.items() if key != _HOOK_SIG_FIELD}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    expected = hmac.new(token.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _armed_tools(runtime: EnvironmentRuntime) -> set[str]:
    """The declared tools the agent's process said its tracer is in place for; none when the note is missing or any of
    it cannot be read."""
    path = _tool_trace_file(runtime)
    if path is None:
        return set()
    note = Path(str(path) + _ARMED)
    try:
        # The agent's process can write this folder: only a plain file is read, never a pipe or device it left.
        if not note.is_file():
            return set()
        with open(note, "rb") as handle:
            raw = handle.read(_LARGEST_OBSERVING_NOTE + 1)
        if len(raw) > _LARGEST_OBSERVING_NOTE:
            # Each process of the start adds the tools it found: the whole lines that fit are read, and a tool named
            # only past them reads as not traced.
            raw = raw[: raw.rfind(b"\n", 0, _LARGEST_OBSERVING_NOTE) + 1]
        records = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    except (OSError, ValueError, RecursionError):
        return set()
    hook_token = _hook_auth_token(runtime)
    armed: set[str] = set()
    for record in records:
        if not isinstance(record, dict) or not _verify_hook_record(record, hook_token):
            return set()
        tools = record.get("tools")
        if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
            return set()
        armed.update(tools)
    return armed


def no_call_is_a_result(
    runtime: EnvironmentRuntime,
    bundle_dir: Path | None,
    seam: EvidenceSeam | None,
    *,
    proxy_log_read: bool = False,
) -> bool:
    """Whether a capture that did not fail and holds no call says the agent made none, for every runner: only where
    each tool the contract declares was watched. A tool the agent runs in its own process is watched where the process
    said its tracer found it in place since its last start. A tool the seal put behind the tool proxy (mode `service`
    on `tools-api`, `bundle_author_v2._tools_behind_the_proxy`) is watched where the world has that proxy and its log
    of this trial, the world's table, was read (``proxy_log_read``); a voice runner does not say so, so there such a
    tool is never counted. Whether a trace file is there says nothing: the harness removes it between trials where it
    can, and a hand-off or a span line creates it. The ``http_tool`` seam has no capture surface, so its empty read is
    never whole (`_collect_http_tool_calls`)."""
    if seam is EvidenceSeam.HTTP_TOOL or bundle_dir is None:
        return False
    entries = [
        entry
        for entry in _bundle_contract(Path(bundle_dir)).get("tool_entrypoints") or []
        if isinstance(entry, Mapping) and entry.get("tool")
    ]
    armed = _armed_tools(runtime)
    return bool(entries) and all(
        str(entry["tool"]) in armed
        or (proxy_log_read and entry.get("mode") == "service" and entry.get("service") == "tools-api")
        for entry in entries
    )


def tool_span_notices(
    runtime: EnvironmentRuntime, calls: Sequence[Call], *, silent: bool = True
) -> list[dict[str, Any]]:
    """What the trial's framework span sources were: on, not installed, not turned on, and silent (on, no tool span in
    the trace, while the agent's own process ran a call: a tracer line or a completed call in the agent's account).

    A voice trial says nothing of silence (``silent=False``): its LiveKit worker writes a tracer line for every tool it
    runs, while its framework's spans are read for hand-offs, so a framework with no tool span is no sign of a fault."""
    notices = []
    written, from_spans = _read_file_tool_calls(runtime)
    if _spans_into_an_empty_list(runtime):
        _left, folds, not_compared = _fold_spans(from_spans)
        for (kept, also), count in sorted(folds.items()):
            notices.append(
                {
                    "code": TOOL_SPANS_FOLDED,
                    "message": f"{count} tool {'call was' if count == 1 else 'calls were'} recorded by two tracers, "
                    f"{kept} and {also}; each is read once.",
                }
            )
        if not_compared:
            said = f"{not_compared} tool call records are of tools called too many times at once for two tracers' "
            said += "records to be compared: a call that both recorded is counted twice."
            notices.append({"code": TOOL_SPANS_NOT_COMPARED, "message": said})
    elif _observed_by_crewai(written):
        if left_out := _left_out(calls, written, from_spans):
            said = f"{left_out} CrewAI tool run(s) match no call CrewAI reported and are not counted: tools the app or "
            said += "another tool ran, or calls whose report was lost."
            notices.append({"code": TOOL_SPANS_LEFT_OUT, "message": said})
    from_spans = _read_file_tool_calls(runtime)[1]
    noted = _observing(runtime)
    if noted is None:
        return notices
    on = sorted({framework for framework, state in noted if state in ("on", "process_own")})
    live = sorted({framework for framework, state in noted if state == "on"})
    missing = sorted({framework for framework, state in noted if state == "not_installed"})
    # Tool spans only: a hand-off span says nothing of whether the source recorded the tools.
    tool_spans = [span for span in from_spans if not span.handoff]
    wrote = {span.trace_mark for span in tool_spans}
    # One that turned on after all, in another process or at the process's own asking, is not said to have stayed off.
    declined = sorted(
        {framework for framework, state in noted if state == "not_on"}
        - set(on)
        # A package may name its tracer after a module of its own.
        - {one for one, name in _OBSERVED_FRAMEWORKS.items() if any((w + ".").startswith(name + ".") for w in wrote)}
    )
    if on:
        notices.append({"code": TOOL_SPANS_ON, "message": f"Framework span sources were on for {', '.join(on)}."})
    if missing:
        notices.append(
            {
                "code": TOOL_SPANS_NOT_INSTALLED,
                "message": f"No span source for {', '.join(missing)}: its instrumentor was not installed.",
            }
        )
    if declined:
        notices.append(
            {
                "code": TOOL_SPANS_NOT_ON,
                "message": f"No span source for {', '.join(declined)}: its instrumentor did not turn on.",
            }
        )
    ran = [call for call in graded_calls(calls) if call.source in (evidence.TRACER, evidence.AGENT)]
    if silent and live and ran and not tool_spans:
        notices.append(
            {
                "code": TOOL_SPANS_SILENT,
                "message": f"Spans were on for {', '.join(live)}, but the trace holds no tool span for the calls the "
                "agent ran; the calls are the other sources' records.",
            }
        )
    return notices


def _left_out(calls: Sequence[Call], written: list[Call], from_spans: list[Call]) -> int:
    """How many of CrewAI's spans are none of the trial's calls. Nothing of the calls changes."""

    def left(of: Sequence[Call]) -> int:
        ours, spans = (
            [dataclasses.replace(call, runtime_ids=dict(call.runtime_ids)) for call in some]
            for some in (of, sorted(from_spans, key=_when_ended))
        )
        if any(span.trace_mark and span.trace_mark != CREWAI_SCOPE for span in spans):
            spans, _folds, _not_compared = _fold_spans(spans)
        merged = _merged(ours, spans)
        return sum(_lends_beside_observer(call) for call in merged)

    # The spans of a line that a list from elsewhere may name match a call CrewAI reported, though no call is theirs.
    count = left(sorted(written, key=_when_ended))
    return min(count, left(calls)) if count and calls else count


# Written by the agent's observer (`simulation_worker_events.HAND_OFF_UNRECORDED`) when a hand-off could not be kept.
HAND_OFF_UNRECORDED = "handoff_unrecorded"
HAND_OFFS_INCOMPLETE = "hand_offs_incomplete"


def hand_off_notices(runtime: Any) -> list[dict[str, Any]]:
    """A notice when the agent's observer could not record a hand-off: the trial's hand-offs are then incomplete, never
    read as none."""
    path = _tool_trace_file(runtime) if runtime is not None else None
    if path is None or not path.is_file():
        return []
    try:
        lines = _trial_trace_text(runtime, path).splitlines()
    except OSError:
        return [
            {
                "code": HAND_OFFS_INCOMPLETE,
                "message": "This trial's record of hand-offs between the app's agents could not be read, so its "
                "participants may be missing steps.",
            }
        ]
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict) and record.get("kind") == HAND_OFF_UNRECORDED:
            return [
                {
                    "code": HAND_OFFS_INCOMPLETE,
                    "message": "Some hand-offs between the app's agents could not be recorded, so this trial's "
                    "participants may be missing steps.",
                }
            ]
    return []


def repeated_untimed_notices(calls: Sequence[Call]) -> list[dict[str, Any]]:
    """A notice when two of the trial's calls carry no time and no call id and are identical: the agent's trace
    cannot tell one call written twice from two calls, so both are kept and the reader is told."""
    seen: dict[str, int] = {}
    for call in calls:
        if call.at or call.handoff or _call_id(call):
            continue
        key = json.dumps(
            [_tool_key(call.name), call.ok, _loose_arguments(call.arguments), _loose(call.result)],
            sort_keys=True,
            default=str,
        )
        seen[key] = seen.get(key, 0) + 1
    names = sorted({json.loads(key)[0] for key, count in seen.items() if count > 1})
    if not names:
        return []
    repeated = [call.name for call in calls if _tool_key(call.name) in names and not call.at]
    tools = ", ".join(sorted(set(repeated)))
    return [
        {
            "code": CALLS_MAYBE_REPEATED,
            "message": f"The agent's trace has identical lines for {tools} with no call id, so they may be one call "
            "recorded twice; each is kept as a call.",
        }
    ]


def _tool_key(name: str) -> str:
    """A tool's name as two tracers of one call may spell it ("Delegate work" or "delegate_work")."""
    return "".join(ch for ch in name.lower() if ch.isalnum())


def _keep_recorded_parents(from_spans: list[Call]) -> None:
    """A span's parent stands only when it is a hand-off the spans recorded; a call of an agent run the framework
    records as handed control sits in that control pass, on that record alone (`parent_event_id` and `passed`)."""
    handed = {
        span.runtime_ids.get("event_id")
        for span in from_spans
        if span.delegated_to or span.transferred
    } - {None}
    passed = {
        span.runtime_ids.get("event_id")
        for span in from_spans
        if span.transferred and span.handoff
    } - {None}
    for span in from_spans:
        agent_run = span.runtime_ids.get("parent_event_id")
        if not span.parent_span_id and agent_run in passed:
            span.parent_span_id, span.relationship = agent_run, "observed"
        elif span.parent_span_id and span.parent_span_id not in handed:
            span.parent_span_id, span.relationship = "", ""


# The tracers that write LangChain's runs: the kit's own instrumentor (`get_tracer(__name__)`) and the OpenInference
# one an app may bring. Only their spans can be a tool node's wrapper (`_without_wrapping_spans`).
_LANGCHAIN_TRACERS = frozenset({"traceai_langchain", "openinference.instrumentation.langchain"})


def _without_wrapping_spans(from_spans: list[Call]) -> list[Call]:
    """The spans without LangChain's own wrapper around a tool's span of the same call. A graph's tool node may run a
    tool (an MCP adapter tool) inside a run of its own and trace both: two spans of LangChain's tracer, for one tool,
    with the same arguments, the tool's starting and ending inside the wrapper's, and the wrapper's output only
    LangChain's message object around the answer or the failure the tool's span kept (`_framework_message`). That is
    one call, and the tool's own span is the record of it. Each wrapper takes at most one tool span and each tool span
    answers at most one wrapper, the shortest wrapper first, so two calls at once with one tool span missing stay two.
    Two spans that are not such a pair stay two calls: one after the other, of another tracer, a wrapper whose output
    is the tool's own answer (`_fold_spans`), or two failed spans with no message around either."""
    wrappers = sorted(
        (
            span
            for span in from_spans
            if span.trace_mark in _LANGCHAIN_TRACERS and span.at and span.ended_at and _framework_message(span.result)
        ),
        key=lambda span: span.ended_at - span.at,
    )
    folded: set[int] = set()
    moved: dict[int, Call] = {}
    for outer in wrappers:
        inner = next(
            (
                inner
                for inner in from_spans
                if inner is not outer
                and id(inner) not in folded
                and id(inner) not in moved
                and inner.trace_mark == outer.trace_mark
                and _tool_key(inner.name) == _tool_key(outer.name)
                and inner.ended_at
                and outer.at <= inner.at
                and inner.ended_at <= outer.ended_at
                and _answers_wrapper(outer, inner)
                and _alike(outer.arguments, inner.arguments)
            ),
            None,
        )
        if inner is None:
            continue
        folded.add(id(outer))
        # The tool's span takes the wrapper's place among the agents, as a copy: the caller's spans stay.
        moved[id(inner)] = (
            replace(inner, parent_span_id=outer.parent_span_id, relationship=outer.relationship)
            if inner.parent_span_id in ("", outer.runtime_ids.get("event_id"))
            else inner
        )
    return [moved.get(id(span), span) for span in from_spans if id(span) not in folded]


def _answers_wrapper(outer: Call, inner: Call) -> bool:
    """Whether a tool's span is what the message a wrapper around it kept reports: the tool failed (the message carries
    the failure), or the tool kept its own answer and the wrapper only the message around it."""
    return inner.ok is False or (inner.result not in (None, "") and not _framework_message(inner.result))


def _without_started_jobs(from_spans: list[Call]) -> list[Call]:
    """The spans without a background job's first line where it has its second: it is written when it starts and again
    when it ends, and the later line carries its return."""
    ended = {
        span.runtime_ids.get("event_id")
        for span in from_spans
        if span.delegated_to and span.ended_at
    } - {None}
    return [
        span
        for span in from_spans
        if not (
            span.delegated_to
            and not span.ended_at
            and span.runtime_ids.get("event_id") in ended
        )
    ]


def _is_job(span: Call, named: Mapping[str | None, str]) -> bool:
    """Whether a span is a job's hand-off, which sits under the call that launched it and is not that call again."""
    return bool(span.delegated_to) and named.get(span.runtime_ids.get("parent_event_id")) == span.name


def _without_tracers(calls: Iterable[Call]) -> tuple[Call, ...]:
    """The joined calls: a span's tracer says how it joins and which spans are one call, and is no part of the call."""
    joined = tuple(calls)
    for call in joined:
        if call.source == evidence.SPAN:
            call.trace_mark = ""
    return joined


def _merge_span_calls(
    calls: list[Call], from_spans: list[Call], worker_names: Mapping[str, str] | None = None
) -> tuple[Call, ...]:
    return _without_tracers(_merged(calls, from_spans, worker_names))


def _merged(
    calls: list[Call], from_spans: list[Call], worker_names: Mapping[str, str] | None = None
) -> tuple[Call, ...]:
    """Count a call a framework span and another tracer both report once, with the span's agent, hand-off and times."""
    from_spans = _without_wrapping_spans(_without_started_jobs(from_spans))
    _keep_recorded_parents(from_spans)
    if not calls:
        # A span is written when it ends, so a hand-off lands after the calls it led to.
        return tuple(sorted(from_spans, key=lambda call: call.at))
    launched = {span.runtime_ids.get("event_id"): span.name for span in from_spans}
    merged = list(calls)
    waiting: list[Call] = []
    for span in from_spans:
        if _is_job(span, launched):
            merged.append(span)
        else:
            waiting.append(span)
    span_ids = set(launched) - {None}
    tools: dict[str, tuple[list[Call], list[Call]]] = {}
    for span in waiting:
        tools.setdefault(_tool_key(span.name), ([], []))[0].append(span)
    for call in calls:
        if _tool_key(call.name) in tools:
            tools[_tool_key(call.name)][1].append(call)
    # Door channels are contract ids; compare them only to spans that resolve to a contract id.
    channels = {call.channel: call.worker_label for call in calls if call.channel}
    span_channels: dict[int, str] = {}
    if channels:
        channels.update(worker_names or {})
        workers = [{"id": channel, "name": name} for channel, name in channels.items()]
        span_channels = {id(span): call_worker(span, workers) for span in waiting}
    unknown: set[str | None] = set()
    for spans, natives in tools.values():
        groups, apart, can_be = _pair_tool(spans, natives, span_ids, span_channels)
        # A span no call left could be is a call only the spans saw.
        merged.extend(apart)
        for spans_left, calls_left in groups:
            # Which of these calls each span is, nothing says: their ids and places stay unknown rather than be swapped.
            unknown |= {span.runtime_ids.get("event_id") for span in spans_left}
            # Only a call every one of these spans could be takes what they agree on.
            shared = [call for call in calls_left if all(can_be(span, call) for span in spans_left)]
            if len(spans_left) >= len(calls_left):
                _lend_shared(spans_left, shared)
            # More spans than the calls they could be are more calls than the other tracer saw: each extra is kept,
            # owned by no one.
            extras = [_unowned(span) for span in spans_left[len(calls_left) :]]
            _lend_shared(spans_left, extras)
            merged.extend(extras)
    for call in merged:
        if call.parent_span_id and call.parent_span_id in unknown:
            call.parent_span_id, call.relationship = "", ""
    return tuple(sorted(merged, key=lambda call: call.at))


def _pair_tool(
    spans: list[Call],
    natives: list[Call],
    span_ids: set[str],
    span_channels: Mapping[int, str] | None = None,
) -> tuple[list[tuple[list[Call], list[Call]]], list[Call], Callable[[Call, Call], bool]]:
    """Pair one tool's spans with the calls another tracer saw of it, on evidence that holds across the two tracers'
    clocks: an event id, then arguments and outcome between competing calls, then order when the spans did not
    overlap, then calls that are the same in all but time. Returns the unpaired spans and calls in groups that could be
    each other, the spans that can be none of the calls left, and the test of whether a span could be a call."""
    by_id = {
        call.runtime_ids["event_id"]: call
        for call in natives
        if call.runtime_ids.get("event_id")
    }
    rest: list[Call] = []
    for span in spans:
        own = by_id.pop(span.runtime_ids.get("event_id", ""), None)
        if own is None:
            rest.append(span)
        else:
            _lend_span(span, own)
    # A call holding another span's event id is that span's, whatever else fits.
    free = [
        call for call in natives if call.runtime_ids.get("event_id") not in span_ids
    ]
    values = {id(call): _argument_values(call) for call in [*rest, *free]}

    def fit(span: Call, call: Call) -> tuple[bool, bool] | None:
        """How strongly a span claims a call: matching arguments, then outcome; None when anything both recorded
        differs."""
        if _recorded_differently(span, call, (span_channels or {}).get(id(span), "")):
            return None
        mine, theirs = values[id(span)], values[id(call)]
        if mine is None and theirs and span.delegated_to and _loose(span.delegated_to) in theirs.values():
            # A hand-off's span may keep no arguments (ADK's own transfer span does not): a call whose arguments name
            # the agent it handed to is the strongest claim it has.
            return True, call.ok == span.ok
        shared = (
            mine.keys() & theirs.keys()
            if mine is not None and theirs is not None
            else set()
        )
        if any(_unlike(mine[key], theirs[key]) for key in shared):
            return None
        return bool(shared), call.ok == span.ok

    if len(rest) == 1 and len(free) == 1:
        # Nothing competes, but count alone is not identity: each tracer may have missed a different call.
        if _compatible(rest[0], free[0], fit):
            _lend_span(rest[0], free[0])
            return [], [], lambda _span, _call: False
        return [], rest, lambda _span, _call: False
    contested_spans: list[Call] = []
    contested_calls: list[Call] = []
    while True:
        claims: dict[int, tuple[Call, list[tuple[tuple[bool, bool], Call]]]] = {}
        for span in rest:
            fits = [
                (fit(span, call), call) for call in free if _compatible(span, call, fit)
            ]
            if not fits:
                continue
            best = max(strength for strength, _ in fits)
            top = [call for strength, call in fits if strength == best]
            if len(top) == 1:
                claims.setdefault(id(top[0]), (top[0], []))[1].append((best, span))
        if not claims:
            break
        for call, claimants in claims.values():
            claimants.sort(key=lambda claim: claim[0], reverse=True)
            free = [c for c in free if c is not call]
            if len(claimants) > 1 and claimants[0][0] == claimants[1][0]:
                # Two spans claim one call equally: neither takes it.
                contested_calls.append(call)
                contested_spans.extend(span for _, span in claimants)
                rest = [s for s in rest if not any(s is span for _, span in claimants)]
            else:
                _lend_span(claimants[0][1], call)
                rest = [s for s in rest if s is not claimants[0][1]]
    if rest and len(rest) == len(free) and _pair_in_order(rest, free, fit):
        rest, free = [], []
    rest, free = _pair_interchangeable(rest, free, fit)
    left = [*free, *contested_calls]

    def can_be(span: Call, call: Call) -> bool:
        return _compatible(span, call, fit)

    spans_left = [*rest, *contested_spans]
    apart = [span for span in spans_left if not any(can_be(span, call) for call in left)]
    spans_left = [span for span in spans_left if not any(span is other for other in apart)]
    return _compatible_groups(spans_left, left, can_be), apart, can_be


def _compatible_groups(
    spans: list[Call], calls: list[Call], can_be: Callable[[Call, Call], bool]
) -> list[tuple[list[Call], list[Call]]]:
    """Spans and calls left unpaired, in groups that share no possible pairing: a span counts only against the calls
    it could be, so an unrelated call never absorbs another call's span. Calls no span could be are left out."""
    group = list(range(len(spans)))

    def root(index: int) -> int:
        while group[index] != index:
            group[index] = group[group[index]]
            index = group[index]
        return index

    owner: dict[int, int] = {}
    for at, span in enumerate(spans):
        for position, call in enumerate(calls):
            if not can_be(span, call):
                continue
            if position in owner:
                group[root(at)] = root(owner[position])
            else:
                owner[position] = at
    found: dict[int, tuple[list[Call], list[Call]]] = {}
    for at, span in enumerate(spans):
        found.setdefault(root(at), ([], []))[0].append(span)
    for position, call in enumerate(calls):
        if position in owner:
            found[root(owner[position])][1].append(call)
    return list(found.values())


def _compatible(span: Call, call: Call, fit: Callable[[Call, Call], Any]) -> bool:
    """Whether a span and a call can be one call: nothing both recorded differs, and they agree on the outcome or
    record the same result (two tracers can read one refusal differently)."""
    strength = fit(span, call)
    return strength is not None and (
        strength[1]
        or (_kept_result(span) and _kept_result(call) and _same_result(span, call))
        # CrewAI's observer says a tool reported its own failure; the span says the tool ran.
        or (_both_crewai(span, call) and span.ok)
        or _span_kept_the_refusal(span, call)
    )


def _span_kept_the_refusal(span: Call, call: Call) -> bool:
    """The world refused the call and the framework's span recorded the refusal's own words as the tool's output."""
    return bool(
        call.refused
        and call.error
        and _kept_result(span)
        and call.error in json.dumps(span.result, ensure_ascii=False)
    )


def _kept_result(call: Call) -> bool:
    # A tracer that wrote no output, or only part of it, recorded nothing to compare.
    return call.result not in (None, "") and not call.output_omitted


def _same_kept_result(one: Call, other: Call) -> bool:
    return _kept_result(one) and _kept_result(other) and not _unlike(_loose(one.result), _loose(other.result))


def _both_crewai(span: Call, call: Call) -> bool:
    """A CrewAI span holds what the tool returned, and the kit's CrewAI observer the text CrewAI gave the model in its
    place (its own format, the app's hooks): neither is held against the other."""
    return span.trace_mark == CREWAI_SCOPE and call.trace_mark == _CREWAI_OBSERVER


def _same_result(span: Call, call: Call) -> bool:
    return _both_crewai(span, call) or not _unlike(_loose(span.result), _loose(call.result))


def _unlike(one: Any, other: Any) -> bool:
    """Whether two loose values differ. Nothing says so of two nested too deeply to compare."""
    try:
        return bool(one != other)
    except RecursionError:
        return False


def _alike(one: Any, other: Any) -> bool:
    """Whether two values are the same JSON. Nothing says so of two nested too deeply to compare."""
    try:
        return same_json(one, other)
    except RecursionError:
        return False


def _recorded_differently(
    span: Call,
    call: Call,
    span_channel: str = "",
    *,
    same_result: Callable[[Call, Call], bool] = _same_result,
) -> bool:
    """Whether a span and a call each recorded something about the call that the other contradicts: its result (not for
    a door row), the worker that made it, the worker it handed work to, or whether it was a worker's run. Event ids are
    not compared here: each tracer may number events in its own way, and a shared id is matched before any of this."""
    return (
        # A door row keeps the world's answer, the span the tool's own output: a tool may reshape what the world said,
        # so a door row is never told apart from its span by the answer alone.
        (_kept_result(span) and _kept_result(call) and call.channel is None and not same_result(span, call))
        or _other_worker(span, call, span_channel)
        or bool(
            span.delegated_to
            and call.delegated_to
            and _tool_key(span.delegated_to) != _tool_key(call.delegated_to)
        )
        or span.handoff != call.handoff
    )


def _pair_in_order(
    spans: list[Call], calls: list[Call], fit: Callable[[Call, Call], Any]
) -> bool:
    """Pair spans that did not overlap with the calls in the order each tracer stamped them. Each side is read on its
    own clock, so an offset between the clocks cannot change the pairing; overlapping spans are never paired by time."""
    spans = sorted(spans, key=lambda span: span.at)
    calls = sorted(calls, key=lambda call: call.at)
    # A span with no end may still be running when the next starts.
    apart = all(a.ended_at and a.ended_at < b.at for a, b in zip(spans, spans[1:]))
    stamped = len(calls) == 1 or all(
        a.at and a.at < b.at for a, b in zip(calls, calls[1:])
    )
    if not (
        apart
        and stamped
        and all(_compatible(span, call, fit) for span, call in zip(spans, calls))
    ):
        return False
    for span, call in zip(spans, calls):
        _lend_span(span, call)
    return True


def _pair_interchangeable(
    spans: list[Call], calls: list[Call], fit: Callable[[Call, Call], Any]
) -> tuple[list[Call], list[Call]]:
    """Pair spans whose only fitting calls are the same in all but time: whichever each takes, the trace reads the
    same. Returns the spans and calls left."""
    if not (spans and calls):
        return spans, calls
    alike: dict[str, list[Call]] = {}
    for call in calls:
        alike.setdefault(_digest(call), []).append(call)
    wanting: dict[str, list[Call]] = {}
    for span in spans:
        fitting = [
            digest
            for digest, group in alike.items()
            if _compatible(span, group[0], fit)
        ]
        if len(fitting) == 1:
            wanting.setdefault(fitting[0], []).append(span)
    taken: set[int] = set()
    for digest, claimants in wanting.items():
        if len(claimants) <= len(alike[digest]):
            for span, call in zip(claimants, alike[digest]):
                _lend_span(span, call)
                taken.update((id(span), id(call)))
    return (
        [span for span in spans if id(span) not in taken],
        [call for call in calls if id(call) not in taken],
    )


def _argument_values(call: Call) -> dict[str, Any] | None:
    """A call's arguments as both tracers would agree on them ("5" and 5 alike), or None when it kept none whole. A
    CrewAI span may have withheld some, or a part of some: the rest is whole."""
    if call.trace_mark == CREWAI_SCOPE and call.input_omitted and set(call.arguments) != {"raw"}:
        shown = {key: _shown(_loose(value)) for key, value in call.arguments.items()}
        return {key: value for key, value in shown.items() if value is not _WITHHELD} or None
    if call.input_omitted or not call.arguments or set(call.arguments) == {"raw"}:
        return None
    return {key: _loose(value) for key, value in call.arguments.items()}


class _Withheld:
    """A value a span withheld: it can be any value."""

    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        return True


_WITHHELD = _Withheld()


def _shown(value: Any) -> Any:
    """A CrewAI span's value with each withheld one in it able to be any, or `_WITHHELD` where nothing else is left."""
    held = list(value.values()) if isinstance(value, dict) else value
    if isinstance(held, list) and held:
        try:
            held = [_shown(one) for one in held]
        except RecursionError:
            return _WITHHELD
        if all(one is _WITHHELD for one in held):
            return _WITHHELD
        return dict(zip(value, held)) if isinstance(value, dict) else held
    return _WITHHELD if isinstance(value, str) and crewai_withheld(value) else value


def _loose(value: Any) -> Any:
    """A value as two traces of one call may each give it: JSON text read as its value, and any number as a float,
    nested values too; `true` stays `true`, never the number 1. One nested too deeply to walk is left as it came."""
    try:
        return _loosened(value)
    except RecursionError:
        return value


def _loosened(value: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, dict):
        return {key: _loosened(one) for key, one in value.items()}
    if isinstance(value, list):
        return [_loosened(one) for one in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return value


def _digest(call: Call) -> str:
    """Everything a call carries but its times and the names of the sources that saw it."""
    fields = {
        key: value
        for key, value in vars(call).items()
        if key not in ("at", "ended_at", *evidence.FIELDS)
    }
    if call.source == evidence.AGENT:
        # The agent's own account carries the agent's call ids, and two of its calls alike in all else are as
        # interchangeable as they were when it carried none.
        fields["runtime_ids"] = {
            key: value for key, value in call.runtime_ids.items() if key not in ("call_id", "tool_call_id")
        }
    return json.dumps(fields, sort_keys=True, default=repr)


def _unowned(span: Call) -> Call:
    return dataclasses.replace(
        span,
        worker_id="",
        worker_label="",
        delegated_to="",
        transferred=False,
        runtime_ids={},
        parent_span_id="",
        relationship="",
    )


def _lend_shared(spans: list[Call], calls: list[Call]) -> None:
    """Give calls no span can be told apart from what every one of their spans agrees on: a hand-off or worker that
    certainly happened, whichever call is whose."""

    def agreed(read: Callable[[Call], Any]) -> Any:
        values = {read(span) for span in spans}
        return values.pop() if len(values) == 1 else None

    worker = agreed(lambda span: (span.worker_id, span.worker_label))
    delegated_to = agreed(lambda span: span.delegated_to)
    transferred = agreed(lambda span: span.transferred)
    for call in calls:
        if worker and not (call.worker_id or call.worker_label):
            call.worker_id, call.worker_label = worker
        call.delegated_to = call.delegated_to or delegated_to or ""
        call.transferred = call.transferred or bool(transferred)


def _worker_names(call: Call) -> set[str]:
    return {_tool_key(name) for name in (call.worker_id, call.worker_label) if name}


def _other_worker(span: Call, call: Call, span_channel: str) -> bool:
    """Compare contract ids for a worker's door row and framework names for other records."""
    if call.channel and call.channel == call.worker_id:
        return bool(span_channel and span_channel != call.channel)
    mine, theirs = _worker_names(span), _worker_names(call)
    return bool(mine and theirs and not (mine & theirs))


_EVENT_IDS = ("event_id", "parent_event_id", "started_event_id")


def _lend_span(span: Call, other: Call) -> None:
    """Give another tracer's call the span's agent, hand-off and times, keeping what it recorded itself. The span is
    listed as having seen the call; it never takes the call's graded facts (tool_evidence.py)."""
    if not (other.worker_id or other.worker_label):
        other.worker_id, other.worker_label = span.worker_id, span.worker_label
    other.delegated_to = other.delegated_to or span.delegated_to
    other.transferred = other.transferred or span.transferred
    other.ended_at = other.ended_at or span.ended_at
    if not other.runtime_ids or (
        other.source == evidence.AGENT and not any(other.runtime_ids.get(key) for key in _EVENT_IDS)
    ):
        # The span's place among the agents goes with its event ids: a parent is an id in the same record. The record's
        # own ids stay; the span supplies only those it lacks. The agent's own account carries the call id the agent
        # gave, and still takes the span's event ids; any other record with an id of its own keeps what it has.
        other.runtime_ids = {**span.runtime_ids, **other.runtime_ids}
        other.parent_span_id, other.relationship = (
            span.parent_span_id,
            span.relationship,
        )
    # When the kept call failed without real error words and the paired span carries a real error,
    # adopt the span's words so the merged record never loses the error.
    if not other.ok and not _has_real_error(other) and not span.ok and _has_real_error(span):
        other.error = span.error
    # The call's time is not a graded fact: it comes from the source that measured it. A span starts when the call
    # does; another tracer may stamp a call only once it reads its result.
    other.at = span.at or other.at
    evidence.seen(other, span.source or evidence.SPAN)


def _target_metrics(case: Any) -> dict[str, Any] | None:
    """The agent under test's own usage, cost and latency, as its provider reported them.

    Shares the SDK result path's extraction so hosted and SDK runs report the same numbers.
    """
    target = target_provider_usage(case) if case is not None else None
    if target is None:
        return None
    reported = {
        "usage": target.usage,
        "cost_cents": target.cost_cents,
        "latency": target.latency,
        "provider_call_id": target.call_id,
        "provider_end_reason": target.ended_reason,
    }
    return {
        "provider": target.provider,
        **{key: value for key, value in reported.items() if value is not None},
    }


def _collect_provider_tool_calls(case: Any) -> tuple[Call, ...]:
    """Translate provider-reported tool evidence into scheduler calls.

    LiveKit's legacy report conversion stores per-case evidence in
    ``result.metadata.evidence``; canonical reports may populate
    ``case.evidence`` directly. Accept both shapes so hosted execution is not
    coupled to the report representation.
    """
    sources: list[Any] = list(getattr(case, "evidence", None) or [])
    result = getattr(case, "result", None)
    result_metadata = getattr(result, "metadata", None)
    if isinstance(result_metadata, Mapping):
        embedded = result_metadata.get("evidence")
        if isinstance(embedded, list):
            sources.extend(embedded)

    calls: list[Call] = []
    for source in sources:
        if hasattr(source, "model_dump"):
            source = source.model_dump(mode="json", exclude_none=True)
        if not isinstance(source, Mapping):
            continue
        metadata = source.get("metadata")
        if not isinstance(metadata, Mapping):
            continue
        raw_calls = metadata.get("tool_calls")
        if not isinstance(raw_calls, list):
            continue
        for raw in raw_calls:
            if not isinstance(raw, Mapping):
                continue
            name = raw.get("name")
            if not isinstance(name, str) or not name:
                continue
            arguments: Any = raw.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = {"raw": arguments}
            if not isinstance(arguments, dict):
                arguments = {}
            ok = logged_ok(raw.get("ok", True))
            raw_at = raw.get("at")
            at = float(raw_at) if isinstance(raw_at, (int, float)) else 0.0
            structured_result = _structured(raw.get("result")) if ok else None
            error_text = str(raw.get("error") or "")
            calls.append(
                Call(
                    name=name,
                    arguments=arguments,
                    result=structured_result,
                    ok=ok,
                    error=error_text,
                    refused=not ok,
                    at=at,
                    db_error=is_agent_db_error_result(
                        structured_result,
                        is_error=not ok,
                        error_text=error_text,
                        refused=not ok,
                    ),
                )
            )
    return tuple(calls)


# A served tool the platform says was called and the world never ran is no evidence it was.
WORLD_RAN_NONE = "the platform reports calls of the world's tools, and the world ran none"


def _served_tools(bundle_dir: Path, contract: Mapping[str, Any]) -> set[str]:
    """Every name the world's tool server answers to or traces under: the agent's tools and the
    environment's. A call under any of them either reached the world or was not made there."""
    from .releases import TOOL_SERVER_DIRECTORY, TOOLS, attached_tool_names, load_tools

    served = {str(tool.get("name") or "") for tool in contract.get("tools") or []}
    server = Path(bundle_dir) / TOOL_SERVER_DIRECTORY
    if (server / TOOLS).is_file():
        served |= {tool.name for tool in load_tools(server)}
        served |= attached_tool_names(server)
    return served


def _langchain_arguments(arguments: dict[str, Any]) -> bool:
    return set(arguments) == {"input"} and isinstance(arguments["input"], str)


def _unwrapped_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    if not _langchain_arguments(arguments):
        return arguments
    inner = _structured(arguments["input"])
    return inner if isinstance(inner, dict) else arguments


def _unwrapped_result(result: Any) -> Any:
    if isinstance(result, dict) and set(result) == {"output"} and not _framework_message(result):
        return _structured(result["output"])
    return result


def _framework_message(result: Any) -> bool:
    """Whether a span recorded a tool's answer only as the framework's message object (LangChain's
    `{"output": "content='...' name=... tool_call_id=..."}`): that text is not the result the agent's own report
    gives, so comparing them would part one call into two."""
    return (
        isinstance(result, dict)
        and set(result) == {"output"}
        and isinstance(result["output"], str)
        and result["output"].startswith("content=")
    )


# A message longer than the recorder keeps a value (`simulation_worker_events._PAYLOAD_MAX`) is read each time and
# not cached: only a line past that bound is this long, and kept for the process's life such texts grow without end.
_MESSAGE_CACHED_CHARS = 4096


@functools.lru_cache(maxsize=1024)
def _message_text(written: str) -> tuple[bool, Any]:
    """Whether a framework's message has one whole quoted text, with another field or nothing after it, and that text
    as a result is read. Python's own tokenizer and literal reader find it; anything else is no text."""
    raw = parse_framework_message_content(written)
    if raw is None:
        return False, None
    text = _structured(raw)
    # A text as long as the cut may be one cut off, on either side.
    whole = isinstance(text, (dict, list)) or (
        isinstance(text, str) and len(text) < _RESULT_TRUNCATE_CHARS
    )
    return whole, text


def _read_message(call: Call) -> tuple[bool, Any]:
    if not _framework_message(call.result):
        return False, None
    written = call.result["output"]
    if len(written) > _MESSAGE_CACHED_CHARS:
        return _message_text.__wrapped__(written)
    return _message_text(written)


def _is_its_text(message: Call, other: Call) -> bool:
    """Whether what the other recorded, whole, is the text of the first one's message."""
    readable, text = _read_message(message)
    return bool(
        readable
        and message.ok
        and other.ok
        and _kept_result(other)
        and _alike(text, other.result)
    )


def _is_other_text(message: Call, other: Call) -> bool:
    """Whether what the other recorded, whole, is another text than that of the first one's message."""
    readable, text = _read_message(message)
    return bool(
        readable
        and _kept_result(other)
        and type(text) is type(other.result)
        and not _alike(text, other.result)
    )


def _structured(value: Any, *, already_bounded: bool = False) -> Any:
    """A tool result that arrives as the text of a dict or list is read back into one, so checks see one shape."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text[:1] in ("{", "["):
        for parse in (json.loads, ast.literal_eval):
            try:
                parsed = parse(text)
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                continue
            if isinstance(parsed, (dict, list)):
                return parsed
    return value if already_bounded else _truncate(value)


def _truncate(value: str, *, limit: int = _RESULT_TRUNCATE_CHARS) -> str:
    return value if len(value) <= limit else value[:limit]


def _materialize_vertex_adc(
    secret_values: Mapping[str, str],
    work_directory: Path,
    environ: dict[str, str],
) -> Path | None:
    """Materialize caller-lane Vertex credentials for Google ADC.

    API-key auth needs no file. For Vertex, GOOGLE_APPLICATION_CREDENTIALS_JSON is resolved from
    the platform vault and written mode-0600 under the job work directory; the sandbox is
    ephemeral and the file is removed when the guest exits/deletes.
    """
    raw = secret_values.get(GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS)
    if not raw or environ.get(GOOGLE_APPLICATION_CREDENTIALS_ALIAS):
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CallAborted(
            "voice_capability_unavailable: GOOGLE_APPLICATION_CREDENTIALS_JSON is invalid"
        ) from exc
    if not isinstance(parsed, dict):
        raise CallAborted(
            "voice_capability_unavailable: GOOGLE_APPLICATION_CREDENTIALS_JSON must be an object"
        )
    credential_dir = work_directory / ".caller-credentials"
    credential_dir.mkdir(parents=True, exist_ok=True)
    fd, path_text = tempfile.mkstemp(
        prefix="google-", suffix=".json", dir=credential_dir
    )
    path = Path(path_text)
    try:
        os.write(fd, raw.encode("utf-8"))
    finally:
        os.close(fd)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    environ[GOOGLE_APPLICATION_CREDENTIALS_ALIAS] = str(path)
    return path


# --- the runner ----------------------------------------------------------------------------


class TrialRecords:
    """The world's records at each trial's start, and the run's seeded start: what World changes compares a trial's
    end against, and whether it started clean. Snapshots are read on a connection that cannot write; one that cannot
    be read is sealed as unreadable, never a failed trial."""

    def __init__(
        self,
        sealed_seed: Callable[[], dict[str, str] | None] | None = None,
        *,
        require_sealed_seed: bool = False,
    ) -> None:
        self.seeded: dict[str, str] | None = None
        # What every trial's start is compared against: the seed's digest the build took at seal time (never a
        # connection to the template every world is reset from); trial 1's start only when none was sealed
        # (disabled on simulated-site runs, where a missing sealed seed reads `unknown`, never `first_trial`).
        self.seeded_from = ""
        self._sealed_seed = sealed_seed
        self._require_sealed_seed = require_sealed_seed
        self._seeded_taken = False
        self._starts: dict[Any, tuple[Any, dict[str, Any]]] = {}
        self._read_before_setup: set[Any] = set()
        self._lock = threading.Lock()

    @staticmethod
    def _read(dsn: str | None, moment: str) -> Any:
        """The world's records now, or None when they cannot be read."""
        from .world_snapshot import snapshot

        try:
            return snapshot(dsn) if dsn else None
        except Exception as exc:  # noqa: BLE001 - only the type: a database error can carry the world's password
            logger.debug("trial %s records unreadable: %s", moment, type(exc).__name__)
            return None

    def start(self, key: Any, dsn: str | None) -> None:
        """Read the world's records at a trial's start, after its reset and before its pre-run sessions write theirs:
        whether it started from the sealed seed, and what World changes compares its end against. Without a sealed seed
        to read, the first trial's start stands in for it, and every start says which it was compared against."""
        from .world_snapshot import digest, start_state

        taken = self._read(dsn, "start")
        start = digest(taken) if taken is not None else None
        with self._lock:
            if not self._seeded_taken:
                self._seeded_taken = True
                sealed = self._sealed_seed() if self._sealed_seed is not None else None
                if sealed:
                    self.seeded, self.seeded_from = sealed, "sealed_seed"
                elif self._require_sealed_seed:
                    self.seeded, self.seeded_from = None, "sealed_seed"
                else:
                    self.seeded, self.seeded_from = start, "first_trial"
            self._starts[key] = (taken, {**start_state(self.seeded, start), "against": self.seeded_from})

    def before_setup(self, key: Any, dsn: str | None) -> None:
        """Read a trial's start before its scenario's setup writes the records the scenario starts from, so whether it
        started from the seed is never the setup's own writes."""
        self.start(key, dsn)
        with self._lock:
            self._read_before_setup.add(key)

    def started(self, key: Any, state: dict[str, Any]) -> None:
        """Whether a trial started from the seed, as read before its setup in another process: kept as it is, and its
        records are read as its call begins."""
        with self._lock:
            self._starts[key] = (None, state)
            self._read_before_setup.add(key)

    def enable_sealed_seed_requirement(self) -> None:
        """Require a sealed seed digest (so missing seed reads `unknown`, never `first_trial`)."""
        with self._lock:
            self._require_sealed_seed = True

    def peek_start(self, key: Any) -> dict[str, Any] | None:
        """Read a trial's recorded start without consuming it."""
        with self._lock:
            found = self._starts.get(key)
        return dict(found[1]) if found is not None else None

    def start_of(self, key: Any) -> dict[str, Any] | None:
        """Whether a trial started from the seed, as read before its setup, handed on to the process that runs it."""
        with self._lock:
            found = self._starts.pop(key, None)
            self._read_before_setup.discard(key)
        return found[1] if found is not None else None

    def begin(self, key: Any, dsn: str | None) -> None:
        """Read a trial's records as its call begins: what World changes compares its end against. Its start is read
        now unless it was read before its setup."""
        with self._lock:
            read = key in self._read_before_setup
            self._read_before_setup.discard(key)
        (self.rebase if read else self.start)(key, dsn)

    def rebase(self, key: Any, dsn: str | None) -> None:
        """Read a trial's records again once its pre-run sessions wrote theirs, so World changes shows only what the
        trial itself changed. Whether it started from the seed stays as read before them: pre-run sessions differ by
        scenario, and are shown apart, under Before the run."""
        taken = self._read(dsn, "start")
        with self._lock:
            if key in self._starts:
                self._starts[key] = (taken, self._starts[key][1])

    def end(self, key: Any, dsn: str | None) -> dict[str, Any]:
        """The trial's records before and after (`records`) and whether it started from the seed (`start`)."""
        from .world_snapshot import diff

        with self._lock:
            before, start = self._starts.pop(key, (None, {"state": "unknown", "tables": []}))
        after = self._read(dsn, "end") if before is not None else None
        if before is None or after is None:
            return {"records": {"unreadable": True}, "start": start}
        # The end state itself is kept apart (`END_STATE_KEY`): stored as its own artifact, never in the transcript.
        return {"records": diff(before, after), "start": start, END_STATE_KEY: after}


async def record_before_setup(
    records: TrialRecords,
    reset_ms_by_key: dict[int, int],
    runtime: EnvironmentRuntime,
    *,
    reset_ms: int | None = None,
) -> dict[str, Any] | None:
    """Record a trial's pre-setup start state and optional lease reset duration for a runner."""
    if runtime.endpoints.get("site") is not None:
        records.enable_sealed_seed_requirement()
    world_db = runtime.endpoints.get("world_db")
    dsn = world_db.address if world_db is not None and world_db.protocol == "postgres" else None
    await asyncio.to_thread(records.before_setup, id(runtime), dsn)
    if reset_ms is not None:
        reset_ms_by_key[id(runtime)] = reset_ms
    else:
        reset_ms_by_key.pop(id(runtime), None)
    state = records.peek_start(id(runtime))
    if state is None:
        return None
    return {**state, **({"reset_ms": reset_ms} if reset_ms is not None else {})}


def sealed_seed(work_directory: Path) -> Callable[[], dict[str, str] | None]:
    """The seed's digest the build took at seal time (`seed_digest` in its build output), read from that file alone.
    None when the build output is missing or holds no single store's digest."""

    def seed() -> dict[str, str] | None:
        try:
            build = json.loads((Path(work_directory) / "artifacts" / "build.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        sealed = [
            store["seed_digest"]
            for store in build.get("stores") or []
            if isinstance(store, dict) and isinstance(store.get("seed_digest"), dict) and store["seed_digest"]
        ]
        return {str(table): str(hashed) for table, hashed in sealed[0].items()} if len(sealed) == 1 else None

    return seed


# What `TrialRecords.end` carries the trial's end snapshot under, for `upload_end_state`.
END_STATE_KEY = "_end_state"
END_STATE_SCHEMA = "futureagi.world-state.v1"


async def upload_end_state(
    adapter: Any, scenario_key: str, sealed: dict[str, Any], log: Sequence[Mapping[str, Any]] | None
) -> str | None:
    """Store the world's records at the trial's end and its action log as the trial's `world_state` artifact, so a
    fixed check can grade the trial again without calling the agent; pops the snapshot out of `sealed`. Nothing is
    stored when the end could not be read."""
    end = sealed.pop(END_STATE_KEY, None)
    if end is None:
        return None
    body = {
        "schema": END_STATE_SCHEMA,
        "tables": {table: list(rows.values()) for table, rows in end.tables.items()},
        "skipped": list(end.skipped),
        "action_log": [dict(row) for row in log or []],
    }
    try:
        return await adapter.upload_artifact(
            json.dumps(body, sort_keys=True, default=str).encode("utf-8"),
            kind=ArtifactKind.WORLD_STATE,
            scenario_key=scenario_key,
        )
    except Exception as exc:  # noqa: BLE001 - a lost end state never fails the trial
        logger.warning("trial end state not stored: %s", type(exc).__name__)
        return None


# Sealed instead of World changes when the agent's tools run where the world's door cannot see them.
NOT_RECORDED = {"recorded": False, "why": "in_process_tools"}
# Sealed instead when the bundle has no world door and the agent's calls reached none: built before the door.
SEALED_WITHOUT_DOOR = {"recorded": False, "why": "sealed_without_door"}


def sealed_without_door(
    endpoints: Mapping[str, Any], calls: Sequence[Call], log: Sequence[Mapping[str, Any]] | None
) -> bool:
    """Whether a trial ran on a seal with no world door, tool proxy or site server while the agent's calls passed
    no door: what it changed in the world is unknown."""
    return (
        endpoints.get("world_door") is None
        and endpoints.get("tool_proxy") is None
        and endpoints.get("site") is None
        and calls_passed_no_door(calls, log)
    )


def calls_passed_no_door(calls: Sequence[Call], log: Sequence[Mapping[str, Any]] | None) -> bool:
    """Whether the agent's own trace holds calls the trial graded while the world's action log, read, holds none of
    the agent's attempts: its tools ran where no door stood."""
    from .world_door import AGENT, is_attempt

    return (
        log is not None
        and bool(graded_calls(calls))
        and not any(is_attempt(row) and (row.get("actor_id") or AGENT) == AGENT for row in log)
    )


class CallRunnerImpl:
    """Satisfies `hosted_scheduler.CallRunner`. See the module docstring for the three
    sub-systems this class implements."""

    # Voice places a call rather than sending an authored opening message.
    sends_starts_with = False
    # Only caller facts and the selected phone are sent from the voice fixture.
    projects_voice_fixture = True

    @property
    def replays_pre_run(self) -> bool:
        return (
            getattr(self._context, "evidence_seam", EvidenceSeam.TOOL_TRACE)
            is EvidenceSeam.TOOL_TRACE
            and actors_on(job_actors_switch(self._context.job))
        )

    def __init__(
        self,
        adapter: ArtifactUploader,
        context: CallRunnerContext,
        *,
        place_call: PlaceCall | None = None,
        environ: dict[str, str] | None = None,
    ) -> None:
        self._adapter = adapter
        self._context = context
        self._place_call = place_call
        # A place-call that takes `stop_when`, and the call worker, which gets the stop as a signal, hang up at the
        # next turn boundary on a user stop; the scheduler gives them the seal bound to do so before it cuts the task.
        self.stops_at_turn_boundary = place_call is None or _takes_stop_when(place_call)
        self._is_site = is_site_bundle(
            context.bundle_dir, metadata=getattr(context.job, "metadata", None)
        )
        self._records = TrialRecords(
            sealed_seed(context.work_directory),
            require_sealed_seed=self._is_site,
        )
        self._reset_ms: dict[int, int] = {}
        simulator_secret_values = _canonical_simulator_secrets(
            context.simulator_provider_secret_values
        )
        # Local SDK runs remain BYOK and historically carry simulator keys in the one local
        # target map. Hosted runs deliberately do not fall back: their simulator credentials must
        # come from platform configuration and must not be confused with customer-agent keys.
        job_google_credentials = False
        job_google_settings: dict[str, str] = {}
        if context.job.execution is ExecutionMode.LOCAL:
            for alias in (
                LIVEKIT_URL_ALIAS,
                LIVEKIT_API_KEY_ALIAS,
                LIVEKIT_API_SECRET_ALIAS,
                DEEPGRAM_API_KEY_ALIAS,
                CARTESIA_API_KEY_ALIAS,
                GEMINI_API_KEY_ALIAS,
                GOOGLE_API_KEY_ALIAS,
                GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS,
                OPENAI_API_KEY_ALIAS,
                SIMULATOR_LLM_PROVIDER_ALIAS,
                SIMULATOR_LLM_MODEL_ALIAS,
                SIMULATOR_STT_PROVIDER_ALIAS,
                SIMULATOR_STT_MODEL_ALIAS,
                SIMULATOR_TTS_PROVIDER_ALIAS,
                SIMULATOR_TTS_MODEL_ALIAS,
            ):
                if alias not in simulator_secret_values:
                    value = context.target_provider_secret_values.get(alias)
                    if value:
                        simulator_secret_values[alias] = value
                        if alias == GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS:
                            job_google_credentials = True
            # The job's Google settings go with the job's own credentials file, not before.
            for alias in _JOB_GOOGLE_SETTING_ALIASES:
                value = context.target_provider_secret_values.get(alias)
                if value:
                    job_google_settings[alias] = value
        # Provider libraries read ambient credentials. Supply a private snapshot to
        # each call subprocess, never export credentials into the parent process.
        ambient = os.environ if environ is None else environ
        target_environ = _allowlisted_ambient_env(dict(ambient))
        allowed = (
            {
                value
                for name, value in globals().items()
                if name.endswith("_ALIAS") and isinstance(value, str)
            }
            | SIMULATOR_MODEL_ENV
            | {"FI_HOSTED_DISPATCH_ACK", "ALK_VOICEMAIL_SCENARIOS"}
        )
        target_environ.update(
            {key: value for key, value in ambient.items() if key in allowed}
        )
        connector = _resolve_connector(
            context.job, context.target_provider_secret_values
        )
        target_aliases = [
            VAPI_API_KEY_ALIAS,
            VAPI_PUBLIC_API_KEY_ALIAS,
            RETELL_API_KEY_ALIAS,
        ]
        if connector == "livekit":
            target_aliases.extend(
                [LIVEKIT_API_KEY_ALIAS, LIVEKIT_API_SECRET_ALIAS, LIVEKIT_URL_ALIAS]
            )
        for alias in target_aliases:
            value = context.target_provider_secret_values.get(alias)
            if value:
                target_environ[alias] = value
        # The job's own credentials file is in effect only if it is the one copied from the job's
        # target values and no GOOGLE_APPLICATION_CREDENTIALS is set (_materialize_vertex_adc
        # writes the file only then). Then the job's project, location and Vertex switch replace
        # the host's and the platform's, which would otherwise win. Otherwise they are dropped.
        if job_google_credentials and not target_environ.get(
            GOOGLE_APPLICATION_CREDENTIALS_ALIAS
        ):
            for alias in _JOB_GOOGLE_SETTING_ALIASES:
                target_environ.pop(alias, None)
                simulator_secret_values.pop(alias, None)
            target_environ.update(job_google_settings)
        for alias in (
            LIVEKIT_URL_ALIAS,
            LIVEKIT_API_KEY_ALIAS,
            LIVEKIT_API_SECRET_ALIAS,
            DEEPGRAM_API_KEY_ALIAS,
            CARTESIA_API_KEY_ALIAS,
            GEMINI_API_KEY_ALIAS,
            GOOGLE_API_KEY_ALIAS,
            GOOGLE_APPLICATION_CREDENTIALS_JSON_ALIAS,
            GOOGLE_CLOUD_PROJECT_ALIAS,
            GOOGLE_CLOUD_LOCATION_ALIAS,
            GOOGLE_GENAI_USE_VERTEXAI_ALIAS,
            OPENAI_API_KEY_ALIAS,
            SIMULATOR_LLM_PROVIDER_ALIAS,
            SIMULATOR_LLM_MODEL_ALIAS,
            SIMULATOR_STT_PROVIDER_ALIAS,
            SIMULATOR_STT_MODEL_ALIAS,
            SIMULATOR_TTS_PROVIDER_ALIAS,
            SIMULATOR_TTS_MODEL_ALIAS,
            SIP_OUTBOUND_TRUNK_ID_ALIAS,
            SIP_OUTBOUND_FROM_NUMBER_ALIAS,
            BACKGROUND_NOISE_ALIAS,
            BACKGROUND_NOISE_CATALOG_ALIAS,
            BACKGROUND_NOISE_VOLUME_ALIAS,
            CALLER_BARGE_IN_RATE_ALIAS,
        ):
            value = simulator_secret_values.get(alias)
            if value:
                # Platform-owned simulator credentials already present in the hosted control
                # process win.  Target credentials are retained only as the local-SDK fallback.
                target_environ.setdefault(alias, value)
        self._environ = target_environ
        self._adc_path = _materialize_vertex_adc(
            simulator_secret_values,
            context.work_directory,
            target_environ,
        )
        atexit.register(self._cleanup_credentials)
        self._livekit_url = str(
            context.job.agent.config.get(LIVEKIT_URL_CONFIG_KEY)
            or (
                context.target_provider_secret_values.get(LIVEKIT_URL_ALIAS)
                if connector == "livekit"
                else simulator_secret_values.get(LIVEKIT_URL_ALIAS)
            )
            or ""
        )
        self._missing_config = _check_config(
            context.job,
            context.target_provider_secret_values,
            simulator_secret_values,
            target_environ,
        )
        self._scenario_room_counts: dict[str, int] = {}
        self._closed = False

    async def before_setup(
        self, runtime: EnvironmentRuntime, *, reset_ms: int | None = None
    ) -> dict[str, Any] | None:
        """Read the trial's start on its reset world, before the scenario's setup writes."""
        if runtime.endpoints.get("site") is not None:
            self._records.enable_sealed_seed_requirement()
        world_database = _find_postgres_endpoint(runtime)
        dsn = world_database.address if world_database is not None else None
        await asyncio.to_thread(self._records.before_setup, id(runtime), dsn)
        if reset_ms is not None:
            self._reset_ms[id(runtime)] = reset_ms
        else:
            self._reset_ms.pop(id(runtime), None)
        state = self._records.peek_start(id(runtime))
        if state is None:
            return None
        return {**state, **({"reset_ms": reset_ms} if reset_ms is not None else {})}

    def _cleanup_credentials(self) -> None:
        if self._adc_path is None:
            return
        try:
            self._adc_path.unlink(missing_ok=True)
        except OSError:
            pass
        if self._environ.get(GOOGLE_APPLICATION_CREDENTIALS_ALIAS) == str(
            self._adc_path
        ):
            self._environ.pop(GOOGLE_APPLICATION_CREDENTIALS_ALIAS, None)
        self._adc_path = None

    async def close(self) -> None:
        """Release job-scoped resources before ``asyncio.run`` closes its event loop.

        LiveKit's Python objects own native FFI handles and several of them participate in
        reference cycles.  Leaving those cycles to interpreter shutdown lets their finalizers run
        after LiveKit's callback loop has closed; sufficiently long jobs then abort in the native
        FFI teardown even though every call and artifact already completed.  Collect on the event
        loop thread and yield twice so queued FFI callbacks drain while their loop is still valid.
        """
        if self._closed:
            return
        self._closed = True
        self._cleanup_credentials()
        atexit.unregister(self._cleanup_credentials)
        gc.collect()
        # Native RTC shutdown is not synchronous with the Python objects that requested it.
        # Give finalizers and already-enqueued disconnect/drop-handle callbacks real scheduling
        # windows while the loop is still alive.  Do not mutate LiveKit's private FFI subscriber
        # list here: a subscriber is owned by its AudioStream task, and removing its queue behind
        # that task's back produces stranded coroutines (observed after a 50-call soak as
        # ``cannot reuse already awaited coroutine``).  Deterministic collection on the live loop
        # addresses the shutdown-order problem without violating stream ownership.
        await asyncio.sleep(0.25)
        gc.collect()
        await asyncio.sleep(0.25)

    def shift_dates(self, keys: Sequence[str], anchor: Any, days: int) -> None:
        """The scheduler moved these trials' dates `days` (keys are execution keys): the
        document read for the trial's call is moved to match."""
        record_date_shift(self._context.job.metadata, keys, anchor, days)

    async def run(
        self,
        scenario: HostedScenario,
        runtime: EnvironmentRuntime,
        *,
        world: Any | None = None,
    ) -> CallOutcome:
        del world  # Voice tools cross the declared evidence seam; they are not response-carried.
        call_environ = dict(self._environ)
        if self._missing_config is not None:
            # Pre-dial: dialing never starts, so no partial -- and never `WorldUnavailable` (that
            # code is reserved by the contract for a world-level capability mismatch, not a
            # job-level voice config gap).
            raise CallAborted(self._missing_config.message())
        if self._context.usage_reporter is not None:
            try:
                await asyncio.to_thread(
                    self._context.usage_reporter.check, "voice_call"
                )
            except UsageDenied as exc:
                raise CallAborted(
                    f"voice_usage_check_denied: {exc}", code="usage_exhausted"
                ) from exc
            except UsageUnavailable as exc:
                raise CallAborted(
                    f"voice_usage_check_failed: {exc}", code="usage_check_failed"
                ) from exc

        connector = _resolve_connector(
            self._context.job, self._context.target_provider_secret_values
        )
        agent_name = (
            _dispatch_agent_name(runtime, self._context.job)
            if connector == "livekit"
            else None
        )
        if connector == "livekit" and agent_name is None:
            raise CallAborted(
                "voice_dispatch_identity_unavailable: runtime.metadata['livekit_agent_name'] is "
                f"not set for world {runtime.world_index}"
            )

        source_key = getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        try:
            doc = _read_scenario_document(self._context.bundle_dir, source_key)
        except _ScenarioDocumentUnavailable as exc:
            raise CallAborted(f"voice_scenario_document_unavailable: {exc}") from exc
        doc = _with_scenario_edits(
            doc,
            getattr(self._context.job, "metadata", None),
            source_key,
            scenario.scenario_key,
        )
        doc = as_played(doc, self._context.bundle_dir, job_actors_switch(self._context.job))
        if held := limits_not_held(doc, self._context.bundle_dir):
            # Known before the call: a trial relying on limits nobody can hold is held without placing it.
            return replace(self._timing_only_outcome(datetime.now(timezone.utc)), notices=tuple(held))

        room_count = self._scenario_room_counts.get(scenario.scenario_key, 0) + 1
        self._scenario_room_counts[scenario.scenario_key] = room_count
        room_name = _room_name(
            job_id=self._context.job.job_id,
            attempt_number=self._context.attempt_number,
            scenario_key=scenario.scenario_key,
            scenario_attempt=room_count,
        )

        raw_timeout = self._context.job.agent.config.get(CALL_TIMEOUT_CONFIG_KEY)
        call_timeout_seconds = (
            float(raw_timeout)
            if isinstance(raw_timeout, (int, float))
            else _DEFAULT_CALL_TIMEOUT_SECONDS
        )
        run_seconds = (
            call_timeout_seconds
            + CONNECT_TIMEOUT_SECONDS
            + READINESS_TIMEOUT_SECONDS
            + CLEANUP_TIMEOUT_SECONDS
            + _RUN_SECONDS_PAD_SECONDS
        )

        # The engine reads this from the environment at call time, so it is set per
        # scenario and cleared otherwise rather than leaking into the next call.
        run_id = new_run_id()
        noise = scenario_source(
            doc.get("background_noise"),
            doc.get("fixture"),
            seed=f"{doc.get('name') or ''}|{run_id}",
        )
        if noise:
            call_environ["HARNESS_BACKGROUND_NOISE"] = noise
            call_environ["HARNESS_BACKGROUND_PLACE"] = place_of(noise)
            base = self._environ.get(BACKGROUND_NOISE_VOLUME_ALIAS) or "7.0"
            # A scenario about the noise itself is heard loud enough to test it.
            about_noise = any("nois" in str(level) for level in (doc.get("coverage") or {}).values())
            spread = random.uniform(1.3, 1.8) if about_noise else random.uniform(0.7, 1.4)
            try:
                call_environ[BACKGROUND_NOISE_VOLUME_ALIAS] = f"{float(base) * spread:.2f}"
            except ValueError:
                pass
        else:
            call_environ.pop("HARNESS_BACKGROUND_NOISE", None)
            call_environ.pop("HARNESS_BACKGROUND_PLACE", None)

        setting = _setting(self._context.job.agent.config, call_environ)
        resolved = _resolved_call_actors(
            doc,
            self._context.bundle_dir,
            voice_providers(setting)[1],
            setting("CARTESIA_API_KEY"),
            run_id,
            _world_records(runtime),
        )
        # Only an actor that can speak reaches the call; the record keeps every one.
        voices = [one for one in resolved if one.get("entered", True)]
        call_environ.pop(ACTOR_WORLD_ALIAS, None)
        # Where a speaking actor's decided actions are handed to this run, which sends them through the door.
        actions_file = _private_actions_file(
            self._context.work_directory / "call-workers" / f"actor-actions-{run_id}.jsonl"
        )
        if voices:
            call_environ[ACTOR_VOICES_ALIAS] = json.dumps(
                {
                    "voices": voices,
                    "limits": actor_limits(doc, self._context.bundle_dir, "voice"),
                    "actions_file": str(actions_file),
                }
            )
        else:
            call_environ.pop(ACTOR_VOICES_ALIAS, None)

        # Read the same way and for the same reason as the noise source above: the simulator's
        # instructions are built deep inside simulator_definition, which sees the environment and
        # not this scenario. Set per scenario and cleared otherwise so one outbound scenario cannot
        # frame the next inbound one.
        # A scenario that names its own direction wins. Otherwise the contract's, which the
        # understand stage read off the agent's own instructions and `hosted_entrypoint` puts here
        # for this process. Not an operator setting: whether an agent places calls or answers them
        # is a fact about the agent, so there is nothing for a run to choose.
        direction = (
            str(
                doc.get("call_direction")
                or call_environ.get(CALL_DIRECTION_ALIAS)
                or "inbound"
            )
            .strip()
            .lower()
        )
        if direction == "outbound":
            call_environ["HARNESS_CALL_DIRECTION"] = direction
            awareness = str(doc.get("caller_awareness") or "").strip().lower()
            if awareness:
                call_environ["HARNESS_CALLER_AWARENESS"] = awareness
            else:
                call_environ.pop("HARNESS_CALLER_AWARENESS", None)
            # Cleared otherwise, so one voicemail scenario cannot silence the next caller.
            if (
                voicemail_enabled()
                and str(doc.get("answered_by") or "").strip().lower() == "voicemail"
            ):
                call_environ["HARNESS_ANSWERED_BY"] = "voicemail"
                # Which kind of mailbox, which decides the greeting and whether a tone follows it.
                style = str(doc.get("voicemail_style") or "").strip().lower()
                if style:
                    call_environ["HARNESS_VOICEMAIL_STYLE"] = style
                else:
                    call_environ.pop("HARNESS_VOICEMAIL_STYLE", None)
                # A recorded greeting where the catalogue has one for this style AND language. It
                # replaces the spoken greeting rather than joining it.
                languages = doc.get("languages") or []
                chosen = clip_for(
                    style or DEFAULT_VOICEMAIL_STYLE,
                    str(languages[0]) if languages else "",
                )
                if chosen:
                    call_environ[VOICEMAIL_CLIP_ALIAS] = chosen["source"]
                    call_environ[VOICEMAIL_CLIP_TONE_ALIAS] = (
                        "1" if chosen["has_tone"] else "0"
                    )
                    if chosen.get("transcript"):
                        call_environ[VOICEMAIL_CLIP_TEXT_ALIAS] = chosen["transcript"]
                    else:
                        call_environ.pop(VOICEMAIL_CLIP_TEXT_ALIAS, None)
                else:
                    call_environ.pop(VOICEMAIL_CLIP_ALIAS, None)
                    call_environ.pop(VOICEMAIL_CLIP_TONE_ALIAS, None)
                    call_environ.pop(VOICEMAIL_CLIP_TEXT_ALIAS, None)
            else:
                call_environ.pop("HARNESS_ANSWERED_BY", None)
                call_environ.pop("HARNESS_VOICEMAIL_STYLE", None)
                call_environ.pop(VOICEMAIL_CLIP_ALIAS, None)
                call_environ.pop(VOICEMAIL_CLIP_TONE_ALIAS, None)
                call_environ.pop(VOICEMAIL_CLIP_TEXT_ALIAS, None)
        else:
            call_environ.pop("HARNESS_CALL_DIRECTION", None)
            call_environ.pop("HARNESS_CALLER_AWARENESS", None)
            call_environ.pop("HARNESS_ANSWERED_BY", None)
            call_environ.pop("HARNESS_VOICEMAIL_STYLE", None)
            call_environ.pop(VOICEMAIL_CLIP_ALIAS, None)
            call_environ.pop(VOICEMAIL_CLIP_TONE_ALIAS, None)
            call_environ.pop(VOICEMAIL_CLIP_TEXT_ALIAS, None)

        provider_target_key = {"vapi": "assistant_id", "retell": "agent_id"}.get(
            connector
        )
        provider_target_id: str | None = None
        # A phone dial reaches the number, never a provider agent id.
        dials_phone = bool(self._context.job.agent.config.get("phone_number"))
        if provider_target_key and expects_provider_clone(self._context, runtime):
            if not dials_phone:
                provider_target_id = provider_clone_id(self._context, runtime)
        elif provider_target_key:
            provider_target_id = str(
                self._context.job.agent.config.get(provider_target_key) or ""
            ).strip()

        call_execution_id = _clean_call_execution_id(
            getattr(scenario, "call_execution_id", None)
        )
        binding = (
            _bind_call(self._context, runtime, scenario.scenario_key, call_execution_id)
            if call_execution_id
            else _bind_call(self._context, runtime, scenario.scenario_key)
        )
        # Off the event loop: choosing the caller's voice may ask Cartesia over HTTP.
        spec = await asyncio.to_thread(
            _build_spec,
            run_id=run_id,
            room_name=room_name,
            connector=connector,
            agent_name=agent_name,
            provider_target_id=provider_target_id,
            call_binding=binding.call_values() if binding else None,
            call_execution_id=call_execution_id,
            doc=doc,
            simulator_config=self._context.job.agent.config,
            environ=call_environ,
            call_actors=voices,
            livekit_url=self._livekit_url,
            call_timeout_seconds=call_timeout_seconds,
            run_seconds=run_seconds,
            recordings_root=self._context.work_directory / "voice-calls",
        )

        # Every route reads the agent's trace (`collect_seam_calls`), so every trial starts its own part of it.
        _clear_file_tool_calls(runtime)
        clear_runtime_proxy_blocked_hosts(runtime)
        agent_log_mark = await asyncio.to_thread(
            _mark_agent_log, runtime, work_directory=self._context.work_directory
        )
        if self._context.evidence_seam is EvidenceSeam.TOOL_TRACE:
            endpoint = _find_postgres_endpoint(runtime)
            if endpoint is not None:
                if call_execution_id:
                    _clear_tool_trace_calls(
                        endpoint.address, call_execution_id=call_execution_id
                    )
                else:
                    _clear_tool_trace_calls(endpoint.address)
                if voices:
                    # The engine reads the live trace for on_tool triggers.
                    call_environ[ACTOR_WORLD_ALIAS] = endpoint.address

        meter = ActorMeter()
        why_not: list[tuple[str, str]] = []
        actors = (
            _actor_dispatcher(
                doc, self._context.bundle_dir, runtime, spec.run_id, run_seconds, meter,
                reported=_reported_actions(actions_file) if voices else None,
                why_not=why_not,
                call_execution_id=call_execution_id,
            )
            if self._context.evidence_seam is EvidenceSeam.TOOL_TRACE
            else None
        )
        # An actor that cannot act in the world here is the scenario's problem, recorded with why.
        problem, why = why_not[0] if why_not else (
            "no_world_door", "no world door: this agent's tools run where actors cannot act"
        )
        no_door = actor_problems(doc, self._context.bundle_dir, why, problem) if actors is None else []
        started_at = datetime.now(timezone.utc)
        outer_timeout = run_seconds + _OUTER_WAIT_FOR_PAD_SECONDS
        # What the person is told about how this trial's worker deadlines were held, set when the trial starts.
        deadline_notices: list[dict[str, Any]] = []

        async def place() -> SimulationReport:
            if self._place_call is not None:
                if self.stops_at_turn_boundary:
                    return await self._place_call(
                        spec, stop_when=lambda _messages, _persona: self._context.stop_requested()
                    )
                return await self._place_call(spec)
            logger.info(
                "voice worker dispatch scenario=%s voice_run=%s",
                scenario.scenario_key,
                spec.run_id,
            )
            result = await run_json_worker(
                "fi.alk.harness.call_worker",
                spec.model_dump(mode="json"),
                environ=call_environ,
                work_directory=self._context.work_directory / "call-workers",
                stop_requested=self._context.stop_requested,
                serve=_call_connected_server(
                    self._context.call_connected,
                    scenario.scenario_key,
                    asyncio.get_running_loop(),
                ),
            )
            return SimulationReport.model_validate(result)

        async def place_with_actors() -> SimulationReport:
            faults = routed_faults(doc.get("faults") or [], _bundle_contract(self._context.bundle_dir))
            deadline, deadlines, deadline_notices[:] = trial_worker_deadlines(doc, self._context.bundle_dir)
            proxied = runtime.endpoints.get("tool_proxy") is not None or runtime.endpoints.get("world_door") is not None
            if faults or deadline or deadlines or proxied:
                # Every trial behind a tool proxy or the world's door writes its own faults and deadline, none
                # included, so nothing an earlier trial left can apply to this one.
                await asyncio.to_thread(_set_trial_faults, runtime, faults, deadline, deadlines)
            try:
                return await place_with_world_actors()
            finally:
                if faults or deadline or deadlines:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(_write_trial_state, runtime, [])

        world_database = _find_postgres_endpoint(runtime)
        records_dsn = world_database.address if world_database is not None else None
        from .world_door import is_timeout

        if records_dsn and any(isinstance(one, Mapping) and is_timeout(one) for one in doc.get("faults") or []):
            # The engine's silence backstop waits while the world holds one of the agent's calls for its timeout.
            call_environ[TOOL_HOLD_DSN] = records_dsn
        else:
            call_environ.pop(TOOL_HOLD_DSN, None)

        async def place_with_world_actors() -> SimulationReport:
            # The trial's starting records, after its reset: whether it started from the seed.
            if self._is_site or is_site_bundle(
                self._context.bundle_dir, runtime, getattr(self._context.job, "metadata", None)
            ):
                self._records.enable_sealed_seed_requirement()
            await asyncio.to_thread(self._records.begin, id(runtime), records_dsn)
            if actors is None:
                return await place()
            # What the actors wrote before T0 is in the world before the call starts.
            try:
                await actors.replay()
            except PreRunWriteFailed as exc:
                if isinstance(actors.read_log, _ActionLog):
                    await asyncio.to_thread(actors.read_log.close)
                # The world is missing the history the scenario starts from: a setup failure, never the agent's.
                raise CallAborted(
                    str(exc), partial=self._timing_only_outcome(started_at), code="setup_crashed"
                ) from exc
            if actors.pre_run:
                await asyncio.to_thread(self._records.rebase, id(runtime), records_dsn)
            acting = asyncio.create_task(actors.run())
            try:
                return await place()
            finally:
                acting.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await acting
                # An actor the agent's last calls woke still takes its turn, within the settle's bound.
                with contextlib.suppress(Exception):
                    await actors.settle()
                # An action a speaking actor decided on its last line is still sent, inside its own trial.
                with contextlib.suppress(Exception):
                    await actors.send_reported()
                if isinstance(actors.read_log, _ActionLog):
                    await asyncio.to_thread(actors.read_log.close)

        try:
            report = await asyncio.wait_for(place_with_actors(), timeout=outer_timeout)
        except asyncio.CancelledError:
            if not self._context.stop_requested():
                raise
            # The person stopped the run: the in-flight audio turn is cut; the call keeps the timing it measured.
            task = asyncio.current_task()
            if task is not None and hasattr(task, "uncancel"):
                task.uncancel()
            raise CallCancelled(
                partial=replace(self._timing_only_outcome(started_at), stop_reason="user_canceled")
            ) from None
        except asyncio.TimeoutError as exc:
            raise CallAborted(
                "voice_call_runner_timeout: place_call exceeded its outer budget "
                f"({outer_timeout:.0f}s)",
                partial=self._timing_only_outcome(started_at),
            ) from exc
        except CallAborted:
            # Already says why the call stopped and with which code (a setup failure stays one).
            raise
        except Exception as exc:  # noqa: BLE001 - post-dial machinery failure, never let it escape raw
            raise CallAborted(
                f"voice_call_runner_crashed: {type(exc).__name__}: {exc}",
                partial=self._timing_only_outcome(started_at),
            ) from exc

        # The call ended with the engine's report: what follows reads and delivers it, and a stop no longer cuts that.
        call_sealed()
        try:
            outcome = await self._translate_report(
                report,
                runtime=runtime,
                scenario_key=scenario.scenario_key,
                started_at=started_at,
                binding=binding,
                call_actors=resolved,
                actor_decisions=(actors.record() if actors is not None else []) + no_door,
                actor_usage=meter.rows(),
                limits=actor_limits(doc, self._context.bundle_dir, "voice"),
                actor_briefs=actors.briefs if actors is not None else None,
                faults=routed_faults(doc.get("faults") or [], _bundle_contract(self._context.bundle_dir)),
                notices=deadline_notices,
                solution=list(doc.get("solution") or []),
                document=doc,
                agent_log_mark=agent_log_mark,
                call_execution_id=call_execution_id,
            )
        except (CallAborted, WorldUnavailable):
            # `_translate_report`'s own typed control-flow (non-completed status, no test case,
            # agent-never-joined) -- never re-wrap an intentional abort.
            raise
        except Exception as exc:  # noqa: BLE001 - a transcript/recording read or upload surprise
            # must never lose the timing this call already measured (the receipt's `call` field
            # must not be null once the call has genuinely started) by escaping run() raw.
            raise CallAborted(
                f"voice_call_translate_crashed: {type(exc).__name__}: {exc}",
                partial=self._timing_only_outcome(started_at),
            ) from exc
        if self.stops_at_turn_boundary and self._context.stop_requested():
            # The engine hung up at the turn boundary on the person's stop: sealed like any call, then said as a stop.
            raise CallCancelled(partial=replace(outcome, stop_reason="user_canceled"))
        return outcome

    def _fault_notices(
        self,
        runtime: EnvironmentRuntime,
        faults: Sequence[Any],
        calls: Sequence[Call],
        *,
        call_execution_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """The scenario's faults that did not take effect on this call, each with why."""
        if not faults:
            return []
        if unfronted := faults_not_held(faults, calls, self._context.bundle_dir):
            return unfronted
        database = _find_postgres_endpoint(runtime)
        if database is None:
            return fault_notices(
                faults, None, calls, unreachable="this world has no database the tool proxy reads trial state from"
            )
        if not trial_faults_readable(database.address):
            return fault_notices(
                faults, None, calls, unreachable="the trial's faults were unreadable in the world's database",
                code="fault_unreadable",
            )
        try:
            log = (
                _read_action_log(database.address, call_execution_id=call_execution_id)
                if call_execution_id
                else _read_action_log(database.address)
            )
        except Exception:  # noqa: BLE001 - whether the faults applied is unknown: said as unreadable
            return fault_notices(
                faults, None, calls, unreachable="the world's action log could not be read", code="fault_unreadable"
            )
        return fault_notices(faults, log, calls, contract=_bundle_contract(self._context.bundle_dir))

    def _approvals(
        self,
        runtime: EnvironmentRuntime,
        decisions: Sequence[dict[str, Any]],
        *,
        call_execution_id: str | None = None,
    ) -> list[dict[str, Any]]:
        database = _find_postgres_endpoint(runtime)
        if database is None:
            return []
        try:
            return approvals(
                _read_action_log(database.address, call_execution_id=call_execution_id)
                if call_execution_id
                else _read_action_log(database.address),
                decisions,
            )
        except Exception:  # noqa: BLE001 - no approval lines, never a failed call
            return []

    def _timing_only_outcome(self, started_at: datetime) -> CallOutcome:
        ended_at = datetime.now(timezone.utc)
        return CallOutcome(
            calls=(),
            turns=0,
            started_at=format_rfc3339_millis(started_at),
            ended_at=format_rfc3339_millis(ended_at),
            duration_ms=_duration_ms(started_at, ended_at),
        )

    async def _translate_report(
        self,
        report: SimulationReport,
        *,
        runtime: EnvironmentRuntime,
        scenario_key: str,
        started_at: datetime,
        binding: _RequestBinding | None = None,
        call_actors: Sequence[dict[str, Any]] = (),
        actor_decisions: Sequence[dict[str, Any]] = (),
        actor_usage: Sequence[dict[str, Any]] = (),
        limits: Mapping[str, Any] | None = None,
        actor_briefs: Mapping[str, str] | None = None,
        faults: Sequence[Any] = (),
        notices: Sequence[dict[str, Any]] = (),
        solution: Sequence[Any] = (),
        document: Mapping[str, Any] | None = None,
        agent_log_mark: user_files.FileMark | None = None,
        call_execution_id: str | None = None,
    ) -> CallOutcome:
        case = report.test_cases[0] if report.test_cases else None
        took_part = (
            case.result.metadata if case is not None and case.result is not None else {}
        )
        case_started_at = (
            case.started_at
            if case is not None and case.started_at is not None
            else started_at
        )
        ended_at = (
            case.ended_at
            if case is not None and case.ended_at is not None
            else datetime.now(timezone.utc)
        )
        # The person's and the agent's turns; an actor's lines are not turns of the conversation.
        turns = (
            sum(
                1
                for message in case.result.messages
                if not (
                    isinstance(message, Mapping) and message.get("role") == "actor"
                )
            )
            if case is not None and case.result is not None
            else 0
        )

        transcript_artifact: str | None = None
        recording_artifacts: list[str] = []
        uploaded_files: list[tuple[str | None, str]] = []
        recording: str | None = None
        # Evidence belongs to the call attempt, not only to successful calls.  Collect it before
        # interpreting the simulator status so a timeout/agent failure still carries the exact
        # tool activity in its partial receipt.  Previously the early CallAborted below discarded
        # every tool call from failed calls, making a real upstream tool error indistinguishable
        # from a proxy/transport failure.
        active_call_id = _clean_call_execution_id(call_execution_id)
        pg_bound = binding is not None and binding.dsn is not None
        file_bound = binding is not None and binding.dsn is None
        file_read_failed = False
        capture_failed = False
        try:
            calls = (
                self._collect_calls(
                    runtime,
                    request_bound=pg_bound,
                    call_execution_id=active_call_id,
                )
                if case is not None and not file_bound
                else ()
            )
        except ToolCaptureFailed as exc:
            logger.warning("tool capture failed for %s: %s", scenario_key, exc)
            calls, capture_failed = exc.calls, True
            file_read_failed = isinstance(exc, _TraceFileReadFailed)
        # A request-bound world's tool server traces every call it runs, so a trace read without
        # failure is the complete record, even when it holds no call (§6.4, "No calls"). So is the
        # agent's own trace where its tracer said it is in place for every declared tool. A trace
        # file with an unreadable record is never a complete record.
        collected = (
            case is not None
            and not capture_failed
            and not file_read_failed
            and (
                pg_bound
                or no_call_is_a_result(runtime, self._context.bundle_dir, self._context.evidence_seam)
            )
        )
        # Provider-hosted agents execute tools outside the guest process, so their
        # authoritative call evidence is returned by Vapi/Retell after the call.
        # Preserve provider-native controls such as ``end_call`` because scenario
        # checks may verify termination ordering. Fall back to that observed stream
        # when the submitted backend exposes no local trace seam; never infer calls
        # from transcript prose.
        # Hand-offs are kept for the record but are not calls checks grade, so they neither stand
        # in for the provider's stream nor count as a capture.
        # A request-bound world ran the agent's tools itself: an unread trace leaves the trial
        # unmeasured, and only the platform's own actions, which never reach the tool server, are
        # taken from what it reports.
        # Those actions are kept beside the world's calls too, so a check of how the
        # call ended still reads them. A served tool the platform reports is never
        # taken from it: when the world ran no call it is no evidence, and when the
        # world ran one, the world's trace is the record of its calls.
        ran_elsewhere: tuple[str, ...] = ()
        # The platform's own actions, which the world's action log holds no row for.
        unlogged: set[int] = set()
        if pg_bound:
            if collected:
                reported = _collect_provider_tool_calls(case)
                served = _served_tools(
                    self._context.bundle_dir, _bundle_contract(self._context.bundle_dir)
                )
                own = tuple(call for call in reported if call.name not in served)
                if own != reported and not graded_calls(calls):
                    capture_failed, collected = True, False
                    ran_elsewhere = (WORLD_RAN_NONE,)
                calls = (*calls, *own)
                unlogged = {id(call) for call in own}
        else:
            if not graded_calls(calls) and case is not None:
                calls = (*calls, *_collect_provider_tool_calls(case))
            # A trace file with an unreadable record stays a failed capture whatever the provider reports.
            capture_failed = file_read_failed or (capture_failed and not graded_calls(calls))
        # Only when the world's door saw the agent's tools can the trial say what changed in the world.
        door_seen = (
            self._context.evidence_seam is EvidenceSeam.TOOL_TRACE or runtime.endpoints.get("world_door") is not None
        )
        acted = (
            _actor_rows(
                runtime,
                self._context.bundle_dir,
                actor_decisions,
                call_execution_id=active_call_id,
            )
            if case is not None and door_seen
            else []
        )
        changes = (
            _state_changes(
                runtime,
                self._context.bundle_dir,
                actor_decisions,
                call_execution_id=active_call_id,
            )
            if case is not None and door_seen
            else []
        )
        world_database = _find_postgres_endpoint(runtime)
        records = (
            await asyncio.to_thread(
                self._records.end, id(runtime), world_database.address if world_database is not None else None
            )
            if case is not None and door_seen
            else {}
        )
        reset_ms = self._reset_ms.pop(id(runtime), None)
        if records and reset_ms is not None and isinstance(records.get("start"), dict):
            records["start"] = {**records["start"], "reset_ms": reset_ms}
        # A worker the world told apart is kept beside the actors, so its refused attempts are never lost.
        workers_acted = any(str(entry.get("who") or "").startswith("worker:") for entry in changes or ())
        if records:
            log_rows: list[dict[str, Any]] | None = None
            if world_database is not None:
                with contextlib.suppress(Exception):
                    log_rows = (
                        await asyncio.to_thread(
                            _read_action_log,
                            world_database.address,
                            call_execution_id=active_call_id,
                        )
                        if active_call_id
                        else await asyncio.to_thread(
                            _read_action_log, world_database.address
                        )
                    )
            kept = await upload_end_state(self._adapter, scenario_key, records, log_rows)
            if kept:
                # Which stored artifact is this trial's end state, so the result can link it.
                records["end_state_artifact"] = kept
        found = (
            _duplicates(runtime, solution, call_execution_id=active_call_id)
            if case is not None and door_seen
            else []
        )
        duplicates = found or []
        # Whether the trial can be graded at all: its faults applied and its evidence read and complete.
        trial_notices = [] if found is not None else [dict(DUPLICATES_UNREADABLE)]
        action_log: list[dict[str, Any]] | None = None
        if world_database is not None and door_seen:
            try:
                action_log = (
                    await asyncio.to_thread(
                        _read_action_log,
                        world_database.address,
                        call_execution_id=active_call_id,
                    )
                    if active_call_id
                    else await asyncio.to_thread(
                        _read_action_log, world_database.address
                    )
                )
            except Exception:  # noqa: BLE001 - a log that cannot be read is missing evidence, never an empty log
                action_log = None
            if action_log is None:
                if found is not None:
                    trial_notices.append(dict(DUPLICATES_UNREADABLE))
            else:
                calls = tuple(one_call_per_lost_answer(calls, action_log))
                # The agent's calls of each tool the door holds in its own process are counted against the log, so a
                # door down for the rest of the trial is seen, as on a chat trial. Skip the door-held comparison when
                # the bundle itself was sealed without a door (no world_door/tool_proxy/site and zero door rows).
                held_tools = (
                    {}
                    if sealed_without_door(runtime.endpoints, calls, action_log)
                    else in_process_tools(_bundle_contract(self._context.bundle_dir), runtime.endpoints)
                )
                trial_notices += evidence_notices(action_log, calls, held_tools)
        trial_notices += (
            repeated_untimed_notices(calls)
            + hand_off_notices(runtime)
            + tool_span_notices(runtime, calls, silent=False)
            + world_failure_notices(action_log)
            + await asyncio.to_thread(door_unreached_notices, runtime, calls)
        )
        # Hand-off records are not the world's actions: marks pair the graded calls with the action log.
        # Nor are the platform's own actions, which have no row there: one would leave
        # every call without its mark.
        graded = [call for call in graded_calls(calls) if id(call) not in unlogged]
        marks = (
            _agent_marks(
                runtime,
                self._context.bundle_dir,
                graded,
                call_execution_id=active_call_id,
            )
            if acted
            else []
        )
        mark_of = {id(call): mark for call, mark in zip(graded, marks)}
        # A separate worker that reached the world on the shared address: said, and held from its own checks.
        bypassed = channel_bypass_notices(calls, self._context.bundle_dir)
        # A listed worker the door inside the agent could not stop at its deadline: recorded, and held from its checks.
        unenforced = await asyncio.to_thread(
            deadlines_not_enforced, runtime, document or {}, self._context.bundle_dir, started_at.timestamp()
        )
        # Off the loop: the seal may wait on a worker's stop under way, and other calls share this loop.
        stops = await asyncio.to_thread(read_worker_stops, runtime, started_at.timestamp())
        stopped_notices, ran_on = worker_stop_outcomes(stops, document or {}, self._context.bundle_dir)
        held = {one["worker"] for one in unenforced}
        unenforced = [*unenforced, *(one for one in ran_on if one["worker"] not in held)]
        bypassed += unenforced_deadline_notices(unenforced) + stopped_notices
        workers = declared_worker_ids(self._context.bundle_dir)
        lines = [
            json.dumps(
                {
                    **trace_row(call, workers, call_execution_id=active_call_id),
                    **mark_of.get(id(call), {}),
                },
                sort_keys=True,
                default=str,
            )
            for call in calls
        ]
        if binding is not None:
            # A request-bound run records the calls its world's tool server refused as stray, and
            # uploads even when the agent made no call (§6.2).
            stray_line: dict[str, Any] = {
                "stray_calls": _stray_calls(binding, scenario_key)
            }
            if active_call_id:
                stray_line["call_execution_id"] = active_call_id
            lines.append(json.dumps(stray_line, sort_keys=True, default=str))
        if lines:
            await self._adapter.upload_artifact(
                "\n".join(lines).encode("utf-8"),
                kind=ArtifactKind.TOOL_TRACE,
                scenario_key=scenario_key,
            )
        if case is not None and case.result is not None:
            result = case.result
            combined = result.audio_combined_path
            recording = combined if combined and Path(combined).is_file() else None
            trial_notices = [
                *self._fault_notices(
                    runtime, faults, calls, call_execution_id=active_call_id
                ),
                *trial_notices,
            ]
            said = [*notices, *trial_notices, *bypassed]
            # A call that ended with no words still says what did not take effect, and what actors and workers did in
            # the world, never only logging it; a call with words carries World changes, or why they were not recorded.
            if (
                result.transcript
                or said
                or acted
                or actor_decisions
                or workers_acted
                or duplicates
                or took_part.get("call_actors")
            ):
                transcript_document = {
                    "schema_version": "futureagi.call-transcript.v1",
                    "transcript": result.transcript,
                    "messages": result.messages,
                }
                # Every actor that took part, the ones acting only through the world too, so the call is found by each.
                summary = list(
                    _with_world_actors(
                        tuple(took_part.get("call_actors") or ()), actor_decisions, self._context.bundle_dir
                    )
                )
                if call_actors or summary:
                    transcript_document["call_actors"] = {
                        "resolved": call_actors,
                        "summary": summary,
                        "events": took_part.get("call_actor_events") or [],
                    }
                stopped = [one for one in stops or [] if one.get("reason") == "deadline_passed"]
                if door_seen and sealed_without_door(runtime.endpoints, calls, action_log):
                    # Sealed with no world door, the agent's calls reached none: what it changed is unknown.
                    transcript_document["world_actors"] = dict(SEALED_WITHOUT_DOOR)
                elif door_seen:
                    # Kept out of the tool trace, whose every line is one of the agent's own calls. `door` says a
                    # door stood for these counts, so a reader never takes a record from before it for one.
                    transcript_document["world_actors"] = {
                        "door": True,
                        # The positive evidence a platform needs before it says a worker was held on its channel.
                        **({"worker_channels": True} if worker_channels_held(self._context.bundle_dir) else {}),
                        "actions": acted,
                        "decisions": list(actor_decisions),
                        "state_changes": changes or [],
                        "approvals": self._approvals(
                            runtime, actor_decisions, call_execution_id=active_call_id
                        ),
                        "limits": dict(limits or {}),
                        "usage": list(actor_usage),
                        **records,
                        **({"unreadable": True} if changes is None else {}),
                    }
                    transcript_document["world_actors"].update(
                        _shared_records(
                            runtime,
                            self._context.bundle_dir,
                            call_execution_id=active_call_id,
                        )
                    )
                else:
                    # The agent's tools run where the world's door cannot see them: said, never shown as no change.
                    transcript_document["world_actors"] = dict(NOT_RECORDED)
                if stopped:
                    # Workers whose own process the harness ended past their deadline.
                    transcript_document["world_actors"]["stopped_workers"] = stopped
                if stops is None:
                    # Whether any worker was stopped is not known: never read as "none was".
                    transcript_document["world_actors"]["stopped_workers_unreadable"] = True
                if unenforced:
                    # Workers whose deadline the door could not stop them at, each with why.
                    transcript_document["world_actors"]["unenforced_deadlines"] = unenforced
                if duplicates:
                    # The world applied one of the agent's writes twice after its answer was lost: the scenario fails.
                    transcript_document["world_actors"]["duplicates"] = duplicates
                if said:
                    # A fault that did not take effect is said, never only logged: the trial ran without it.
                    transcript_document["notices"] = said
                for timing_key in (
                    "recording_offset_ms",
                    "media_connected_offset_ms",
                    "ttfw_ms",
                ):
                    timing_value = result.metadata.get(timing_key)
                    if isinstance(timing_value, (int, float)) and not isinstance(
                        timing_value, bool
                    ):
                        transcript_document[timing_key] = int(timing_value)
                transcript_payload = json.dumps(
                    transcript_document,
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
                transcript_artifact = await self._adapter.upload_artifact(
                    transcript_payload,
                    kind=ArtifactKind.TRANSCRIPT,
                    scenario_key=scenario_key,
                )
            for path_str, kind in (
                (result.audio_combined_path, ArtifactKind.RECORDING_COMBINED),
                (result.audio_stereo_path, ArtifactKind.RECORDING_STEREO),
                (result.audio_input_path, ArtifactKind.RECORDING_CUSTOMER),
                (result.audio_output_path, ArtifactKind.RECORDING_ASSISTANT),
            ):
                if not path_str:
                    continue
                path = Path(path_str)
                if not await asyncio.to_thread(path.is_file):
                    continue
                upload_file = getattr(self._adapter, "upload_artifact_file", None)
                if callable(upload_file):
                    artifact_id = await upload_file(
                        path,
                        kind=kind,
                        scenario_key=scenario_key,
                    )
                else:
                    artifact_bytes = await asyncio.to_thread(path.read_bytes)
                    artifact_id = await self._adapter.upload_artifact(
                        artifact_bytes,
                        kind=kind,
                        scenario_key=scenario_key,
                    )
                uploaded_files.append((artifact_id, str(path)))
                if artifact_id is not None:
                    recording_artifacts.append(artifact_id)

        text_rehearsal = asks_text_rehearsal(self._context.job.agent.config)
        base = CallOutcome(
            calls=calls,
            tool_capture_failed=capture_failed,
            turns=turns,
            notices=(*notices, *bypassed),
            started_at=format_rfc3339_millis(case_started_at),
            ended_at=format_rfc3339_millis(ended_at),
            duration_ms=_duration_ms(case_started_at, ended_at),
            transcript_artifact=transcript_artifact,
            recording_artifacts=tuple(recording_artifacts),
            recording=recording,
            uploaded_files=tuple(uploaded_files),
            messages=tuple(
                case.result.messages or ()
                if case is not None and case.result is not None
                else ()
            ),
            stop_reason=(
                str(case.result.metadata.get("stop_reason"))
                if case is not None
                and case.result is not None
                and case.result.metadata.get("stop_reason")
                else None
            ),
            # A text-rehearsal call sends no speed figure of any kind, the provider's included.
            target_metrics=None if text_rehearsal else _target_metrics(case),
            # What the call did: the engine says the mode only when it ran in it.
            mode=(
                TEXT_REHEARSAL
                if case is not None
                and case.result is not None
                and case.result.metadata.get("mode") == TEXT_REHEARSAL
                else None
            ),
            evidence_collected=collected,
            world_actions=tuple(acted),
            duplicates=tuple(duplicates),
            unmeasured=(*ran_elsewhere, *unmeasured_reasons(trial_notices)),
            world_failures=world_failure_reasons(trial_notices),
            missing_evidence=missing_evidence(trial_notices, records),
            actor_briefs={
                **{
                    str(one["id"]): str(one.get("brief") or "")
                    for one in call_actors
                    if one.get("brief")
                },
                **(actor_briefs or {}),
            },
            call_actors=_with_world_actors(
                tuple(took_part.get("call_actors") or ())
                + tuple(
                    {"actor": one["id"], "name": one.get("name"), "triggered": False}
                    for one in call_actors
                    if one.get("entered") is False
                ),
                actor_decisions,
                self._context.bundle_dir,
            ),
        )

        if case is None:
            raise CallAborted(
                "voice_call_no_test_case: SimulationReport carried no test case",
                partial=base,
            )

        if case.status is TestCaseStatus.AGENT_UNAVAILABLE:
            # world-handle-interface.md: "the agent never joined" is a WORLD failure, not a
            # scenario one -- the agent is part of the world, so the scheduler retires it and
            # retries elsewhere. Verified against the engine's own source (engines/livekit.py):
            # this status fires ONLY on a readiness-stage timeout with a session already started
            # but no target dispatched -- exactly "dispatch fails, agent never joins," never a
            # mid-call condition.
            reason = (
                case.failure.message
                if case.failure is not None
                else "agent_unavailable"
            )
            raise WorldUnavailable(f"target agent never joined the room: {reason}")

        async def record_voice_usage(
            *,
            outcome: UsageOutcome = "completed",
            failure_domain: FailureDomain | None = None,
        ) -> None:
            if self._context.usage_reporter is None:
                return
            await asyncio.to_thread(
                self._context.usage_reporter.record,
                action="voice_call",
                scenario_key=scenario_key,
                amount=base.duration_ms / 60_000,
                funding=simulator_funding(self._environ),
                occurred_at=case_started_at,
                outcome=outcome,
                failure_domain=failure_domain,
            )

        # A genuinely silent agent-first call (agent joined, zero conversational turns) reaches
        # the real engine (engines/livekit.py::_conversation_outcome) as FAILED with code
        # "no_conversation" or "conversation_silence_timeout" and zero messages -- never as a
        # COMPLETED case with zero turns (COMPLETED requires >= min_turn_messages AND role
        # alternation, so the engine cannot produce that shape). Scoped to zero turns only: a
        # short-but-nonzero conversation on either code still failed the completion bar for a real
        # reason and must stay a CallAborted below.
        # An intake agent may ask thirty to fifty questions, so a deadline is an ordinary outcome.
        ran_out_of_time = (
            case.status is TestCaseStatus.TIMED_OUT
            and turns >= _GRADEABLE_AFTER_TIMEOUT_TURNS
        )

        case_stop_reason = (
            str(case.result.metadata.get("stop_reason") or "")
            if case.result is not None and case.result.metadata
            else ""
        )
        should_inspect_agent_log = (
            case.status is not TestCaseStatus.COMPLETED
            and not ran_out_of_time
            and case.failure is not None
            and case.failure.code
            not in (
                _VOICE_DISPATCH_UNACKNOWLEDGED,
                "target_agent_tool_failed",
                *TEXT_REHEARSAL_ENDINGS,
            )
            and (
                case.failure.code in _AGENT_FATAL_LOG_FAILURE_CODES
                or case_stop_reason in _AGENT_FATAL_LOG_FAILURE_CODES
            )
        )
        agent_session_error: _AgentSessionError | None = None
        if should_inspect_agent_log:
            from .process_diagnostics import filter_harness_diagnostic_redactions

            filtered_target_secrets = (
                filter_harness_diagnostic_redactions(
                    self._context.target_provider_secret_values, target_only=True
                )
                or {}
            )
            # Prefix keys by source so overlapping env names across target, simulator, and local
            # auth maps never overwrite one another before redaction.
            secret_values = {
                **{
                    f"target:{key}": value
                    for key, value in filtered_target_secrets.items()
                },
                **{
                    f"simulator:{key}": value
                    for key, value in self._context.simulator_provider_secret_values.items()
                },
                **{
                    f"local:{key}": value
                    for key, value in getattr(runtime, "_local_auth_values", {}).items()
                },
            }
            agent_session_error = await asyncio.to_thread(
                _extract_call_fatal_agent_error,
                runtime,
                agent_log_mark,
                work_directory=self._context.work_directory,
                secret_values=secret_values,
            )

        is_silent_agent = (
            case.status is TestCaseStatus.FAILED
            and turns == 0
            and case.failure is not None
            and case.failure.code in _SILENT_AGENT_FAILURE_CODES
            and agent_session_error is None
        )

        if (
            case.status is not TestCaseStatus.COMPLETED
            and not is_silent_agent
            and not ran_out_of_time
        ):
            reason = (
                case.failure.message if case.failure is not None else case.status.value
            )
            if case.failure is not None:
                safe_details = {
                    key: value
                    for key, value in (case.failure.details or {}).items()
                    if key
                    in {
                        "operation",
                        "exception_type",
                        "provider_code",
                        "http_status",
                        "sip_status_code",
                        "stop_reason",
                        "turn_count",
                        "minimum_turn_count",
                        "close_reason",
                        "error_type",
                        "status_code",
                        "caller_lines_sent",
                        "caller_line_errors",
                    }
                }
                logger.warning(
                    "voice_call_failed run=%s case=%s code=%s stage=%s details=%s",
                    report.run_id, case.test_case_id, case.failure.code,
                    case.failure.stage.value, json.dumps(safe_details, sort_keys=True),
                )
            # C3 §4.5 step 2 (the one narrow call_runner change): the engine's dispatch-ack ladder
            # surfaces +60s exhaustion via a STRUCTURED marker (`failure.code`), never a substring
            # of `failure.message`. Pass it through on `CallAborted.marker` so the scheduler's
            # code-selection branch emits the `voice_dispatch_unacknowledged` receipt code instead
            # of the generic `call_failed`. No ladder logic lives here.
            marker = (
                case.failure.code
                if case.failure is not None
                and case.failure.code == _VOICE_DISPATCH_UNACKNOWLEDGED
                else None
            )
            facts = _call_ending_facts(case)
            if facts:
                # Both facts reach the receipt; the precedence that chose the code is unchanged.
                reason = f"{reason}; " + "; ".join(facts)
            detection = analyze_blocked_egress(
                allowed_hosts=effective_egress_allowed_hosts(self._context.job),
                proxy_blocked_hosts=runtime_proxy_blocked_hosts(runtime),
                action_log=action_log or (),
                world_hosts=runtime_endpoint_hosts(runtime),
                texts=(
                    reason,
                    case.failure.message if case.failure is not None else None,
                    agent_session_error.detail if agent_session_error is not None else None,
                    *call_error_texts(base.calls),
                ),
            )
            if detection.confirmed_hosts:
                from .job import HarnessStage

                await record_voice_usage(
                    outcome="failed",
                    failure_domain=failure_domain_for_code(EGRESS_BLOCKED),
                )
                raise CallAborted(
                    egress_blocked_message(
                        detection.confirmed_hosts, stage=HarnessStage.RUNNING
                    ),
                    partial=base,
                    code=EGRESS_BLOCKED,
                    blocked_hosts=detection.confirmed_hosts,
                )

            def _with_egress_note(message: str) -> str:
                if not detection.note_hosts:
                    return message
                from .job import HarnessStage

                return append_egress_blocked_note(
                    message,
                    detection.note_hosts,
                    stage=HarnessStage.RUNNING,
                    max_length=2000,
                )

            attributed = _attributed_stall(case)
            # Never override a stall attributed to the simulator (e.g. caller stopped answering
            # after the target agent spoke), including when a stall sits under a transcript error.
            stall_blame = (
                attributed
                if attributed is not None
                else (
                    _stall_attribution(case.result.messages)
                    if case.result is not None
                    and case.result.messages
                    and case_stop_reason in _CONVERSATION_STALL_FAILURE_CODES
                    else None
                )
            )
            simulator_blamed = (
                stall_blame is not None and stall_blame[0] == "simulator_stalled"
            )
            caller_hold_blame = (
                simulator_blamed
                and case.result is not None
                and _last_turn_caller_asked_to_hold(case.result.messages or ())
            )
            direct_agent_stall_code = (
                case.failure is not None
                and case.failure.code in _AGENT_FATAL_LOG_FAILURE_CODES
            )
            # A fatal agent crash stays `target_agent_failed` even if the caller asked to hold first.
            if agent_session_error is not None and (
                not simulator_blamed
                or (caller_hold_blame and agent_session_error.permanent)
            ):
                if agent_session_error.permanent:
                    fatal_reason = (
                        "Target agent failed with unrecoverable error: "
                        f"{agent_session_error.detail}"
                    )
                    if facts:
                        fatal_reason = f"{fatal_reason}; " + "; ".join(facts)
                    await record_voice_usage(
                        outcome="failed",
                        failure_domain=failure_domain_for_code("target_agent_failed"),
                    )
                    raise CallAborted(
                        _with_egress_note(fatal_reason),
                        partial=base,
                        code="target_agent_failed",
                        blocked_egress_notes=detection.note_hosts,
                    )
                if direct_agent_stall_code:
                    transient_reason = (
                        "Target agent session closed with error: "
                        f"{agent_session_error.detail}"
                    )
                    if facts:
                        transient_reason = f"{transient_reason}; " + "; ".join(facts)
                    await record_voice_usage(
                        outcome="failed",
                        failure_domain=failure_domain_for_code("target_agent_stalled"),
                    )
                    raise CallAborted(
                        _with_egress_note(transient_reason),
                        partial=base,
                        code="target_agent_stalled",
                        blocked_egress_notes=detection.note_hosts,
                    )
                # Non-permanent session error under a higher-precedence failure (e.g. transcript
                # finalization): keep that retryable failure code and attach the session detail.
                reason = (
                    f"{reason}; target agent session closed with error: "
                    f"{agent_session_error.detail}"
                )

            if agent_session_error is not None and simulator_blamed:
                facts.append(
                    "target agent session also closed with error: "
                    f"{agent_session_error.detail}"
                )

            if attributed is not None:
                code, reason = attributed
                if facts:
                    reason = f"{reason}; " + "; ".join(facts)
                await record_voice_usage(
                    outcome="failed",
                    failure_domain=failure_domain_for_code(code),
                )
                stall_cause = (
                    FailureCause.VOICE_AGENT_NEVER_SPOKE
                    if code == "target_agent_stalled"
                    and _agent_turn_count(case, turns=turns) == 0
                    else None
                )
                raise CallAborted(
                    _with_egress_note(reason),
                    partial=base,
                    code=code,
                    cause=stall_cause,
                    blocked_egress_notes=detection.note_hosts,
                )
            if (
                case.failure is not None
                and case.failure.code in {"target_billing_refused", "target_auth_failed"}
            ):
                raise CallAborted(
                    _with_egress_note(reason),
                    partial=None,
                    code=case.failure.code,
                    blocked_egress_notes=detection.note_hosts,
                )
            if (
                case.failure is not None
                and case.failure.code == "target_agent_tool_failed"
            ):
                await record_voice_usage(
                    outcome="failed",
                    failure_domain=failure_domain_for_code("target_agent_tool_failed"),
                )
                raise CallAborted(
                    _with_egress_note(case.failure.message),
                    partial=base,
                    code="target_agent_tool_failed",
                    blocked_egress_notes=detection.note_hosts,
                )
            if case.failure is not None and case.failure.code in TEXT_REHEARSAL_ENDINGS:
                # Text rehearsal's own endings keep their code; one refused before any dial placed no call.
                refused = case.failure.code in REFUSED_BEFORE_DIAL
                if not refused:
                    await record_voice_usage(
                        outcome="failed",
                        failure_domain=failure_domain_for_code(case.failure.code),
                    )
                raise CallAborted(
                    _with_egress_note(case.failure.message),
                    partial=None if refused else base,
                    code=case.failure.code,
                    cause=_voice_failure_cause(case, turns=turns, marker=marker),
                    blocked_egress_notes=detection.note_hosts,
                )
            await record_voice_usage(
                outcome="failed",
                failure_domain=failure_domain_for_code("voice_call_not_completed"),
            )
            raise CallAborted(
                _with_egress_note(
                    f"voice_call_not_completed: {case.status.value}: {reason}"
                ),
                partial=base,
                marker=marker,
                cause=_voice_failure_cause(case, turns=turns, marker=marker),
                blocked_egress_notes=detection.note_hosts,
            )

        blocked_egress_notes: tuple[str, ...] = ()
        if (
            not self._context.readiness_probe
            and (bool(base.unmeasured) or bool(base.missing_evidence))
        ):
            detection = analyze_blocked_egress(
                allowed_hosts=effective_egress_allowed_hosts(self._context.job),
                proxy_blocked_hosts=runtime_proxy_blocked_hosts(runtime),
                action_log=action_log or (),
                world_hosts=runtime_endpoint_hosts(runtime),
                texts=call_error_texts(base.calls),
            )
            if detection.confirmed_hosts:
                from .job import HarnessStage

                await record_voice_usage(
                    outcome="failed",
                    failure_domain=failure_domain_for_code(EGRESS_BLOCKED),
                )
                raise CallAborted(
                    egress_blocked_message(
                        detection.confirmed_hosts, stage=HarnessStage.RUNNING
                    ),
                    partial=base,
                    code=EGRESS_BLOCKED,
                    blocked_hosts=detection.confirmed_hosts,
                )
            blocked_egress_notes = detection.note_hosts

        await record_voice_usage(
            outcome="failed" if is_silent_agent else "completed",
            failure_domain=(
                failure_domain_for_code("simulator_stalled")
                if is_silent_agent
                else None
            ),
        )
        # Never fabricate calls for a call that produced no conversation -- the scheduler's own
        # coverage guarantee turns an empty `calls` tuple into evidence_missing/simulator
        # regardless of turns (hosted_scheduler.py's own unconditioned-on-turns rule).
        calls = () if is_silent_agent else base.calls
        # Copied rather than rebuilt field by field: relisting them dropped `messages` silently,
        # and the judge then had no transcript to settle a spoken claim against.
        return replace(
            base,
            calls=calls,
            evidence_collected=base.evidence_collected and not is_silent_agent,
            blocked_egress_notes=blocked_egress_notes,
            failure_cause=(
                FailureCause.VOICE_AGENT_NEVER_SPOKE if is_silent_agent else None
            ),
        )

    def _collect_calls(
        self,
        runtime: EnvironmentRuntime,
        *,
        request_bound: bool = False,
        call_execution_id: str | None = None,
    ) -> tuple[Call, ...]:
        """``request_bound`` is a release bundle's world, whose tool server traces every call it
        runs: its trace is the whole record, read strictly, and nothing else is consulted."""
        active_call_id = _clean_call_execution_id(call_execution_id)
        if request_bound and self._context.evidence_seam is EvidenceSeam.TOOL_TRACE:
            if active_call_id:
                return collect_tool_trace_calls(
                    runtime, strict=True, call_execution_id=active_call_id
                )
            return collect_tool_trace_calls(runtime, strict=True)
        return collect_seam_calls(
            runtime,
            self._context.evidence_seam,
            worker_names=contract_worker_names(self._context.bundle_dir, include_unlabelled=True),
            strict=True,
            routes=tool_routes(_bundle_contract(self._context.bundle_dir)),
            **({"call_execution_id": active_call_id} if active_call_id else {}),
        )
