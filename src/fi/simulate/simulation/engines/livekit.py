from __future__ import annotations

import array
import asyncio
import contextvars
import json
import math
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from pathlib import Path
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, AsyncIterable, AsyncIterator
from uuid import uuid4

try:
    from livekit import api, rtc
    from livekit.agents import (
        Agent,
        AgentSession,
        AudioConfig,
        BackgroundAudioPlayer,
        RunContext,
        StopResponse,
        ToolResult,
        function_tool,
        inference,
        metrics,
    )
    from livekit.agents.utils.audio import audio_frames_from_file
    from livekit.agents.voice.background_audio import BuiltinAudioClip
    from livekit.agents.types import (
        ATTRIBUTE_TRANSCRIPTION_TRACK_ID,
        TOPIC_TRANSCRIPTION,
    )
    from livekit.agents.voice import ModelSettings
    from livekit.agents.voice.io import TimedString
    from livekit.agents.voice.room_io import AudioInputOptions, RoomOptions
    from livekit.api import AccessToken, VideoGrants
    from livekit.plugins import silero
    from livekit.protocol.sip import (
        CreateSIPDispatchRuleRequest,
        DeleteSIPDispatchRuleRequest,
        ListSIPDispatchRuleRequest,
        SIPDispatchRule,
        SIPDispatchRuleDirect,
    )
except ImportError as exc:
    raise ImportError(
        "LiveKit mode requires the 'livekit' optional dependency"
    ) from exc

from datetime import datetime, timedelta, timezone

from fi.simulate._logging import redacted_exc_info
from .caller_barge_in import (
    CallerBargeIn,
    _RoomInterjectionAudio,
    caller_language,
    selected_call_indices,
)
from .opening import PromptOpeningGate
from .call_actor_voice import (
    SILENCE_RMS,
    CallActorsOnCall,
    CallActorVoice,
    at_level,
    with_call_actor_turns,
    world_access,
    world_records,
)
from fi.simulate.agent.definition import (
    AgentDefinition,
    LiveKitSimulatorRuntime,
    LLMConfig,
    ProviderEvidenceConfig,
    RetellTargetConfig,
    SimulatorAgentDefinition,
    STTConfig,
    TelephonyTransport,
    TTSConfig,
    VapiTargetConfig,
    VoiceProviderTarget,
)
from fi.simulate.artifacts.manifest import ArtifactManifestEntry
from fi.simulate.evidence.base import EvidenceSourceSummary
from fi.simulate.evidence.providers import (
    EvidenceContext,
    ProviderConfigError,
    ProviderFetchResult,
    RetellEvidenceSource,
    VapiEvidenceSource,
)
from fi.simulate.endpoints.originators import (
    CallOriginator,
    build_call_originator,
    finalize_originator,
)
from fi.simulate.simulation.bridge import LiveKitAudioBridge
from fi.simulate.simulation.bridge.audio import PCMResampler
from fi.simulate.simulation.livekit_models import (
    LiveKitModels,
    build_livekit_llm,
    build_livekit_models,
    build_livekit_tts,
)
from fi.simulate.recording.room_recorder import (
    RoomRecorder,
    mix_recordings,
    mix_recordings_stereo,
)
from fi.simulate.runtime import (
    FailureStage,
    SimulationFailure,
    TestCaseStatus,
    derive_test_case_id,
    new_run_id,
)
from fi.simulate.runtime.failures import (
    MAX_PROVIDER_RETRY_AFTER_SECONDS,
    PROVIDER_THROTTLE_NOTIFIER,
    PROVIDER_THROTTLE_STATUS_CODES,
    parse_retry_after_seconds,
    resolve_provider_retry_after_seconds,
)
from fi.simulate.simulation.engines.base import BaseEngine
from fi.simulate.simulation.engines.livekit_text import (
    AGENT_STATE_ATTRIBUTE,
    CALL_ACTORS_MESSAGE,
    CALL_ACTORS_REFUSED,
    CHAT_TOPIC,
    LINE_NOT_SENT,
    NO_AUDIO_TRACK,
    NO_REPLY,
    NO_REPLY_MESSAGE,
    ONE_ANSWER_MESSAGE,
    TEXT_REHEARSAL,
    UNSUPPORTED_TRANSPORT,
    CallerLineSender,
    TargetTurnGate,
    line_not_sent_message,
    unsupported_transport_message,
    without_timings,
)
from fi.simulate.simulation.generator import ScenarioGenerator
from fi.simulate.simulation.models import Persona, Scenario, TestCaseResult, TestReport
from fi.simulate.simulation.call_actors import (
    ACTOR_VOICES_ALIAS,
    ACTOR_WORLD_ALIAS,
)
from fi.simulate.simulation.voice_prompt import (
    HOLD_MARKER,
    CallType,
    build_voice_simulator_prompt,
)

logger = logging.getLogger(__name__)
_SAFE_ROOM = re.compile(r"[^A-Za-z0-9_.-]+")
# On conversation end, wait up to this long for the simulator to finish its own
# closing turn (a LiveKit turn lands in history only after its TTS finishes).
_FINAL_TURN_COMMIT_WAIT_SECONDS = 30.0
# After the simulator's last turn the target may answer it ("thanks, bye"), and a call cut by the
# deadline may still have a tool result pending. The recorder hears those words either way, so the
# transcript must too: listen on for the target, then delete the room.
_TARGET_REPLY_GRACE_SECONDS = 8.0
# Quiet time after the target's speech before its turn is committed: STT endpointing waits up to
# 3 s for more speech, and a transcription stream closes shortly after playback ends.
_TARGET_TURN_SETTLE_SECONDS = 3.5
_TRAILING_TARGET_WAIT_SECONDS = 30.0
# The hosted platform inflates ``cleanup_timeout`` to carry the whole run
# budget (observed 1470s); as a per-step cleanup bound it must stay capped.
_MAX_CLEANUP_TIMEOUT_SECONDS = 60.0
# A dead LiveKit signal connection can leave any one SDK cleanup await pending
# indefinitely. The case-level deadline is still the outer bound, but no
# single best-effort operation may consume it all and starve every cleanup that
# follows. Session close gets longer because it drains several SDK activities.
_CLEANUP_STEP_TIMEOUT_SECONDS = 8.0
_SESSION_CLEANUP_TIMEOUT_SECONDS = 15.0
_BACKGROUND_AUDIO_CLEANUP_TIMEOUT_SECONDS = 5.0
_NO_CONVERSATION_TIMEOUT_SECONDS = 120.0
# How long the side that was meant to speak first is given before the simulated person speaks
# instead. Both sides are voice agents waiting to be addressed, so when the one that placed the call
# says nothing the call is silence until a deadline discards it, and nothing was learned about
# either side. Kept well under the timeout above, which is what abandons a call nobody started.
#
# Four seconds is the explicit grace period for an agent that is configured to speak first.
# Speech onset wins the race; this is not an endpointing delay after the greeting.
_OPEN_INSTEAD_AFTER_SECONDS = 4.0
# Frequency and length per kind of mailbox. FULL has no entry: it invites no message.
_VOICEMAIL_TONE_BY_STYLE: dict[str, tuple[float, float]] = {
    "personal": (1000.0, 0.40),
    "carrier": (1400.0, 0.33),
    "operator": (440.0, 0.52),
}
_DEFAULT_VOICEMAIL_STYLE = "personal"
# Loud enough to be unmistakable against speech, which reaches 15000 to 23000 of 32768.
_VOICEMAIL_TONE_VOLUME = 0.8
# A mailbox plays one greeting and then records, so the eight-message conversation floor is
# unreachable however well the agent behaves, and holding it there errored every voicemail call.
_VOICEMAIL_MIN_TURN_MESSAGES = 1
# How long a mailbox records before cutting the line, from the end of the tone or greeting. Without a
# bound the call runs to the silence watchdog with the agent still talking into a machine.
_VOICEMAIL_RECORD_SECONDS = 40.0
# Resamplers into the mixer's rate, one per source rate, kept because ``ratecv`` is stateful.
_MIXER_RESAMPLERS: dict[tuple[int, int], PCMResampler] = {}
# How long after the mailbox stops speaking the tone comes. A real system leaves a beat.
_VOICEMAIL_TONE_GAP_SECONDS = 0.7
# How long to wait for the mailbox to say anything before giving up on the tone. Bounded so a
# mailbox that never speaks cannot leave this task pending for the length of the call.
_VOICEMAIL_TONE_WAIT_SECONDS = 40.0
# The mixer reinterprets frames at this rate rather than resampling them, so anything published
# through it must be produced here or it plays at the wrong pitch and length.
_BACKGROUND_MIXER_RATE = 48000
# Each web case drives a full voice pipeline (STT/LLM/TTS + LiveKit conns) in one
# child; too many starve the pod's CPU. This is an OPS CEILING on the
# config-driven ``max_parallel_cases`` (not a replacement for it) — tune
# ``ALK_VOICE_MAX_CASE_CONCURRENCY`` to the pod's cores. Caps web cases only.
_VOICE_MAX_CASE_CONCURRENCY_DEFAULT = 4

# --- C3 dispatch acknowledgment (call-affinity contract v0.4) ---------------------------------
#
# The structured marker the ack ladder raises on exhaustion. It travels as the failure ``code``
# (a STRUCTURED field), NEVER as a substring of ``failure.message`` (C3 §4.4/§4.5). CallRunner
# re-raises it on ``CallAborted.marker`` and the hosted scheduler selects the receipt code from
# that same field.
VOICE_DISPATCH_UNACKNOWLEDGED = "voice_dispatch_unacknowledged"

# Fixed WALL-CLOCK ack marks (seconds) measured from the FIRST ``create_dispatch`` return
# (C3 §4.3 "Budget semantics"). +20/+40 are re-creation marks (attempts 2 and 3); +60 is the
# exhaustion mark. Total ack budget <= 60s, which nests inside READINESS_TIMEOUT_SECONDS=120 by
# construction, so exhaustion preempts the readiness timeout (60 < 120) without touching
# ``run_seconds`` or its pad.
DISPATCH_ACK_MARKS: tuple[float, float, float] = (20.0, 40.0, 60.0)

# Hosted-harness-only opt-in (C3 §4.5 cross-lane gate). The ladder activates ONLY when this
# environment flag is truthy. The hosted provisioner sets it in the hosted sandbox environment
# (present only on the hosted path / parallelism runtime context); it is ABSENT on the local lane,
# where the engine's readiness path stays byte-unchanged (no ladder, no re-dispatch, no new code).
# TODO(azain): confirm the hosted provisioner threads this flag (or an equivalent parallelism
# runtime-context signal) through to the guest environment; the engine reads it here the same way
# it reads the other FI_* worker knobs directly from ``os.environ``.
_DISPATCH_ACK_ENV = "FI_HOSTED_DISPATCH_ACK"


class DispatchUnacknowledgedError(Exception):
    """Raised by the dispatch-ack ladder at the +60s exhaustion mark (C3 §4.3 step 4).

    Deliberately NOT an :class:`asyncio.TimeoutError`: that path (the engine's readiness-stage
    handler) maps to ``TestCaseStatus.AGENT_UNAVAILABLE`` -> ``WorldUnavailable`` -> world
    retirement, the exact outcome C3 §7 decision 2 forbids. The marker rides a structured
    attribute, never message text, so downstream code selects the receipt code without
    string-matching ``failure.message``.
    """

    marker = VOICE_DISPATCH_UNACKNOWLEDGED

    def __init__(
        self,
        *,
        room_name: str,
        agent_name: str,
        attempts: int,
        marks: tuple[float, ...],
    ) -> None:
        super().__init__(
            f"{VOICE_DISPATCH_UNACKNOWLEDGED}: dispatch to agent "
            f"{agent_name!r} in room {room_name!r} not acknowledged after {attempts} attempt(s)"
        )
        self.room_name = room_name
        self.agent_name = agent_name
        self.attempts = attempts
        self.marks = tuple(marks)


def _dispatch_ack_enabled() -> bool:
    """Hosted-harness opt-in gate for the dispatch-ack ladder (C3 §4.5).

    Byte-unchanged local-lane behaviour depends on this returning ``False`` whenever the hosted
    flag is absent, so the check is deliberately strict (an explicitly truthy value only).
    """
    raw = (os.environ.get(_DISPATCH_ACK_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _dispatch_agent_name_of(dispatch: Any) -> str | None:
    """Agent name carried by a listed dispatch object (ListAgentDispatch row).

    TODO(azain): confirm the EU LiveKit ``AgentDispatch`` field name for the target agent; the
    1.7.1 protobuf uses ``agent_name``. Kept behind this accessor so the field is changed in one
    place.
    """
    return getattr(dispatch, "agent_name", None) or getattr(dispatch, "name", None)


def _dispatch_id_of(dispatch: Any) -> str | None:
    """Server dispatch id used to delete a stale dispatch (DeleteAgentDispatch).

    TODO(azain): confirm the EU LiveKit ``AgentDispatch`` id field; the 1.7.1 protobuf uses ``id``.
    """
    return getattr(dispatch, "id", None) or getattr(dispatch, "dispatch_id", None)


def _listed_dispatches(response: Any) -> list[Any]:
    """Normalize a ListAgentDispatch response into a list of dispatch rows.

    TODO(azain): confirm whether the EU server returns a bare list or a wrapper carrying
    ``.agent_dispatches``; both shapes are accepted here.
    """
    if response is None:
        return []
    inner = getattr(response, "agent_dispatches", None)
    if inner is not None:
        return list(inner)
    if isinstance(response, (list, tuple)):
        return list(response)
    return []


async def _run_dispatch_ack_ladder(
    *,
    await_join: "Callable[[float], Awaitable[Any]]",
    list_dispatches: "Callable[[], Awaitable[Any]]",
    delete_dispatch: "Callable[[Any], Awaitable[None]]",
    create_dispatch: "Callable[[], Awaitable[None]]",
    dispatch_name_of: "Callable[[Any], str | None]",
    agent_name: str,
    room_name: str,
    first_dispatch_at: float,
    marks: tuple[float, ...] = DISPATCH_ACK_MARKS,
    now: "Callable[[], float]" = time.monotonic,
    logger: "logging.Logger" = logger,
) -> Any:
    """The concurrent dispatch-ack ladder (C3 §4.3), decoupled from LiveKit types for testability.

    ``await_join(timeout)`` waits up to ``timeout`` seconds for the end-to-end join signal and
    returns the joined target (truthy) or ``None`` on timeout — it is the ladder's ONLY blocking
    seam and it stops being consulted the instant a join is observed (C3 §4.4: no delete/re-create
    after the join edge). Marks are FIXED wall-clock offsets from ``first_dispatch_at``; a slow
    attempt is forfeited at its mark, never extended. Returns the joined target on ack; raises
    :class:`DispatchUnacknowledgedError` at the +60s mark on exhaustion.

    Invariant (C3 §4.3 step 2): at most ONE outstanding dispatch per (room, agent name). Before any
    re-create the ladder (a) reconciles a prior attempt's still-in-flight create — possibly
    outstanding, so it issues NO new dispatch that mark; (b) lists the room's dispatches and
    delete-firsts any still listed for this agent name; (c) never re-dispatches on a failed list.
    """

    attempts = 1  # the initial pre-ladder create_dispatch is attempt 1
    inflight_create: "asyncio.Future[Any] | None" = None
    leftover: list["asyncio.Future[Any]"] = []
    try:
        for idx, mark in enumerate(marks):
            deadline = first_dispatch_at + mark
            timeout = deadline - now()
            join = await await_join(timeout if timeout > 0.0 else 0.0)
            if join is not None:
                # Join observed -> stop evaluating marks; never delete/re-create after this edge.
                return join
            if idx == len(marks) - 1:
                # +60s exhaustion mark: abort the readiness wait with the ladder's OWN typed
                # exception (NOT an asyncio.TimeoutError).
                raise DispatchUnacknowledgedError(
                    room_name=room_name,
                    agent_name=agent_name,
                    attempts=attempts,
                    marks=tuple(marks),
                )

            next_deadline = first_dispatch_at + marks[idx + 1]

            # (a) Reconcile any still-in-flight create from the prior attempt (C3 §4.3 forfeit
            # rule). It cannot be confirmed-absent cheaply, so treat it as possibly-outstanding
            # and issue NO new dispatch this mark. The at-most-one-outstanding invariant wins over
            # the fixed-mark cadence; the clock still advances on schedule.
            if inflight_create is not None:
                if not inflight_create.done():
                    logger.warning(
                        "dispatch-ack: prior create still in-flight at +%ss mark; skipping "
                        "re-dispatch to preserve at-most-one-outstanding (room=%s agent=%s)",
                        mark,
                        room_name,
                        agent_name,
                    )
                    continue
                inflight_create = None

            # (b) List the room's dispatches BEFORE any re-create (C3 §4.3 step 1). A failed list
            # means possibly-outstanding: MUST NOT re-dispatch on it. The call is window-bounded
            # exactly like the create below (:316-320): a stalled dispatch-API call MUST NOT run
            # past this attempt's mark, or the whole ladder blocks and no typed exhaustion fires.
            # A wait_for overrun raises asyncio.TimeoutError, caught here as a possibly-outstanding
            # list — same handling as any other list error.
            list_timeout = next_deadline - now()
            try:
                listed = _listed_dispatches(
                    await asyncio.wait_for(
                        list_dispatches(),
                        timeout=list_timeout if list_timeout > 0.0 else 0.0,
                    )
                )
            except Exception:  # noqa: BLE001 - any list error/overrun is "possibly-outstanding"
                logger.warning(
                    "dispatch-ack: ListAgentDispatch failed or overran its window at +%ss mark; "
                    "not re-dispatching (room=%s agent=%s)",
                    mark,
                    room_name,
                    agent_name,
                )
                continue

            # (c) Delete any stale dispatch still listed for THIS agent name, then re-create. If a
            # listed dispatch cannot be deleted it remains outstanding, so do NOT create a second.
            stale = [d for d in listed if dispatch_name_of(d) == agent_name]
            blocked = False
            for d in stale:
                # Window-bounded like the list/create: a stalled delete must not run past this
                # attempt's mark. A wait_for overrun raises asyncio.TimeoutError, caught here — the
                # dispatch is then possibly-outstanding, so no re-create this mark (same handling as
                # any other delete error).
                delete_timeout = next_deadline - now()
                try:
                    await asyncio.wait_for(
                        delete_dispatch(d),
                        timeout=delete_timeout if delete_timeout > 0.0 else 0.0,
                    )
                except Exception:  # noqa: BLE001 - delete error/overrun -> still outstanding
                    logger.warning(
                        "dispatch-ack: DeleteAgentDispatch failed or overran its window; leaving "
                        "the single outstanding dispatch, no re-create this mark (room=%s agent=%s)",
                        room_name,
                        agent_name,
                    )
                    blocked = True
                    break
            if blocked:
                continue

            # (d) Create the replacement dispatch, bounded to this attempt's window. A create that
            # has not returned by the next mark is possibly-outstanding -> reconciled at (a). A
            # create that fails spends the attempt and folds into the ack budget (C3 §4.3 step 4).
            attempts += 1
            create_task = asyncio.ensure_future(create_dispatch())
            create_timeout = next_deadline - now()
            done, _ = await asyncio.wait(
                {create_task}, timeout=create_timeout if create_timeout > 0.0 else 0.0
            )
            if create_task not in done:
                inflight_create = create_task
                leftover.append(create_task)
                continue
            try:
                create_task.result()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "dispatch-ack: re-create failed at +%ss mark; attempt spent, folds into the "
                    "ack budget (room=%s agent=%s)",
                    mark,
                    room_name,
                    agent_name,
                )
                continue

        # Defensive: the last mark always returns or raises above.
        raise DispatchUnacknowledgedError(
            room_name=room_name,
            agent_name=agent_name,
            attempts=attempts,
            marks=tuple(marks),
        )
    finally:
        for task in leftover:
            if not task.done():
                task.cancel()
        if leftover:
            await asyncio.gather(*leftover, return_exceptions=True)


async def _await_target_audio_with_dispatch_ack(
    room: "rtc.Room",
    *,
    excluded_identities: set[str],
    target_identity: str | None,
    readiness_timeout: float,
    api_client: Any,
    room_name: str,
    agent_name: str,
    metadata: str,
    first_dispatch_at: float,
    marks: tuple[float, ...] = DISPATCH_ACK_MARKS,
    now: "Callable[[], float]" = time.monotonic,
) -> "_TargetParticipant":
    """Hosted-lane wrapper: run ``_wait_for_target_audio`` under the concurrent ack ladder.

    The single readiness wait is the ack signal (C3 §4.2: end-to-end join). It is kept alive for
    at least the full ack budget so a late-but-acked join inside the window is not pre-empted by
    the readiness wait's own timeout; the ladder ends the wait early at +60s on exhaustion by
    raising :class:`DispatchUnacknowledgedError`. The wrapper owns cancellation of the readiness
    task.

    TODO(azain): the join signal consumed here is the engine's existing target-audio readiness
    edge. Confirm the concrete EU-LiveKit end-to-end signal (participant-joined event vs. poll vs.
    dispatch job-state) and the participant-identity convention the dispatched agent joins under
    (C3 §8 items 1/10); an event/push edge is preferred over polling to close the
    delete-a-delivered-dispatch race.
    """

    readiness_task: "asyncio.Future[_TargetParticipant]" = asyncio.ensure_future(
        _wait_for_target_audio(
            room,
            excluded_identities=excluded_identities,
            target_identity=target_identity,
            # Keep the readiness wait alive across the whole ack budget; the ladder governs the
            # early +60s cutoff. Hosted-gated, so the local lane is unaffected.
            timeout=max(readiness_timeout, marks[-1] + 1.0),
        )
    )

    def _consume_readiness() -> "_TargetParticipant | None":
        # Precondition: readiness_task is done. Distinguish its outcome (C3 §4.2): a genuine
        # readiness TIMEOUT (or a cancellation) means not-joined -> continue the ladder to
        # ack-exhaustion. ANY OTHER exception is a real readiness CRASH -> RE-RAISE it so it
        # propagates to the engine's normal error handling (livekit_case_failed) instead of being
        # swallowed into a not-joined path that mislabels it voice_dispatch_unacknowledged
        # (retryable infrastructure).
        if readiness_task.cancelled():
            return None
        exc = readiness_task.exception()
        if exc is not None:
            if isinstance(exc, asyncio.TimeoutError):
                return None
            raise exc
        return readiness_task.result()

    async def await_join(timeout: float) -> "_TargetParticipant | None":
        if timeout <= 0.0:
            if readiness_task.done():
                return _consume_readiness()
            return None
        done, _ = await asyncio.wait({readiness_task}, timeout=timeout)
        if readiness_task in done:
            return _consume_readiness()
        return None

    async def list_dispatches() -> Any:
        # TODO(azain): confirm the harness LiveKit API key carries ListAgentDispatch grants on EU
        # and the deployed server version supports it (C3 §4.5 / §8 item 3).
        return await api_client.agent_dispatch.list_dispatch(
            api.ListAgentDispatchRequest(room=room_name)
        )

    async def delete_dispatch(dispatch: Any) -> None:
        # TODO(azain): confirm DeleteAgentDispatch grants + whether a dropped dispatch lingers in
        # the list, and the delete-vs-slow-join race semantics (C3 §4.5(a)/(b), §8 items 4/5).
        dispatch_id = _dispatch_id_of(dispatch)
        await api_client.agent_dispatch.delete_dispatch(
            api.DeleteAgentDispatchRequest(dispatch_id=dispatch_id, room=room_name)
        )

    async def create_dispatch() -> None:
        await api_client.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                agent_name=agent_name,
                room=room_name,
                metadata=metadata,
            )
        )

    try:
        return await _run_dispatch_ack_ladder(
            await_join=await_join,
            list_dispatches=list_dispatches,
            delete_dispatch=delete_dispatch,
            create_dispatch=create_dispatch,
            dispatch_name_of=_dispatch_agent_name_of,
            agent_name=agent_name,
            room_name=room_name,
            first_dispatch_at=first_dispatch_at,
            marks=marks,
            now=now,
        )
    finally:
        if not readiness_task.done():
            readiness_task.cancel()
        await asyncio.gather(readiness_task, return_exceptions=True)


def _simulator_participant_identity(persona: Persona, test_case_id: str) -> str:
    """Give repository agents the scenario caller ANI through a standard identity seam.

    LiveKit token metadata is not exposed consistently across every SDK/agent version. The
    harness therefore uses the identity convention already understood by repository voice
    agents: ``fagi-simulator-phone-<digits>-...``. A persona without a fixture-derived phone
    keeps the legacy anonymous identity.
    """
    definition = persona.persona if isinstance(persona.persona, dict) else {}
    metadata = definition.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    digits = re.sub(r"\D", "", str(metadata.get("caller_phone") or ""))
    suffix = test_case_id[-12:]
    if 7 <= len(digits) <= 15:
        return f"fagi-simulator-phone-{digits}-{suffix}"
    return f"fagi-simulator-{suffix}"


def _voice_max_case_concurrency() -> int:
    raw = os.environ.get("ALK_VOICE_MAX_CASE_CONCURRENCY", "").strip()
    if not raw:
        return _VOICE_MAX_CASE_CONCURRENCY_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        return _VOICE_MAX_CASE_CONCURRENCY_DEFAULT
    return value if value >= 1 else _VOICE_MAX_CASE_CONCURRENCY_DEFAULT


_silero_vad: Any | None = None
_silero_vad_guard = threading.Lock()


def _load_silero_vad_sync() -> Any:
    """One shared VAD per process; per-case ``VAD.load()`` ran a synchronous
    model load on the event loop for every concurrent case."""
    global _silero_vad
    with _silero_vad_guard:
        if _silero_vad is None:
            _silero_vad = silero.VAD.load()
    return _silero_vad


@dataclass(frozen=True)
class _TargetParticipant:
    identity: str
    sid: str
    audio_track_sid: str
    attributes: dict[str, str] = field(default_factory=dict)


@dataclass
class _CaseOutcome:
    status: TestCaseStatus
    transcript: str = ""
    messages: list[dict[str, str]] = field(default_factory=list)
    failure: SimulationFailure | None = None
    audio_input_path: str | None = None
    audio_output_path: str | None = None
    audio_combined_path: str | None = None
    audio_stereo_path: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)
    evidence: list[EvidenceSourceSummary] = field(default_factory=list)
    provider_artifacts: list[ArtifactManifestEntry] = field(default_factory=list)


class _PreparationFailed(Exception):
    """Stop preparation without bypassing evidence finalization and cleanup."""


def _dispatch_metadata_json(agent_definition) -> str:
    """Metadata for the target agent's LiveKit dispatch.

    EMPTY by default: a target agent built from a LiveKit template branches on
    ``ctx.job.metadata`` and treats any non-empty payload as an outbound/no-greet
    job, so it never publishes an audio track and readiness times out
    (``agent_unavailable``). Only a target explicitly built to consume dispatch
    metadata sets ``agent_definition.dispatch_metadata``.
    """
    meta = getattr(agent_definition, "dispatch_metadata", None)
    return json.dumps(meta, sort_keys=True) if meta else ""


def _resolve_target_profile(kind: str):
    """Look up the target adapter's profile — the factory that replaced the
    engine's ``transport.kind`` branching. Unknown kinds fail loudly, which is
    what makes it safe to open ``TelephonyTransport.kind`` from a Literal to a
    free string later."""
    from fi.simulate.endpoints.profiles import get_profile

    profile = get_profile(kind)
    if profile is None:
        raise ValueError(f"unsupported_transport_kind: {kind}")
    return profile


def _simulator_turn_handling(
    *,
    vad: object | None,
    allow_interruptions: bool | None = None,
    min_endpointing_delay: float | None = None,
    max_endpointing_delay: float | None = None,
    interruption_min_duration: float | None = None,
    preserve_audio_during_barge_in: bool = False,
) -> dict[str, object]:
    return {
        # Audio end-of-turn detection uses the words and acoustic delivery rather than treating
        # every pause as a completed thought. The local model keeps hosted E2B workers independent
        # from LiveKit Inference and falls back internally if a prediction is unavailable.
        "turn_detection": (
            inference.TurnDetector(version="v1-mini") if vad is not None else "stt"
        ),
        "endpointing": {
            "mode": "dynamic",
            "min_delay": (
                min_endpointing_delay if min_endpointing_delay is not None else 0.3
            ),
            "max_delay": (
                max_endpointing_delay if max_endpointing_delay is not None else 2.5
            ),
        },
        # A real caller interrupts, but only over something long enough to be worth interrupting.
        "interruption": {
            "enabled": (True if allow_interruptions is None else allow_interruptions),
            "discard_audio_if_uninterruptible": not preserve_audio_during_barge_in,
            "min_duration": interruption_min_duration or 0.6,
        },
        # Prepare both words and audio while end-of-turn is being confirmed. LiveKit discards the
        # speculative work if speech resumes; no unconfirmed audio is played to the target.
        "preemptive_generation": {"enabled": True, "preemptive_tts": True},
    }


class _TestRunnerAgent(Agent):
    _prompt_opening: PromptOpeningGate | None = None

    _call_over: bool = False

    def __init__(
        self,
        persona: Persona,
        *,
        min_turn_messages: int = 0,
        **kwargs,
    ):
        turn_handling = kwargs.setdefault(
            "turn_handling",
            _simulator_turn_handling(vad=kwargs.get("vad")),
        )
        super().__init__(**kwargs)
        self._persona = persona
        self._mood = _CallerMood(persona)
        self._min_turn_messages = min_turn_messages
        self._session_turn_handling = turn_handling
        self._session: AgentSession | None = None
        # The event that closed the session, so a case can report what closed it.
        self.session_close: Any | None = None
        self._end_requested = asyncio.Event()
        self._end_speech_handle: Any | None = None
        self._hold_check: asyncio.Task | None = None
        self._answer_again: asyncio.Task | None = None
        self._call_over = False
        self._usage_collector = metrics.ModelUsageCollector()
        self._prompt_opening: PromptOpeningGate | None = None
        self._caller_barge_in: CallerBargeIn | None = None
        # Told about each committed agent turn; True while an actor holds the line.
        self._call_actor_turn: Any = None
        self._on_suppressed_user_turn: Callable[[Any, bool], None] | None = None
        # The person's speech so far, so a background voice is set against how loud they are.
        self._voice_squares = 0.0
        self._voice_samples = 0

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:
        if self._call_over:
            if self._session is not None:
                self._session.history.insert(new_message)
            if self._on_suppressed_user_turn is not None:
                self._on_suppressed_user_turn(new_message, False)
            raise StopResponse()
        gate = self._prompt_opening
        if gate is not None and not gate.accepts(new_message.text_content):
            logger.info("prompt opening gate: waiting after non-interactive disclosure")
            if self._on_suppressed_user_turn is not None:
                self._on_suppressed_user_turn(new_message, False)
            raise StopResponse()
        if self._call_actor_turn is not None and await self._call_actor_turn(
            new_message.text_content or ""
        ):
            # Someone else holds the line and has answered this turn; the person stays silent.
            if self._session is not None:
                self._session.history.insert(new_message)
            await _remember_answered_turn(self, new_message)
            if self._on_suppressed_user_turn is not None:
                self._on_suppressed_user_turn(new_message, False)
            raise StopResponse()
        if self._caller_barge_in is not None:
            self._caller_barge_in.target_ended()
            await self._caller_barge_in.wait_for_interjection()
            self._caller_barge_in.dialogue_started()
            if getattr(self._caller_barge_in, "interjected_current_turn", False):
                # The caller already spoke over this turn. Let the target react
                # or continue instead of generating a second, contextless reply.
                if self._session is not None:
                    self._session.history.insert(new_message)
                await _remember_answered_turn(self, new_message)
                if self._on_suppressed_user_turn is not None:
                    self._on_suppressed_user_turn(new_message, True)
                raise StopResponse()

    @function_tool(
        name="endCall",
        # Nothing quotable and nothing English-specific: wording here comes back out as speech.
        description=(
            "Ends the call. Nothing else ends it and no one else ends it for you. "
            "Use it only in the same turn as your goodbye, never in a turn that asks something."
        ),
    )
    async def end_call(self, ctx: RunContext) -> str | None:
        if self._session is None:
            logger.warning("endCall refused: no session yet")
            return "Continue the conversation before ending the call."
        if getattr(self._session, "user_state", None) == "speaking":
            logger.warning("endCall refused: the other side is still speaking")
            return "Not yet: the other person is still talking. Let them finish, then call endCall again."
        if _asks_question(self._saying):
            # A caller that asks and hangs up in the same breath never hears the answer.
            logger.warning("endCall refused: this turn asks a question")
            # No extra reply: the question was already spoken, the caller should now listen.
            return ToolResult(
                "Not yet: you just asked a question. Wait for the answer, then decide.",
                reply_required=False,
            )
        messages = _session_messages(self._session)
        floor, alternation_required = _turn_requirements(self._min_turn_messages)
        below_floor = len(messages) < floor or (
            alternation_required and not _has_role_alternation(messages)
        )
        if below_floor and _target_has_gone_quiet(messages):
            below_floor = False
        if below_floor:
            # Whether the caller ever reached for this tool, and why it was turned away, is the
            # difference between a simulator that will not hang up and one that was not allowed to.
            logger.warning(
                "endCall refused: %d messages, floor %d, alternating=%s",
                len(messages),
                floor,
                _has_role_alternation(messages),
            )
            # "Not yet" rather than "stop asking", or the caller never retries the tool.
            return (
                f"Not yet: {len(messages)} of {floor} messages so far and both speakers must "
                "have spoken. Keep the conversation going, then call endCall again."
            )
        logger.warning("endCall accepted after %d messages", len(messages))
        # The tool runs inside the same SpeechHandle that carries the model's
        # natural closing sentence. Remember that exact handle before waking
        # the outer runner so it cannot snapshot history in the brief interval
        # before TTS starts and ``session.current_speech`` becomes non-None.
        self._end_speech_handle = ctx.speech_handle
        self._goodbye_said = bool(_letters(_STAGE_DIRECTION.sub("", self._saying)))
        self._end_requested.set()
        return None

    async def wait_for_end_speech(self) -> None:
        if self._end_speech_handle is not None:
            await self._end_speech_handle


    def end_of_call(self) -> None:
        """Stop replying: whatever the target still says is recorded but no longer answered."""
        self._call_over = True
        for task in (
            getattr(self, "_hold_check", None),
            getattr(self, "_answer_again", None),
        ):
            if task is not None and not task.done():
                task.cancel()


    @property
    def started_session(self) -> AgentSession | None:
        return self._session

    @property
    def end_requested(self) -> asyncio.Event:
        return self._end_requested

    @property
    def model_usage(self) -> list[dict[str, object]]:
        return [
            usage.model_dump(mode="json")
            for usage in sorted(
                self._usage_collector.flatten(),
                key=lambda usage: (usage.type, usage.provider, usage.model),
            )
        ]

    async def start_session(
        self,
        room: rtc.Room,
        *,
        participant_kinds: list | None = None,
        participant_identity: str | None = None,
        text_rehearsal: bool = False,
    ) -> AgentSession:
        session = AgentSession(
            stt=self.stt,
            llm=self.llm,
            tts=self.tts,
            vad=self.vad,
            turn_handling=self._session_turn_handling,
        )
        self._session = session
        self.session_close = None

        def on_close(event: Any) -> None:
            self.session_close = event

        session.on("close", on_close)
        session.on(
            "metrics_collected",
            lambda event: self._usage_collector.collect(event.metrics),
        )
        for event_name in (
            "agent_state_changed",
            "user_state_changed",
            "user_input_transcribed",
            "conversation_item_added",
            "speech_created",
            "error",
        ):

            def record_event(event, name=event_name):
                item = getattr(event, "item", None)
                logger.info(
                    "voice event=%s old=%s new=%s final=%s role=%s interrupted=%s agent=%s user=%s speech_id=%s error_type=%s",
                    name,
                    getattr(event, "old_state", None),
                    getattr(event, "new_state", None),
                    getattr(event, "is_final", None),
                    getattr(item, "role", None),
                    getattr(item, "interrupted", None),
                    getattr(session, "agent_state", None),
                    getattr(session, "user_state", None),
                    getattr(getattr(event, "speech_handle", None), "id", None),
                    type(getattr(event, "error", None)).__name__,
                )

            session.on(event_name, record_event)
        default_kinds = [
            rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
            getattr(
                rtc.ParticipantKind,
                "PARTICIPANT_KIND_AGENT",
                rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
            ),
            rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
        ]
        room_kwargs: dict = {
            "audio_input": AudioInputOptions(
                pre_connect_audio=False,
                pre_connect_audio_timeout=3.0,
            ),
            # Enabled to build RoomIO's TranscriptSynchronizer, which aligns the
            # spoken transcript to audio playback. On an interruption the
            # recorded turn is then truncated to what was actually said instead
            # of the full LLM text (playback-timing estimate — works with any
            # TTS, unlike use_tts_aligned_transcript which needs word timing our
            # Deepgram/Gemini voices don't emit and would drop the turn). The
            # simulator's transcription is published to the room as a harmless
            # side effect (our target-transcription handler filters by identity).
            "text_output": True,
            "close_on_disconnect": False,
            "delete_room_on_close": False,
            "participant_kinds": participant_kinds or default_kinds,
        }
        if participant_identity:
            room_kwargs["participant_identity"] = participant_identity
        if text_rehearsal:
            # No audio track is published, so the agent's speech-to-text has nothing to hear and
            # nothing to bill; the caller hears nothing and reads the agent's text instead.
            room_kwargs["audio_input"] = False
            room_kwargs["audio_output"] = False
        await session.start(
            self,
            room=room,
            room_options=RoomOptions(**room_kwargs),
        )
        if not text_rehearsal:
            await self._maybe_start_background_audio(room, session)
        return session

    async def _maybe_start_background_audio(
        self, room: "rtc.Room", session: "AgentSession"
    ) -> None:
        """Mix caller-side ambient noise under the simulated caller, if the run asked for it.

        Off unless HARNESS_BACKGROUND_NOISE names a source: a LiveKit builtin clip name, or an
        http(s) URL to an ambient file. Any failure is swallowed, because a call without ambience is
        preferable to a dropped one.
        """
        source = os.environ.get("HARNESS_BACKGROUND_NOISE", "").strip()
        # A mailbox needs this method for its tone and its recording timer, and FULL has no tone.
        tone_style = _voicemail_tone_style()
        if _answered_by_voicemail() and source:
            # Nothing stands behind a recording, and a room behind one gives the game away.
            logger.info("mailbox answered, so ambience is dropped (noise %r)", source)
            source = ""
        if (
            not source
            and not tone_style
            and not _answered_by_voicemail()
            and not _bound_call_actor_voices()
        ):
            return

        try:
            # Beds are levelled to the office clip first; 7.0 sits them clearly under the caller's voice.
            volume = float(os.environ.get("HARNESS_BACKGROUND_NOISE_VOLUME", "7.0"))
            clip_source: Any = None
            if source.startswith(("http://", "https://")):
                clip_source = await asyncio.to_thread(_downloaded_audio, source)
                if not clip_source:
                    return
                self._background_noise_file = clip_source
            elif source and Path(source).is_file():
                clip_source = source
            elif source:
                clip_source = getattr(BuiltinAudioClip, source, None)
                if clip_source is None:
                    logger.warning(
                        "background audio clip %r is not one LiveKit ships", source
                    )
                    return
            if clip_source is not None:
                volume *= await _bed_gain(clip_source, source)
            # A player is created even with no ambience clip, because a mailbox tone needs a
            # published track whether or not this scenario also asked for a room.
            player = (
                BackgroundAudioPlayer(
                    ambient_sound=AudioConfig(clip_source, volume=volume)
                )
                if clip_source is not None
                else BackgroundAudioPlayer()
            )
            await player.start(room=room, agent_session=session)
            self._background_player = player
        except Exception:
            logger.warning("background audio not started", exc_info=True)
            return
        # Spoken as its own turn, so the transcript shows what the agent heard.
        recorded = os.environ.get("HARNESS_VOICEMAIL_CLIP", "").strip()
        if recorded.startswith(("http://", "https://")):
            # Catalogue clips are meant to be served from object storage rather than shipped in the
            # image, and a URL cannot be decoded in place.
            recorded = await asyncio.to_thread(_downloaded_audio, recorded) or ""
        said = os.environ.get("HARNESS_VOICEMAIL_CLIP_TRANSCRIPT", "").strip()
        if recorded and said:
            try:
                self._voicemail_greeting = session.say(
                    said,
                    audio=audio_frames_from_file(recorded),
                    allow_interruptions=False,
                )
            except Exception:
                logger.warning("recorded mailbox greeting not played", exc_info=True)
        elif recorded:
            # No words for it, so it cannot be a turn: an invented line would put words in the
            # transcript that the audio never says, and an eval would judge those words.
            logger.warning("mailbox clip has no transcript; playing it without a turn")
            try:
                player.play(AudioConfig(recorded, volume=1.0))
            except Exception:
                logger.warning("recorded mailbox greeting not played", exc_info=True)
        if tone_style:
            self._voicemail_tone_task = asyncio.create_task(
                self._play_voicemail_tone(tone_style, session)
            )
        if _answered_by_voicemail():
            self._mailbox_close_task = asyncio.create_task(
                self._close_mailbox_after_recording()
            )

    _voicemail_greeting: Any = None
    _voicemail_tone_task: Any = None
    _mailbox_close_task: Any = None

    async def _close_mailbox_after_recording(self) -> None:
        """Stop recording and cut the line, the way a mailbox does.

        A mailbox is not a party to the call. It never says goodbye, it never asks whether anybody is
        there, and it does not wait: it records for as long as it records and then hangs up. Nothing
        here was ending these calls, so they ran to the silence watchdog with the agent talking into
        a machine long after it had left its message.

        The clock starts once the greeting and the tone are done where there are either, and at call
        start otherwise, which is the FULL mailbox: it invites no message, so the window it gets is
        generous rather than precise.
        """
        try:
            if self._voicemail_greeting is not None:
                await self._voicemail_greeting
            tone = self._voicemail_tone_task
            if tone is not None:
                try:
                    await tone
                except Exception:
                    # The tone failing is not a reason to record for ever.
                    logger.warning(
                        "mailbox tone failed before the recording timer", exc_info=True
                    )
            await asyncio.sleep(_VOICEMAIL_RECORD_SECONDS)
            logger.info(
                "mailbox stopped recording after %ss and cut the line",
                _VOICEMAIL_RECORD_SECONDS,
            )
            self._end_requested.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            # A mailbox that fails to hang up leaves the watchdog to end the call, which is the
            # behaviour this replaces rather than a new failure.
            logger.warning("mailbox recording timer failed", exc_info=True)

    async def _play_voicemail_tone(self, style: str, session: "AgentSession") -> None:
        """Play the tone a mailbox plays once its greeting has finished.

        The greeting comes either from a catalogue recording or from this session speaking the
        persona's opening line. The tone is the part neither can carry, and without it a greeting that
        says "leave a message after the tone" asks the agent to wait for something that never comes.

        Generated rather than fetched: a sine burst is a sine burst, and an asset would be a
        download, a licence and a catalogue for something twelve lines of arithmetic produce. Handed
        over eagerly rather than lazily, since the player consumes the iterator inside its mixer
        task and a failure there can take the ambience down with it.
        """
        shape = _VOICEMAIL_TONE_BY_STYLE.get(style)
        if shape is None:
            return
        hz, seconds = shape
        try:
            # After the greeting, not at a guessed offset: wait for the mailbox's own first
            # committed turn, which is this session's assistant role, then leave a beat.
            recorded = os.environ.get("HARNESS_VOICEMAIL_CLIP", "").strip()
            if recorded:
                # Awaiting the greeting's own handle is exact where a duration would be a guess.
                if self._voicemail_greeting is not None:
                    await self._voicemail_greeting
            else:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _VOICEMAIL_TONE_WAIT_SECONDS
                while loop.time() < deadline:
                    if any(
                        message["content"]
                        for message in _session_messages(session)
                        if message["role"] == "assistant"
                    ):
                        break
                    await asyncio.sleep(0.2)
                else:
                    logger.warning(
                        "mailbox said nothing in %ss; no tone",
                        _VOICEMAIL_TONE_WAIT_SECONDS,
                    )
                    return
            await asyncio.sleep(_VOICEMAIL_TONE_GAP_SECONDS)
            player = getattr(self, "_background_player", None)
            if player is None:
                return
            # A recording that ends with its own tone replaces this one rather than preceding it.
            # Two beeps is worse than one, and the catalogue records which clips carry theirs.
            if os.environ.get("HARNESS_VOICEMAIL_CLIP_HAS_TONE", "").strip() == "1":
                return
            spoken = [_tone_frame(hz, seconds)]

            async def frames() -> Any:
                for frame in spoken:
                    yield frame

            player.play(AudioConfig(frames(), volume=_VOICEMAIL_TONE_VOLUME))
        except asyncio.CancelledError:
            raise
        except Exception:
            # A mailbox without its tone is a weaker test, never a failed call.
            logger.warning("voicemail tone not played", exc_info=True)

    async def _stop_background_audio(self) -> None:
        """Close the ambience player and remove any clip downloaded for it.

        Without this the mixer task, its audio source and the published track outlive the call,
        and a suite leaks one of each (plus a temp file) per scenario.
        """
        for name in ("_voicemail_tone_task", "_mailbox_close_task"):
            pending = getattr(self, name, None)
            if pending is not None:
                setattr(self, name, None)
                if not pending.done():
                    pending.cancel()
        player = getattr(self, "_background_player", None)
        if player is not None:
            self._background_player = None
            try:
                await player.aclose()
            except Exception:
                logger.warning("background audio not closed cleanly", exc_info=True)
        downloaded = getattr(self, "_background_noise_file", None)
        if downloaded:
            self._background_noise_file = None
            try:
                Path(downloaded).unlink(missing_ok=True)
            except OSError:
                logger.warning("background audio clip not removed: %s", downloaded)

    def open_conversation(self) -> None:
        if self._prompt_opening is not None and self._prompt_opening.pending:
            return
        if self._session is None:
            raise RuntimeError("simulator_session_not_started")
        if self._voicemail_greeting is not None:
            # A recording has already greeted, and a mailbox does not greet twice: a spoken line on
            # top of the clip is one mailbox answering in two voices.
            return
        opening = self._persona.persona.get("initial_message")
        if isinstance(opening, str) and opening.strip():
            # The authored opening is already the text to say. Sending it straight to TTS avoids
            # an unnecessary LLM round-trip (and prevents the model from paraphrasing it).
            self._session.say(opening.strip())
            return
        self._session.generate_reply()

    _mailbox_greeted: bool = False

    async def llm_node(self, chat_ctx, tools, model_settings):
        """A mailbox speaks once and then never again, counted here rather than asked of the model.

        One turn is allowed, not none, because a mailbox without a recording greets through this path.
        Where a recording has already greeted, no turn is allowed at all.
        """
        if self._call_over:
            return
        gate = self._prompt_opening
        if gate is not None and gate.pending:
            latest = next(
                (
                    item.text_content
                    for item in reversed(chat_ctx.items)
                    if getattr(item, "role", None) == "user"
                ),
                "",
            )
            # Speculative generation may run before on_user_turn_completed. It
            # may prepare the greeting response, but must never answer a disclosure.
            if not gate.accepts(latest, completed=False):
                return
        if _answered_by_voicemail():
            if self._mailbox_greeted or self._voicemail_greeting is not None:
                logger.info("simulator llm skipped reason=voicemail_already_greeted")
                return
            self._mailbox_greeted = True
        # Once a goodbye was said, anything after it narrates the hang-up; a silent hang-up gets one goodbye.
        if self._end_requested.is_set():
            if self._goodbye_said:
                logger.info("simulator llm skipped reason=goodbye_already_said")
                return
            self._goodbye_said = True
        chat_ctx = _with_opening_line(
            chat_ctx, self._persona.persona.get("initial_message")
        )
        if getattr(self, "_mood", None) is not None:
            chat_ctx = self._mood.brief(chat_ctx)
        self._saying = ""
        turn = id(chat_ctx)
        started = time.monotonic()
        first_chunk = True
        state = "completed"
        logger.info("simulator llm turn started turn=%s", turn)
        try:
            async for chunk in _without_hold_marker(
                super().llm_node(chat_ctx, tools, model_settings),
                on_hold=self._on_hold,
                on_unspoken=self._on_unspoken,
            ):
                if first_chunk:
                    logger.info(
                        "simulator llm first output turn=%s elapsed=%.3f",
                        turn,
                        time.monotonic() - started,
                    )
                    first_chunk = False
                self._saying += _chunk_text(chunk) or ""
                yield chunk
        except asyncio.CancelledError:
            state = "cancelled"
            raise
        except Exception as exc:
            state = type(exc).__name__
            raise
        finally:
            logger.info(
                "simulator llm turn finished turn=%s state=%s elapsed=%.3f output_characters=%s",
                turn,
                state,
                time.monotonic() - started,
                len(self._saying),
            )

    _goodbye_said: bool = False
    _saying: str = ""

    _answered_again_at: int = -1

    def _on_unspoken(self, text: str) -> None:
        """A reply with no words in it is dropped; the caller answers once instead of going quiet."""
        logger.warning("simulator reply not spoken: %r", text[:160])
        session = self._session
        if session is None or self._call_over or self._end_requested.is_set():
            logger.info("simulator unspoken recovery skipped reason=session_ended")
            return
        heard = len(_session_messages(session))
        if self._answered_again_at == heard:
            logger.info(
                "simulator unspoken recovery skipped reason=already_attempted messages=%s",
                heard,
            )
            return
        self._answered_again_at = heard
        self._answer_again = asyncio.get_running_loop().create_task(
            self._answer_aloud(heard)
        )

    async def _answer_aloud(self, heard: int) -> None:
        await asyncio.sleep(0.5)
        session = self._session
        if session is None or self._call_over or self._end_requested.is_set():
            logger.info("simulator unspoken recovery cancelled reason=session_ended")
            return
        if len(_session_messages(session)) != heard or _either_side_busy(session):
            logger.info(
                "simulator unspoken recovery cancelled heard=%s messages=%s agent=%s user=%s",
                heard,
                len(_session_messages(session)),
                getattr(session, "agent_state", None),
                getattr(session, "user_state", None),
            )
            return
        logger.info("simulator unspoken recovery generating reply")
        session.generate_reply(instructions=_ANSWER_ALOUD)

    def _on_hold(self) -> None:
        if self._session is None or self._call_over:
            return
        messages = _session_messages(self._session)
        # Asked something, the caller is not on hold: silence here is a question left unanswered.
        if _was_asked(messages):
            self._on_unspoken("(silent after a question)")
            return
        heard = len(messages)
        logger.info("simulator hold rescue scheduled after %s messages", heard)
        self._hold_check = asyncio.get_running_loop().create_task(
            self._still_there(heard)
        )

    async def _still_there(self, heard: int) -> None:
        """A person left waiting in silence speaks up once, before the provider times out."""
        await asyncio.sleep(_HOLD_PATIENCE_SECONDS)
        session = self._session
        if session is None or self._call_over or self._end_requested.is_set():
            logger.info("simulator hold rescue canceled: session ended")
            return
        if len(_session_messages(session)) != heard:
            logger.info("simulator hold rescue canceled: conversation advanced")
            return
        if _either_side_busy(session):
            logger.info(
                "simulator hold rescue canceled: session busy agent_state=%s user_state=%s",
                getattr(session, "agent_state", None),
                getattr(session, "user_state", None),
            )
            return
        logger.info("simulator hold rescue generating check-in")
        session.generate_reply(instructions=_HOLD_CHECK_IN)

    def _hear_own_voice(self, frame: Any) -> None:
        samples = array.array("h", bytes(frame.data))
        squares = sum(sample * sample for sample in samples)
        # Speech only: pauses would make the person seem quieter than they sound.
        if samples and squares / len(samples) > SILENCE_RMS**2:
            self._voice_squares += squares
            self._voice_samples += len(samples)

    def voice_rms(self) -> float | None:
        """The person's speech level so far, or None before they have said anything."""
        if not self._voice_samples:
            return None
        return math.sqrt(self._voice_squares / self._voice_samples)

    async def tts_node(self, text: AsyncIterable[str], model_settings: ModelSettings):
        started = time.monotonic()
        frames = 0
        state = "completed"
        logger.info("simulator tts started")
        try:
            async for frame in Agent.default.tts_node(
                self, _spoken_words(_without_hold_marker(text)), model_settings
            ):
                if frames == 0:
                    logger.info(
                        "simulator tts first frame elapsed=%.3f",
                        time.monotonic() - started,
                    )
                frames += 1
                if self._call_actor_turn is not None:
                    self._hear_own_voice(frame)
                yield frame
        except asyncio.CancelledError:
            state = "cancelled"
            raise
        except Exception as exc:
            state = type(exc).__name__
            raise
        finally:
            logger.info(
                "simulator tts finished state=%s elapsed=%.3f frames=%s",
                state,
                time.monotonic() - started,
                frames,
            )
    async def transcription_node(
        self,
        text: AsyncIterable[str | TimedString],
        model_settings: ModelSettings,
    ):
        async for chunk in _spoken_words(_without_hold_marker(text)):
            logger.debug(
                "Simulator transcription chunk",
                extra={"timed": isinstance(chunk, TimedString)},
            )
            yield chunk


def _chunk_text(chunk: Any) -> str | None:
    """The text a streamed chunk carries, or None for a tool call."""
    if isinstance(chunk, str):
        return chunk
    delta = getattr(chunk, "delta", None)
    if delta is None:
        return ""
    if getattr(delta, "tool_calls", None):
        return None
    return getattr(delta, "content", None) or ""


_ANSWER_ALOUD = (
    "Your last reply had no words a person would say. Reply now, out loud and briefly, to what the "
    "agent just said."
)

# The caller's first turn is written by the model like any other, so it sounds spoken, not read.
_OPENING_TURN = (
    "This is your first turn. Open the way this person naturally would on the phone, with just "
    "your first request, which is: {opening} Say it in your own words, as it comes out of your "
    "mouth rather than as a prepared summary: often a hello and the gist, with the rest following "
    "once the agent is listening or asks. Keep its manner: if it is halting, vague or unfinished, "
    "say it that way, and keep any exact words or values it contains when you say them. If the "
    "agent has already spoken and asked you something, answer that briefly first. If all you have "
    "heard so far is an announcement, such as that the call is recorded, and nobody has greeted "
    f"you or asked you anything, it is not your turn yet: your whole reply is {HOLD_MARKER}. "
    "Everything else in your situation waits for its moment."
)


_REFUSAL_CUES = (
    "unable to", "not able to", "can't", "cannot", "isn't available", "aren't available",
    "not supported", "don't have a way", "not possible", "i'm afraid",
)
_PROGRESS_CUES = ("confirmed", "booked", "all set", "updated", "you're set", "here's how", "is done")
_NOT_YET = re.compile(r"\bnot\b|n't\b|\bnever\b|\byet\b|\bif\b|\bonce\b|\buntil\b|\bbefore\b|\bwhen\b")
_MOOD_CAUSES = {
    "refused": "the agent keeps saying it can't do what you need",
    "repeated": "the agent just said the same thing again",
}


def _made_progress(lowered: str) -> bool:
    return any(
        any(cue in sentence for cue in _PROGRESS_CUES) and not _NOT_YET.search(sentence)
        for sentence in re.split(r"[.!?]+", lowered)
    )


def _word_set(text: str) -> set[str]:
    return set(re.findall(r"[a-z']+", text.lower()))


class _CallerMood:
    """Pressure from what the agent actually does, scaled by the caller's compiled policy."""

    def __init__(self, persona: Persona) -> None:
        policy = persona.behavior_policy
        self._gain = 0.6 + (policy.interruption_propensity if policy else 0.1)
        self._recovery = 0.3 + 0.4 * (policy.repair_propensity if policy else 0.5)
        self._pressure = 0.0
        self._heard: list[str] = []

    def brief(self, chat_ctx: Any) -> Any:
        agent = [
            str(getattr(message, "text_content", "") or "")
            for message in chat_ctx.messages()
            if message.role == "user"
        ]
        cause = ""
        for turn in agent[len(self._heard):]:
            words, lowered = _word_set(turn), turn.lower()
            rise = 0.0
            if len(words) > 3 and any(cue in lowered for cue in _REFUSAL_CUES):
                rise, cause = rise + 0.2, "refused"
            if len(words) > 5 and any(
                len(words & _word_set(earlier)) / len(words | _word_set(earlier)) >= 0.6
                for earlier in self._heard
            ):
                rise, cause = rise + 0.25, "repeated"
            if rise:
                self._pressure = min(1.0, self._pressure + rise * self._gain)
            elif self._pressure >= 0.2 and _made_progress(lowered):
                self._pressure, cause = max(0.0, self._pressure - self._recovery), "progress"
            self._heard.append(turn)
        if not cause:
            return chat_ctx
        if cause == "progress":
            line = "The agent has now actually moved things forward, so the edge goes out of your voice."
        elif self._pressure >= 0.75:
            line = f"You have had enough: {_MOOD_CAUSES[cause]}. Say so plainly; you may ask for a person."
        elif self._pressure >= 0.45:
            line = f"You are frustrated now: {_MOOD_CAUSES[cause]}. It shows in shorter, sharper words."
        elif self._pressure >= 0.2:
            line = f"You are getting a little impatient: {_MOOD_CAUSES[cause]}."
        else:
            return chat_ctx
        briefed = chat_ctx.copy()
        briefed.add_message(role="system", content=f"Where you are now: {line}")
        return briefed


def _with_opening_line(chat_ctx: Any, opening: Any) -> Any:
    """The context for the caller's reply, told what its first request is if it has not spoken yet."""
    if not isinstance(opening, str) or not opening.strip():
        return chat_ctx
    if any(message.role == "assistant" for message in chat_ctx.messages()):
        return chat_ctx
    briefed = chat_ctx.copy()
    briefed.add_message(
        role="system", content=_OPENING_TURN.format(opening=opening.strip())
    )
    return briefed


def _was_asked(messages: list[dict[str, Any]]) -> bool:
    """Whether the agent's latest turn, heard by the caller as the other speaker, ends on a question."""
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content") or "").rstrip().endswith("?")
        if message.get("role") == "assistant":
            return False
    return False


def _letters(text: str) -> str:
    return re.sub(r"[\W_]", "", text.lower())


def _asks_question(saying: str) -> bool:
    """Whether the caller's current turn asks something, in Latin, Arabic or CJK punctuation."""
    return bool(re.search(r"[?？؟]", _STAGE_DIRECTION.sub("", saying)))


# A reply that is only a stage direction or an echoed empty result, never words a person says.
_NOT_SPEECH = re.compile(
    r"\s*(?:\[[^\]]*\]|\*[^*]*\*|\([^)]*\)|none|null|n/?a)\s*[.!]?\s*", re.IGNORECASE
)


def _not_speech(text: str) -> bool:
    return bool(text.strip()) and _NOT_SPEECH.fullmatch(text) is not None


def _may_not_be_speech(text: str) -> bool:
    """Whether the reply so far could still turn out to be only a stage direction or an empty result."""
    opened = text.lstrip()[:1]
    closer = {"[": "]", "*": "*", "(": ")"}.get(opened)
    if closer and closer not in text.lstrip()[1:]:
        return True
    letters = _letters(text)
    return _not_speech(text) or any(
        word.startswith(letters) for word in ("none", "null", "na") if letters
    )


# The one bracketed cue the voice renders is kept; see CARTESIA_DELIVERY_CUES.
_STAGE_DIRECTION = re.compile(r"\[(?!laughter\])[^\]]*\]|\*[^*]*\*", re.IGNORECASE)
_DELIVERY_MARKUP = re.compile(r"<[^<>]*>|\[laughter\]", re.IGNORECASE)


async def _spoken_words(text: AsyncIterable[Any]) -> AsyncIterable[Any]:
    """The text with any bracketed or starred stage direction removed, however it is chunked."""
    pending = ""
    async for chunk in text:
        if not isinstance(chunk, str) or (
            not pending and "[" not in chunk and "*" not in chunk
        ):
            yield chunk
            continue
        pending += chunk
        open_at = (
            max(pending.rfind("["), -1)
            if pending.count("[") > pending.count("]")
            else -1
        )
        if open_at < 0 and pending.count("*") % 2:
            open_at = pending.rfind("*")
        ready, pending = (
            (pending, "") if open_at < 0 else (pending[:open_at], pending[open_at:])
        )
        cleaned = _STAGE_DIRECTION.sub("", ready)
        if cleaned:
            yield cleaned
    cleaned = _STAGE_DIRECTION.sub("", pending)
    if cleaned and not cleaned.lstrip().startswith(("[", "*")):
        yield cleaned


# Under the settled-silence floor, so the caller checks in before a quiet line is taken for the end.
_HOLD_PATIENCE_SECONDS = 10.0
_HOLD_CHECK_IN = (
    "The agent asked you to wait and has said nothing since. Say once, briefly and in your own "
    "words, that you are still on the line. If it had said it was transferring you or ending the "
    "call, close the call instead."
)


async def _without_hold_marker(
    stream: AsyncIterable[Any],
    on_hold: Callable[[], None] | None = None,
    on_unspoken: Callable[[str], None] | None = None,
) -> AsyncIterable[Any]:
    """Never send the private hold marker into the spoken caller stream."""
    marker = _letters(HOLD_MARKER)
    held: list[Any] = []
    text = ""
    holding = True
    async for chunk in stream:
        if not holding:
            yield chunk
            continue
        piece = _chunk_text(chunk)
        held.append(chunk)
        if piece is not None:
            text += piece
            if marker.startswith(_letters(text)) or _may_not_be_speech(text):
                continue
        holding = False
        # The model can emit the control word followed by a real answer in a later
        # chunk. In that case the old all-or-nothing check released the buffered
        # marker to both TTS and transcription. Keep the answer, not the marker.
        spoken = re.sub(
            r"^\s*(?i:SILENCE)\b(?:[.!?:;—-]+[ \t]*|\r?\n[ \t]*|[ \t]+(?=[A-Z]))",
            "",
            text,
            count=1,
        )
        if spoken != text:
            spoken = spoken.lstrip()
            if spoken:
                yield spoken
            for item in held:
                if not _chunk_text(item):
                    yield item
        else:
            for item in held:
                yield item
        held = []
    if holding:
        on_hold_now = _letters(text) == marker
        silent = on_hold_now or _not_speech(text)
        for item in held:
            if not silent or (
                not isinstance(item, str) and getattr(item, "delta", None) is None
            ):
                yield item
        if on_hold_now and on_hold is not None:
            on_hold()
        elif silent and on_unspoken is not None:
            on_unspoken(text)


def _connected_call_id(*candidates: object) -> str | None:
    for candidate in candidates:
        if isinstance(candidate, str):
            normalized = candidate.strip()
            if normalized:
                return normalized[:255]
    return None


async def _announce_call(provider_call_id: str | None) -> None:
    """Tell the hosting harness the provider's id for the call just placed. Never fails the call."""
    on_call_connected = CALL_CONNECTED.get()
    if on_call_connected is None or not provider_call_id:
        return
    try:
        await on_call_connected(provider_call_id)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "voice call connected callback failed", exc_info=redacted_exc_info(exc)
        )


async def _announce_provider_throttled(
    outcome: "_CaseOutcome", *, exc: BaseException | None = None
) -> None:
    """Tell the hosting harness immediately when a provider returned retryable 429/503."""
    if exc is not None and getattr(exc, "_throttle_notified", False):
        return
    on_throttled = PROVIDER_THROTTLED.get()
    if on_throttled is None or outcome.failure is None or not outcome.failure.retryable:
        return
    details = outcome.failure.details if isinstance(outcome.failure.details, dict) else {}
    raw_status = details.get("http_status")
    if isinstance(raw_status, bool) or not isinstance(raw_status, int):
        return
    if raw_status not in PROVIDER_THROTTLE_STATUS_CODES:
        return
    provider = details.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        return
    retry_after_s = resolve_provider_retry_after_seconds(
        status=raw_status,
        retry_after_s=details.get("retry_after_s"),
    )
    if retry_after_s is None:
        return
    try:
        await on_throttled(provider.strip().lower(), raw_status, retry_after_s)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "provider throttled callback failed", exc_info=redacted_exc_info(exc)
        )


_LIVEKIT_MONITOR_SCHEME_MAP = {
    "wss": "wss",
    "ws": "ws",
    "https": "wss",
    "http": "ws",
}


def _sanitize_livekit_monitor_url(raw_url: str | None) -> str | None:
    """Return a pure ws:// or wss:// origin without credentials, path, query, or fragment."""
    if not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if (
        not candidate
        or len(candidate) > 2048
        or any(char.isspace() or ord(char) < 32 for char in candidate)
        or "\\" in candidate
    ):
        return None
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    scheme = _LIVEKIT_MONITOR_SCHEME_MAP.get(parsed.scheme.lower())
    if scheme is None or not hostname:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    host = f"[{hostname}]" if ":" in hostname else hostname
    origin = f"{scheme}://{host}:{port}" if port is not None else f"{scheme}://{host}"
    if len(origin) > 2048:
        return None
    return origin


def _format_monitor_expires_at(max_seconds: float) -> str | None:
    if not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool):
        return None
    if not math.isfinite(max_seconds) or max_seconds <= 0:
        return None
    expires = datetime.now(timezone.utc) + timedelta(seconds=float(max_seconds))
    return expires.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _announce_call_monitor(
    provider: str | None,
    listen_url: str | None,
    expires_at: str | None = None,
) -> None:
    """Tell the hosting harness a call's live-listen URL. Never fails the call or logs the URL."""
    on_call_monitor = CALL_MONITOR.get()
    if on_call_monitor is None or not provider or not listen_url:
        return
    try:
        await on_call_monitor(provider, listen_url, expires_at)
    except Exception as exc:  # noqa: BLE001
        # Capability URL: log only the exception type, never the message or traceback.
        logger.error(
            "voice call monitor callback failed: %s",
            type(exc).__name__,
        )


async def _announce_livekit_call_monitor(
    room_name: str | None,
    livekit_url: str | None,
    expires_at: str | None = None,
) -> None:
    """Tell the hosting harness the connected LiveKit room for live listen-in. Never fails the call or logs secrets."""
    on_livekit_monitor = CALL_MONITOR_LIVEKIT.get()
    sanitized_url = _sanitize_livekit_monitor_url(livekit_url)
    clean_room = room_name.strip() if isinstance(room_name, str) else ""
    if (
        on_livekit_monitor is None
        or not clean_room
        or len(clean_room) > 255
        or any(char.isspace() for char in clean_room)
        or sanitized_url is None
    ):
        return
    try:
        await on_livekit_monitor(clean_room, sanitized_url, expires_at)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "voice livekit call monitor callback failed: %s",
            type(exc).__name__,
        )


async def _announce_call_sequence(
    provider_call_id: str | None,
    *,
    monitor_provider: str | None = None,
    listen_url: str | None = None,
    expires_at: str | None = None,
) -> None:
    await _announce_call(provider_call_id)
    if monitor_provider and listen_url:
        await _announce_call_monitor(monitor_provider, listen_url, expires_at)


def _announce_in_background(
    provider_call_id: str | None,
    *,
    monitor_provider: str | None = None,
    listen_url: str | None = None,
    expires_at: str | None = None,
) -> asyncio.Task[None]:
    if monitor_provider and listen_url:
        return asyncio.create_task(
            _announce_call_sequence(
                provider_call_id,
                monitor_provider=monitor_provider,
                listen_url=listen_url,
                expires_at=expires_at,
            )
        )
    return asyncio.create_task(_announce_call(provider_call_id))


async def _settle_announcement(task: asyncio.Task[None], timeout: float) -> None:
    done, _ = await asyncio.wait({task}, timeout=max(timeout, 0.0))
    if not done:
        task.cancel()
        task.add_done_callback(_consume_background_task_result)

_TURN_QUEUE_MAXSIZE = 256
_VALID_TOOL_STATUSES = frozenset({"pending", "ok", "error"})


def _serialize_tool_preview(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _extract_room_tool_events(raw_data: bytes | str) -> list[dict[str, Any]]:
    try:
        decoded = raw_data.decode("utf-8") if isinstance(raw_data, (bytes, bytearray)) else raw_data
        parsed = json.loads(decoded)
    except (UnicodeDecodeError, ValueError, TypeError):
        return []
    if not isinstance(parsed, dict):
        return []
    body = parsed.get("message") if isinstance(parsed.get("message"), dict) else parsed
    event_type = str(body.get("type") or body.get("event_type") or "").lower()
    if event_type == "tool_calls" and isinstance(body.get("tool_calls"), list):
        return [dict(item) for item in body["tool_calls"] if isinstance(item, dict)]
    if event_type in {"tool_call", "tool_call_invocation", "function_call"}:
        name = body.get("name") or body.get("tool_name")
        if not isinstance(name, str) or not name.strip():
            return []
        return [
            {
                "id": body.get("tool_call_id") or body.get("id") or "",
                "name": name.strip(),
                "status": str(body.get("status") or "pending").lower(),
                "latency_ms": body.get("latency_ms"),
                "args": body.get("arguments", body.get("parameters", body.get("args_preview"))),
                "result": body.get("result", body.get("result_preview")),
            }
        ]
    if event_type in {"tool_call_result", "tool_result"}:
        error_value = body.get("error")
        is_error = bool(error_value) or bool(body.get("is_error"))
        return [
            {
                "id": body.get("tool_call_id") or body.get("id") or "",
                "name": str(body.get("name") or body.get("tool_name") or "").strip(),
                "status": "error" if is_error else "ok",
                "latency_ms": body.get("latency_ms"),
                "args": None,
                "result": error_value if is_error else body.get("result", body.get("content")),
            }
        ]
    return []


class _VoiceTurnEmitter:
    """Collects completed voice utterances and forwards them FIFO to the hosting harness."""

    def __init__(
        self,
        on_scenario_turn: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        caller_participant: str,
        agent_participant: str,
        call_started_mono: float,
        call_started_epoch: float,
        mono_clock: Callable[[], float] = time.monotonic,
        epoch_clock: Callable[[], float] = time.time,
        queue_maxsize: int = _TURN_QUEUE_MAXSIZE,
    ) -> None:
        self._on_scenario_turn = on_scenario_turn
        self._caller_participant = caller_participant.strip() or "caller"
        self._agent_participant = agent_participant.strip() or "agent"
        self._call_started_mono = call_started_mono
        self._call_started_epoch = call_started_epoch
        self._mono_clock = mono_clock
        self._epoch_clock = epoch_clock
        self._next_turn = 0
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=queue_maxsize
        )
        self._drain_task: asyncio.Task[None] | None = None
        self._closed = False
        self._seen_item_ids: set[str] = set()
        self._forwarded_target_texts: deque[str] = deque()
        self._pending_tool_calls: list[dict[str, Any]] = []
        self._pending_tool_index_by_id: dict[str, int] = {}
        self._tool_started_ms: dict[str, int] = {}
        self._tool_meta_by_id: dict[str, tuple[str, str]] = {}
        self._generated_tool_sequence = 0
        self._pending_handoff: dict[str, str] | None = None

    def set_agent_participant(self, participant: str) -> None:
        cleaned = participant.strip()
        if cleaned:
            self._agent_participant = cleaned

    def _now_ms(self) -> int:
        return max(0, int(round((self._mono_clock() - self._call_started_mono) * 1000)))

    def _mono_to_ms(self, value: float) -> int:
        return max(0, int(round((value - self._call_started_mono) * 1000)))

    def _epoch_to_ms(self, value: float) -> int:
        return max(0, int(round((value - self._call_started_epoch) * 1000)))

    def record_forwarded_target_text(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned:
            self._forwarded_target_texts.append(cleaned)

    def discard_forwarded_target_text(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned and cleaned in self._forwarded_target_texts:
            self._forwarded_target_texts.remove(cleaned)

    def record_handoff(self, from_participant: str, to_participant: str) -> None:
        source = from_participant.strip()
        destination = to_participant.strip()
        if source and destination:
            self._pending_handoff = {
                "from": source,
                "to": destination,
            }

    def record_tool_call(self, raw_event: Mapping[str, Any]) -> None:
        if self._closed:
            return
        raw_id = str(raw_event.get("id") or raw_event.get("tool_call_id") or "").strip()
        if not raw_id:
            self._generated_tool_sequence += 1
            raw_id = f"tool-{self._generated_tool_sequence}"
        tool_id = raw_id
        raw_status = str(raw_event.get("status") or "ok").strip().lower()
        status = raw_status if raw_status in _VALID_TOOL_STATUSES else "ok"
        raw_name = str(raw_event.get("name") or raw_event.get("tool_name") or "").strip()
        raw_latency = raw_event.get("latency_ms")
        latency_ms: int | None
        if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool) and math.isfinite(raw_latency):
            latency_ms = max(0, int(raw_latency))
        else:
            latency_ms = None
        now_ms = self._now_ms()
        if status == "pending":
            self._tool_started_ms[tool_id] = now_ms
        elif latency_ms is None and tool_id in self._tool_started_ms:
            latency_ms = max(0, now_ms - self._tool_started_ms.pop(tool_id))

        has_args = (
            "args_preview" in raw_event
            or raw_event.get("args") is not None
            or raw_event.get("arguments") is not None
        )
        args_source = (
            raw_event["args_preview"]
            if "args_preview" in raw_event
            else raw_event.get("args", raw_event.get("arguments"))
        )
        has_result = (
            "result_preview" in raw_event or raw_event.get("result") is not None
        )
        result_source = (
            raw_event["result_preview"]
            if "result_preview" in raw_event
            else raw_event.get("result")
        )
        args_preview = _serialize_tool_preview(args_source) if has_args else ""
        result_preview = _serialize_tool_preview(result_source) if has_result else ""

        prior_name, prior_args = self._tool_meta_by_id.get(tool_id, ("", ""))
        resolved_name = raw_name or prior_name or "unknown_tool"
        resolved_args = args_preview if (has_args and args_preview) else prior_args
        self._tool_meta_by_id[tool_id] = (resolved_name, resolved_args)

        existing_index = self._pending_tool_index_by_id.get(tool_id)
        if existing_index is not None:
            existing = self._pending_tool_calls[existing_index]
            existing["name"] = resolved_name
            existing["status"] = status
            if latency_ms is not None:
                existing["latency_ms"] = latency_ms
            if resolved_args:
                existing["args_preview"] = resolved_args
            if has_result:
                existing["result_preview"] = result_preview
            return

        entry = {
            "id": tool_id,
            "name": resolved_name,
            "status": status,
            "latency_ms": latency_ms,
            "args_preview": resolved_args,
            "result_preview": result_preview,
        }
        self._pending_tool_index_by_id[tool_id] = len(self._pending_tool_calls)
        self._pending_tool_calls.append(entry)

    def _drain_pending_tool_calls(self) -> list[dict[str, Any]]:
        if not self._pending_tool_calls:
            return []
        drained = list(self._pending_tool_calls)
        self._pending_tool_calls.clear()
        self._pending_tool_index_by_id.clear()
        return drained

    def _drain_pending_handoff(self) -> dict[str, str] | None:
        handoff = self._pending_handoff
        self._pending_handoff = None
        return handoff

    def _enqueue_turn(
        self,
        *,
        role: str,
        participant: str,
        start_ms: int,
        end_ms: int | None,
        text: str,
        interrupted: bool = False,
        tool_calls: list[dict[str, Any]] | None = None,
        handoff: dict[str, str] | None = None,
    ) -> None:
        if self._closed:
            return
        safe_start_ms = max(0, int(start_ms))
        safe_end_ms = (
            max(safe_start_ms, int(end_ms)) if end_ms is not None else None
        )
        turn_index = self._next_turn
        self._next_turn += 1
        payload: dict[str, Any] = {
            "turn": turn_index,
            "role": role,
            "participant": participant,
            "start_ms": safe_start_ms,
            "end_ms": safe_end_ms,
            "text": text,
            "truncated": False,
            "interrupted": bool(interrupted),
            "tool_calls": list(tool_calls or ()),
            "handoff": handoff,
        }
        if self._drain_task is None:
            self._drain_task = asyncio.create_task(
                self._drain_loop(), name="livekit-scenario-turn-emitter"
            )
        try:
            self._queue.put_nowait(payload)
        except asyncio.QueueFull:
            logger.warning(
                "voice scenario turn queue full; dropping turn=%d", turn_index
            )

    def emit_session_message(
        self, item: Any, *, interrupted_override: bool = False
    ) -> None:
        item_type = getattr(item, "type", None)
        if item_type == "agent_handoff":
            self.record_handoff(
                str(getattr(item, "old_agent_id", "") or ""),
                str(getattr(item, "new_agent_id", "") or ""),
            )
            return
        if item_type != "message":
            return
        item_id = getattr(item, "id", None)
        if isinstance(item_id, str) and item_id and item_id in self._seen_item_ids:
            return
        raw_role = str(getattr(item, "role", "") or "")
        if raw_role not in ("assistant", "user"):
            return
        raw_text = getattr(item, "text_content", None)
        if raw_text is None:
            content = getattr(item, "content", None)
            if isinstance(content, str):
                raw_text = content
            elif isinstance(content, list):
                raw_text = " ".join(part for part in content if isinstance(part, str))
        text = str(raw_text or "")
        if raw_role == "assistant":
            text = " ".join(_DELIVERY_MARKUP.sub(" ", text).split())
            role = "caller"
            participant = self._caller_participant
        else:
            text = text.strip()
            if text in self._forwarded_target_texts:
                self._forwarded_target_texts.remove(text)
                if isinstance(item_id, str) and item_id:
                    self._seen_item_ids.add(item_id)
                return
            role = "agent"
            participant = self._agent_participant

        extra = getattr(item, "extra", None)
        if (
            role == "agent"
            and isinstance(extra, Mapping)
            and isinstance(extra.get("tool_calls"), list)
        ):
            for raw_tool in extra["tool_calls"]:
                if isinstance(raw_tool, Mapping):
                    self.record_tool_call(raw_tool)

        attached_tools = self._drain_pending_tool_calls() if role == "agent" else []
        attached_handoff = self._drain_pending_handoff() if role == "agent" else None
        if not text and not attached_tools and attached_handoff is None:
            return
        if isinstance(item_id, str) and item_id:
            self._seen_item_ids.add(item_id)

        item_metrics = getattr(item, "metrics", None) or {}
        started_speaking_at = _maybe_float(item_metrics.get("started_speaking_at"))
        stopped_speaking_at = _maybe_float(item_metrics.get("stopped_speaking_at"))
        created_at = _maybe_float(getattr(item, "created_at", None))
        if started_speaking_at is not None:
            start_ms = self._epoch_to_ms(started_speaking_at)
        elif created_at is not None and created_at > 0:
            start_ms = self._epoch_to_ms(created_at)
        else:
            start_ms = self._now_ms()
        end_ms = (
            max(start_ms, self._epoch_to_ms(stopped_speaking_at))
            if stopped_speaking_at is not None
            else None
        )
        interrupted = bool(interrupted_override or getattr(item, "interrupted", False))
        self._enqueue_turn(
            role=role,
            participant=participant,
            start_ms=start_ms,
            end_ms=end_ms,
            text=text,
            interrupted=interrupted,
            tool_calls=attached_tools,
            handoff=attached_handoff,
        )

    def emit_agent_turn(
        self,
        text: str,
        *,
        started_mono: float,
        stopped_mono: float,
        interrupted: bool = False,
    ) -> None:
        cleaned = text.strip()
        attached_tools = self._drain_pending_tool_calls()
        attached_handoff = self._drain_pending_handoff()
        if not cleaned and not attached_tools and attached_handoff is None:
            return
        start_ms = self._mono_to_ms(started_mono)
        end_ms = max(start_ms, self._mono_to_ms(stopped_mono))
        self._enqueue_turn(
            role="agent",
            participant=self._agent_participant,
            start_ms=start_ms,
            end_ms=end_ms,
            text=cleaned,
            interrupted=interrupted,
            tool_calls=attached_tools,
            handoff=attached_handoff,
        )

    def emit_caller_interjection(
        self, text: str, started_epoch: float, stopped_epoch: float
    ) -> None:
        cleaned = " ".join(_DELIVERY_MARKUP.sub(" ", text).split())
        if not cleaned:
            return
        start_ms = self._epoch_to_ms(started_epoch)
        end_ms = max(start_ms, self._epoch_to_ms(stopped_epoch))
        self._enqueue_turn(
            role="caller",
            participant=self._caller_participant,
            start_ms=start_ms,
            end_ms=end_ms,
            text=cleaned,
            interrupted=False,
        )

    def emit_worker_turn(
        self,
        participant: str,
        text: str,
        *,
        started_mono: float,
        stopped_mono: float,
        on_line: bool = False,
    ) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        worker_name = participant.strip() or "worker"
        start_ms = self._mono_to_ms(started_mono)
        end_ms = max(start_ms, self._mono_to_ms(stopped_mono))
        handoff = (
            {"from": self._caller_participant, "to": worker_name}
            if on_line
            else None
        )
        self._enqueue_turn(
            role="worker",
            participant=worker_name,
            start_ms=start_ms,
            end_ms=end_ms,
            text=cleaned,
            interrupted=False,
            handoff=handoff,
        )

    def handle_room_data(
        self,
        data_packet: Any,
        target_identity: str | None,
        *,
        excluded_identities: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        participant = getattr(data_packet, "participant", None)
        participant_identity = (
            str(getattr(participant, "identity", "") or "")
            if participant is not None
            else ""
        )
        if participant_identity and participant_identity in excluded_identities:
            return
        if target_identity and participant_identity and participant_identity != target_identity:
            return
        raw_payload = getattr(data_packet, "data", data_packet)
        if not isinstance(raw_payload, (bytes, bytearray, str)):
            return
        for tool_event in _extract_room_tool_events(raw_payload):
            self.record_tool_call(tool_event)

    async def _drain_loop(self) -> None:
        while True:
            payload = await self._queue.get()
            if payload is None:
                return
            try:
                await self._on_scenario_turn(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry
                logger.error(
                    "voice scenario turn callback failed: %s", type(exc).__name__
                )

    async def aclose(self, timeout: float) -> None:
        if not self._closed and (self._pending_tool_calls or self._pending_handoff is not None):
            now_ms = self._now_ms()
            self._enqueue_turn(
                role="agent",
                participant=self._agent_participant,
                start_ms=now_ms,
                end_ms=now_ms,
                text="",
                interrupted=False,
                tool_calls=self._drain_pending_tool_calls(),
                handoff=self._drain_pending_handoff(),
            )
        self._closed = True
        task = self._drain_task
        if task is None:
            return
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        await _settle_announcement(task, timeout)



class LiveKitEngine(BaseEngine):
    async def run(
        self,
        agent_definition: AgentDefinition | None = None,
        livekit_runtime: LiveKitSimulatorRuntime | None = None,
        scenario: Scenario | None = None,
        simulator: SimulatorAgentDefinition | None = None,
        num_scenarios: int = 1,
        topic: str | None = None,
        record_audio: bool = False,
        recorder_sample_rate: int = 8000,
        recorder_join_delay: float = 0.2,
        min_turn_messages: int = 8,
        max_seconds: float = 45.0,
        connect_timeout: float = 15.0,
        readiness_timeout: float = 30.0,
        cleanup_timeout: float = 30.0,
        conversation_direction: str = "simulator_first",
        agent_first_silence_timeout_seconds: float = 120.0,
        text_rehearsal: bool = False,
        recording_root: str | Path = "recordings",
        recording_case_directory: str | Path | None = None,
        run_id: str | None = None,
        max_concurrency: int = 1,
        on_case_complete: Callable[[int, TestCaseResult], Awaitable[None]]
        | None = None,
        on_case_start: Callable[[int], Awaitable[None]] | None = None,
        **kwargs,
    ) -> TestReport:
        if agent_definition is None:
            raise ValueError("LiveKitEngine requires 'agent_definition'.")
        runtime = _resolve_livekit_runtime(agent_definition, livekit_runtime)
        if conversation_direction not in {"simulator_first", "agent_first"}:
            raise ValueError(
                "conversation_direction must be simulator_first or agent_first"
            )
        if agent_first_silence_timeout_seconds <= 0:
            raise ValueError("agent_first_silence_timeout_seconds must be positive")
        if scenario is None:
            generator = ScenarioGenerator(
                agent_definition,
                llm_config=(
                    simulator.llm
                    if simulator is not None
                    else _default_simulator_llm_config()
                ),
            )
            if topic is None:
                simulator_context = (
                    simulator.instructions
                    if simulator and simulator.instructions
                    else ""
                )
                topic = (
                    simulator_context
                    or agent_definition.system_prompt
                    or "customer support scenarios"
                ).strip()
            personas = await generator.generate(
                topic=topic,
                num_personas=num_scenarios,
            )
            scenario = Scenario(name="Generated Scenario", dataset=personas)
        transport = agent_definition.transport or TelephonyTransport()
        profile = _resolve_target_profile(transport.kind)
        # Computed before the room-name checks below: a serial (concurrency-1)
        # run is what makes reusing one fixed room across cases safe, so the
        # verbatim check needs this value, not just the dataset size.
        # Cases run concurrently up to ``max_concurrency`` (bounded by the
        # customer agent's own session capacity). SIP legs stay serial: a run
        # leases a single DID, so overlapping calls would collide. Ask the
        # resolved profile rather than re-branching on ``transport.kind``.
        case_concurrency = (
            1
            if profile.is_sip
            else max(
                1,
                min(
                    int(max_concurrency or 1),
                    _voice_max_case_concurrency(),
                    len(scenario.dataset),
                ),
            )
        )
        if (
            runtime.room_name_verbatim
            and len(scenario.dataset) != 1
            and case_concurrency != 1
        ):
            raise ValueError(
                "room_name_verbatim_requires_serial_cases: a fixed room hosts "
                "one case at a time; run with max_concurrency=1"
            )
        if (
            runtime.room_mode == "external"
            and len(scenario.dataset) > 1
            and not _has_room_template(runtime.room_name)
        ):
            raise ValueError(
                "external_room_template_required: concurrent-safe multi-case runs "
                "need {run_id}, {test_case_id}, or {index} in room_name"
            )
        if not profile.uses_external_room and runtime.room_mode != "managed":
            raise ValueError("managed_transport_requires_managed_room")
        if (
            profile.receives_inbound_call
            and len(scenario.dataset) > 1
            and not _has_room_template(runtime.room_name)
            and not runtime.room_name_verbatim
        ):
            raise ValueError(
                "sip_inbound_room_template_required: multi-case inbound runs "
                "need {run_id} or {test_case_id} in room_name"
            )
        cleanup_timeout = min(cleanup_timeout, _MAX_CLEANUP_TIMEOUT_SECONDS)
        current_run_id = run_id or new_run_id()
        try:
            caller_barge_in_rate = float(
                os.environ.get("HARNESS_CALLER_BARGE_IN_RATE") or "0.4"
            )
            selected_barge_in_cases = selected_call_indices(
                current_run_id, len(scenario.dataset), caller_barge_in_rate
            )
        except ValueError:
            logger.warning(
                "invalid HARNESS_CALLER_BARGE_IN_RATE; disabling optional caller barge-in"
            )
            selected_barge_in_cases = set()
        if recording_case_directory is not None and len(scenario.dataset) != 1:
            raise ValueError(
                "recording_case_directory requires a single-persona scenario"
            )
        invocation_id = uuid4().hex[:12]
        report = TestReport()

        case_semaphore = asyncio.Semaphore(case_concurrency)

        async def _run_case(index: int, persona: Persona) -> TestCaseResult:
            async with case_semaphore:
                # Mark this case's row ONGOING the moment it claims a concurrency
                # slot — cases still queued behind the semaphore stay PENDING.
                # Best-effort and engine-agnostic; a failed ping never fails the
                # case (the backend gates the update on PENDING).
                if on_case_start is not None:
                    try:
                        await on_case_start(index)
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "voice case start callback failed",
                            exc_info=redacted_exc_info(exc),
                            extra={
                                "run_id": current_run_id,
                                "case_index": index,
                            },
                        )
                persona_ref = persona.version or persona.content_hash()
                test_case_id = derive_test_case_id(
                    current_run_id,
                    persona_ref,
                    index,
                )
                room_name = _resolve_room_name(
                    runtime,
                    run_id=current_run_id,
                    test_case_id=test_case_id,
                    index=index,
                    invocation_id=invocation_id,
                )
                case_directory = (
                    Path(recording_case_directory)
                    if recording_case_directory is not None
                    else Path(recording_root) / current_run_id / test_case_id
                )
                try:
                    outcome = await self._run_single_test_case(
                        agent_definition,
                        runtime,
                        persona,
                        simulator,
                        run_id=current_run_id,
                        test_case_id=test_case_id,
                        invocation_id=invocation_id,
                        room_name=room_name,
                        case_directory=case_directory,
                        record_audio=record_audio and not text_rehearsal,
                        recorder_sample_rate=recorder_sample_rate,
                        recorder_join_delay=recorder_join_delay,
                        min_turn_messages=min_turn_messages,
                        max_seconds=max_seconds,
                        connect_timeout=connect_timeout,
                        readiness_timeout=readiness_timeout,
                        cleanup_timeout=cleanup_timeout,
                        conversation_direction=conversation_direction,
                        agent_first_silence_timeout_seconds=agent_first_silence_timeout_seconds,
                        barge_in_selected=index in selected_barge_in_cases
                        and not text_rehearsal,
                        text_rehearsal=text_rehearsal,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # One case crashing must neither sink the batch nor leave a
                    # hole that shifts the positional result-to-CallExecution
                    # mapping — emit a dense failed case in its slot.
                    logger.error(
                        "voice case crashed",
                        exc_info=redacted_exc_info(exc),
                        extra={
                            "run_id": current_run_id,
                            "test_case_id": test_case_id,
                        },
                    )
                    failure = SimulationFailure(
                        stage=FailureStage.RUNNING,
                        code="case_execution_error",
                        message=f"{type(exc).__name__}: {exc}",
                        retryable=False,
                    )
                    result = TestCaseResult(
                        persona=persona,
                        transcript="",
                        messages=[],
                        metadata={
                            "engine": "livekit",
                            "run_id": current_run_id,
                            "test_case_id": test_case_id,
                            "invocation_id": invocation_id,
                            "status": TestCaseStatus.FAILED.value,
                            "room_name": room_name,
                            "room_mode": runtime.room_mode,
                            "failure": failure.model_dump(
                                mode="json", exclude_none=True
                            ),
                        },
                    )
                else:
                    metadata = {
                        "engine": "livekit",
                        "run_id": current_run_id,
                        "test_case_id": test_case_id,
                        "invocation_id": invocation_id,
                        "status": outcome.status.value,
                        "room_name": room_name,
                        "room_mode": runtime.room_mode,
                        **outcome.metadata,
                    }
                    if outcome.failure is not None:
                        metadata["failure"] = outcome.failure.model_dump(
                            mode="json",
                            exclude_none=True,
                        )
                    if outcome.evidence:
                        metadata["evidence"] = [
                            item.model_dump(mode="json", exclude_none=True)
                            for item in outcome.evidence
                        ]
                    if outcome.provider_artifacts:
                        metadata["provider_artifacts"] = [
                            entry.model_dump(mode="json", exclude_none=True)
                            for entry in outcome.provider_artifacts
                        ]
                    result = TestCaseResult(
                        persona=persona,
                        transcript=outcome.transcript,
                        messages=outcome.messages,
                        metadata=metadata,
                        audio_input_path=outcome.audio_input_path,
                        audio_output_path=outcome.audio_output_path,
                        audio_combined_path=outcome.audio_combined_path,
                        audio_stereo_path=outcome.audio_stereo_path,
                    )

            # Stream the finished case AFTER releasing the semaphore — a slow
            # result PATCH (recording upload) must not hold a concurrency slot.
            # A streaming error never fails the case; finalize reconciles it.
            if on_case_complete is not None:
                try:
                    await on_case_complete(index, result)
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "voice case stream callback failed",
                        exc_info=redacted_exc_info(exc),
                        extra={
                            "run_id": current_run_id,
                            "test_case_id": test_case_id,
                        },
                    )
            return result

        # ``gather`` preserves argument order regardless of completion order, so
        # ``report.results`` stays in dataset order — the positional contract the
        # FutureAGI sink relies on to map results to pre-allocated CallExecutions.
        results = await asyncio.gather(
            *(
                _run_case(index, persona)
                for index, persona in enumerate(scenario.dataset)
            )
        )
        report.results.extend(results)
        return report

    async def _run_single_test_case(
        self,
        agent_definition: AgentDefinition,
        runtime: LiveKitSimulatorRuntime,
        persona: Persona,
        simulator: SimulatorAgentDefinition | None,
        *,
        run_id: str,
        test_case_id: str,
        invocation_id: str,
        room_name: str,
        case_directory: Path,
        record_audio: bool,
        recorder_sample_rate: int,
        recorder_join_delay: float,
        min_turn_messages: int,
        max_seconds: float,
        connect_timeout: float,
        readiness_timeout: float,
        cleanup_timeout: float,
        conversation_direction: str,
        agent_first_silence_timeout_seconds: float,
        barge_in_selected: bool = False,
        text_rehearsal: bool = False,
    ) -> _CaseOutcome:
        # Teardown is a run of independent steps that each used to take the full
        # ``cleanup_timeout``. Ten of them at up to sixty seconds is six hundred seconds of
        # cleanup against a run budget of five hundred and seventy, so one slow teardown spent
        # the whole budget and the case was discarded as a timeout with its conversation already
        # finished. Share one deadline across the run instead, started at the first cleanup that
        # actually waits, so every path gets the same bound however it got there.
        _cleanup_started: list[float] = []

        def _cleanup_budget(
            cap: float = _CLEANUP_STEP_TIMEOUT_SECONDS,
        ) -> float:
            if not _cleanup_started:
                _cleanup_started.append(time.monotonic())
            spent = time.monotonic() - _cleanup_started[0]
            remaining = max(0.1, _cleanup_limit(cleanup_timeout) - spent)
            return min(cap, remaining)

        api_key = os.environ.get(runtime.api_key_env)
        api_secret = os.environ.get(runtime.api_secret_env)
        if not api_key or not api_secret:
            return _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.PREPARING,
                "livekit_credentials_missing",
                f"{runtime.api_key_env} and {runtime.api_secret_env} are required",
            )
        simulator_identity = _simulator_participant_identity(persona, test_case_id)
        recorder_identity = f"fagi-recorder-{test_case_id[-12:]}"
        room = rtc.Room()
        models: LiveKitModels | None = None
        recorder: RoomRecorder | None = None
        customer_agent: _TestRunnerAgent | None = None
        session: AgentSession | None = None
        api_client: api.LiveKitAPI | None = None
        target: _TargetParticipant | None = None
        target_transcription_mode = False
        target_transcription_handler_registered = False
        target_transcription_tasks: set[asyncio.Task[None]] = set()
        caller_barge_in: CallerBargeIn | None = None
        call_actors = CallActorsOnCall([], seed="", play=None, say=None)
        # Set the moment the conversation ends. A target transcription stream
        # still in flight at that point is the target's final utterance; it must
        # be recorded into the transcript, but WITHOUT triggering another
        # simulator reply (the call is over).
        conversation_ended = asyncio.Event()
        # Every target utterance, captured straight off its transcription stream
        # independently of the simulator session. Once the session starts
        # draining it rejects new input ("speech scheduling is paused"), so a
        # target closing delivered after the simulator is done never reaches the
        # chat context. These are merged into the report so the trailing target
        # turn is never lost.
        captured_target_turns: list[dict[str, Any]] = []
        # Text rehearsal: when each captured agent turn began, to tell a reply from a greeting.
        target_turns_opened: list[float] = []
        # Bridged targets reach the simulator only through its STT. A segment that
        # turns final while the session closes is never committed to its history,
        # so the final segments are kept here to restore that trailing text.
        target_stt_finals: list[str] = []
        # A phone agent may emit a legal recording disclosure as a standalone
        # utterance before its real greeting. That disclosure proves the line
        # is alive, but it is not a conversational turn for the simulated
        # customer to answer. These events let the opening gate suppress the
        # disclosure and give the agent the same four-second onset window for
        # its actual greeting.
        opening_preamble_detected = asyncio.Event()
        opening_preamble_audio_finished = asyncio.Event()
        opening_transcription_classified = asyncio.Event()
        target_after_preamble_started = asyncio.Event()
        # Created before the early transcription buffer is registered. Native
        # targets can publish their disclosure while readiness/session setup is
        # still in progress; that activity must still win the four-second race.
        target_speech_started = asyncio.Event()
        target_transcription_sequence = 0
        # agent_first (target greets first): the target can publish its greeting
        # transcription before the main handler is registered post-readiness, and
        # the LiveKit client DROPS a text-stream header that arrives with no
        # handler. So for managed external-room agent_first we register an early
        # buffer handler right after connect, defer the target dispatch until the
        # buffer is live, and drain the buffered streams through the (unchanged,
        # unconditional) main handler once the target is selected.
        pending_target_transcriptions: list[tuple["rtc.TextStreamReader", str]] = []
        target_dispatch_deferred = False
        # C3 dispatch-ack: the agent name and the WALL-CLOCK mark of the first create_dispatch
        # return, captured when the deferred target dispatch fires so the ack ladder can key its
        # fixed +20/+40/+60s marks off it. Both stay ``None`` when no deferred dispatch happens.
        dispatch_agent_name: str | None = None
        first_dispatch_at: float | None = None
        _MAX_BUFFERED_TARGET_STREAMS = 16
        managed_room_owned = runtime.room_mode == "managed"
        room_connected = False
        cleanup_errors: list[str] = []
        transcription_errors: list[str] = []
        outcome: _CaseOutcome | None = None
        stop_reason: str | None = None
        sip_dispatch_rule_id: str | None = None
        sip_dispatch_rule_created = False
        call_originator: CallOriginator | None = None
        provider_call_id: str | None = None
        provider_termination_source: str | None = None
        reconciled_call_ids: list[str] = []
        caller_verification: str | None = None
        audio_bridge: LiveKitAudioBridge | None = None
        bridge_task: asyncio.Task[None] | None = None
        announce_task: asyncio.Task[None] | None = None
        livekit_monitor_task: asyncio.Task[None] | None = None
        case_started_at = datetime.now(timezone.utc)
        call_started_mono = time.monotonic()
        on_scenario_turn = SCENARIO_TURN.get()
        persona_attrs = getattr(persona, "persona", None)
        caller_display_name = (
            str(persona_attrs.get("name") or "").strip()
            if isinstance(persona_attrs, dict)
            else ""
        )
        turn_emitter = (
            _VoiceTurnEmitter(
                on_scenario_turn,
                caller_participant=caller_display_name or simulator_identity or "caller",
                agent_participant=(agent_definition.name or "").strip() or "agent",
                call_started_mono=call_started_mono,
                call_started_epoch=case_started_at.timestamp(),
            )
            if on_scenario_turn is not None
            else None
        )
        transport = agent_definition.transport or TelephonyTransport()
        profile = _resolve_target_profile(transport.kind)
        provider_target = agent_definition.target
        effective_target_identity = agent_definition.target_participant_identity
        effective_readiness_timeout = (
            transport.readiness_timeout_seconds
            if profile.receives_inbound_call
            and transport.readiness_timeout_seconds is not None
            else readiness_timeout
        )
        sip_answer_timeout = transport.answer_timeout_seconds or max(
            connect_timeout, 60.0
        )
        if text_rehearsal and not profile.uses_external_room:
            return _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.PREPARING,
                UNSUPPORTED_TRANSPORT,
                unsupported_transport_message(transport.kind),
            )
        if text_rehearsal and _bound_call_actor_voices():
            return _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.PREPARING,
                CALL_ACTORS_REFUSED,
                CALL_ACTORS_MESSAGE,
            )
        caller_lines: CallerLineSender | None = None
        target_turn_gate: TargetTurnGate | None = None
        if text_rehearsal:

            def target_agent_state() -> str | None:
                if target is None:
                    return None
                one = room.remote_participants.get(target.identity)
                return (getattr(one, "attributes", None) or {}).get(
                    AGENT_STATE_ATTRIBUTE
                )

            target_turn_gate = TargetTurnGate(target_agent_state)

        def buffer_target_transcription(
            reader: "rtc.TextStreamReader",
            participant_identity: str,
        ) -> None:
            # Early (pre-readiness) handler for managed external-room agent_first.
            # ``target.audio_track_sid`` isn't known yet, so attribute by the same
            # exclusion ``_wait_for_target_audio`` uses — anything that is not the
            # simulator or recorder is target-worthy. The main handler re-applies
            # the strict track/identity filter when draining, so over-buffering is
            # safe.
            nonlocal target_transcription_mode
            pid = str(participant_identity)
            if pid in (simulator_identity, recorder_identity):
                reader.close()
                return
            if len(pending_target_transcriptions) >= _MAX_BUFFERED_TARGET_STREAMS:
                logger.warning(
                    "target_transcription_buffer_full: dropping stream (buffered=%d)",
                    len(pending_target_transcriptions),
                )
                reader.close()
                transcription_errors.append("target_transcription_buffer_full")
                return
            pending_target_transcriptions.append((reader, pid))
            target_speech_started.set()
            # Kill the duplicate-response race at the source: the target is
            # speaking, so disable the simulator's STT now — otherwise STT would
            # also transcribe the greeting and emit a second, duplicate reply.
            # Dispatch is deferred until after ``session.start()``, so a buffered
            # stream implies a live session.
            if (
                not target_transcription_mode
                and session is not None
                and not conversation_ended.is_set()
            ):
                session.input.set_audio_enabled(False)
                session.clear_user_turn()
                target_transcription_mode = True

        try:
            if managed_room_owned:
                api_client = api.LiveKitAPI(
                    _api_url(str(runtime.url)),
                    api_key,
                    api_secret,
                )
                if not profile.places_outbound_call:
                    # The pool's dispatch rule stays live for the whole run, so a
                    # stray inbound call can re-create this room at any moment
                    # between cases — drain it before trusting it as ours.
                    if runtime.room_name_verbatim:
                        try:
                            polls = await asyncio.wait_for(
                                _ensure_room_absent(api_client, room_name),
                                timeout=connect_timeout,
                            )
                            logger.info(
                                "leased room drained",
                                extra={
                                    "run_id": run_id,
                                    "test_case_id": test_case_id,
                                    "room_name": room_name,
                                    "polls": polls,
                                },
                            )
                        except asyncio.TimeoutError:
                            outcome = _failure_outcome(
                                TestCaseStatus.TIMED_OUT,
                                FailureStage.PREPARING,
                                "livekit_room_drain_timeout",
                                "The leased simulator room was still occupied when its drain deadline passed",
                                retryable=True,
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "leased room drain failed",
                                exc_info=redacted_exc_info(exc),
                                extra={
                                    "run_id": run_id,
                                    "test_case_id": test_case_id,
                                    "room_name": room_name,
                                },
                            )
                            outcome = _failure_outcome(
                                TestCaseStatus.FAILED,
                                FailureStage.PREPARING,
                                "livekit_room_drain_failed",
                                "Could not clear the leased simulator room before the call",
                                details=_safe_provider_error_details(
                                    exc, operation="room_drain"
                                ),
                            )
                    if outcome is None:
                        try:
                            await asyncio.wait_for(
                                api_client.room.create_room(
                                    api.CreateRoomRequest(name=room_name)
                                ),
                                timeout=connect_timeout,
                            )
                        except asyncio.TimeoutError:
                            outcome = _failure_outcome(
                                TestCaseStatus.TIMED_OUT,
                                FailureStage.PREPARING,
                                "livekit_room_create_timeout",
                                "LiveKit room creation exceeded its deadline",
                                retryable=True,
                            )
                        except Exception as exc:
                            logger.warning(
                                "LiveKit room creation failed",
                                exc_info=redacted_exc_info(exc),
                                extra={
                                    "run_id": run_id,
                                    "test_case_id": test_case_id,
                                    "room_name": room_name,
                                },
                            )
                            outcome = _failure_outcome(
                                TestCaseStatus.FAILED,
                                FailureStage.PREPARING,
                                "livekit_room_create_failed",
                                "Failed to create the LiveKit room",
                                details=_safe_provider_error_details(
                                    exc, operation="room_create"
                                ),
                            )
                if outcome is None and profile.uses_external_room:
                    # Defer the target dispatch until AFTER the early buffer
                    # handler is registered and the session is live (both
                    # directions): a native target may greet the moment it
                    # joins even when the simulator is meant to open, and the
                    # LiveKit client drops a text-stream header that arrives
                    # with no handler — the greeting would be lost.
                    target_dispatch_deferred = True
                elif outcome is None and profile.receives_inbound_call:
                    try:
                        (
                            sip_dispatch_rule_id,
                            sip_dispatch_rule_created,
                        ) = await asyncio.wait_for(
                            _ensure_sip_inbound_dispatch(
                                api_client,
                                transport=transport,
                                room_name=room_name,
                            ),
                            timeout=connect_timeout,
                        )
                    except asyncio.TimeoutError:
                        outcome = _failure_outcome(
                            TestCaseStatus.TIMED_OUT,
                            FailureStage.PREPARING,
                            "sip_inbound_dispatch_timeout",
                            "SIP inbound dispatch provisioning exceeded its deadline",
                            retryable=True,
                        )
                    except Exception as exc:
                        logger.warning(
                            "SIP inbound dispatch provisioning failed",
                            exc_info=redacted_exc_info(exc),
                            extra={
                                "run_id": run_id,
                                "test_case_id": test_case_id,
                                "room_name": room_name,
                            },
                        )
                        outcome = _failure_outcome(
                            TestCaseStatus.FAILED,
                            FailureStage.PREPARING,
                            "sip_inbound_dispatch_failed",
                            "Failed to provision SIP inbound dispatch",
                            details=_safe_provider_error_details(
                                exc, operation="sip_dispatch"
                            ),
                        )
            if outcome is not None:
                raise _PreparationFailed
            # The target resolves who is calling from participant attributes or metadata.
            # Without the persona's number every scenario looks like the same demo rider and
            # the agent looks up the wrong account, which reads as an agent bug.
            caller_phone = str(
                (persona.persona.get("metadata") or {}).get("caller_phone") or ""
            ).strip()
            builder = (
                AccessToken(api_key, api_secret)
                .with_identity(simulator_identity)
                .with_grants(VideoGrants(room_join=True, room=room_name))
            )
            if caller_phone:
                builder = builder.with_attributes(
                    {"harness.callerPhone": caller_phone}
                ).with_metadata(json.dumps({"caller_phone": caller_phone}))
            token = builder.to_jwt()
            await asyncio.wait_for(
                room.connect(str(runtime.url), token),
                timeout=connect_timeout,
            )
            room_connected = True
            connected_room_name = getattr(room, "name", None)
            resolved_monitor_room = (
                connected_room_name.strip()
                if isinstance(connected_room_name, str) and connected_room_name.strip()
                else room_name
            )
            livekit_monitor_task = asyncio.create_task(
                _announce_livekit_call_monitor(
                    resolved_monitor_room,
                    str(runtime.url),
                    _format_monitor_expires_at(max_seconds),
                )
            )
            if profile.uses_external_room:
                # Buffer any target greeting that arrives before readiness; the
                # LiveKit client drops a text-stream header with no handler.
                room.register_text_stream_handler(
                    TOPIC_TRANSCRIPTION, buffer_target_transcription
                )
                target_transcription_handler_registered = True
            if record_audio:
                recorder = RoomRecorder(
                    url=str(runtime.url),
                    api_key=api_key,
                    api_secret=api_secret,
                    room_name=room_name,
                    identity=recorder_identity,
                    sample_rate=recorder_sample_rate,
                    output_dir=case_directory / "audio",
                    join_delay_s=recorder_join_delay,
                )
                await asyncio.wait_for(
                    recorder.start(),
                    timeout=connect_timeout,
                )
            customer_agent, models = await self._create_customer_agent(
                persona,
                simulator,
                # The AGENT's direction; it picks which half of the role block the caller gets.
                call_type=(
                    "outbound"
                    if os.environ.get("HARNESS_CALL_DIRECTION", "").strip().lower()
                    == "outbound"
                    else "inbound"
                ),
                # `name` is an identity for dispatch, not a label for the caller to hear.
                agent_name=agent_definition.description,
                min_turn_messages=min_turn_messages,
                preserve_audio_during_barge_in=barge_in_selected,
            )
            setup = getattr(self, "_last_simulator_setup", {}) or {}
            _record_simulator_setup(
                case_directory,
                persona=persona,
                instructions=setup.get("instructions", ""),
                llm_config=setup.get("llm_config"),
                stt_config=setup.get("stt_config"),
                tts_config=setup.get("tts_config"),
                extra={
                    "room_name": room_name,
                    "agent_name": agent_definition.name,
                    "test_case_id": test_case_id,
                    "run_id": run_id,
                    "conversation_direction": conversation_direction,
                    "caller_barge_in_selected": barge_in_selected,
                    "allow_interruptions": setup.get("allow_interruptions"),
                    "min_endpointing_delay": setup.get("min_endpointing_delay"),
                    "max_endpointing_delay": setup.get("max_endpointing_delay"),
                    "use_tts_aligned_transcript": setup.get(
                        "use_tts_aligned_transcript"
                    ),
                },
            )
            sip_participant_identity: str | None = None
            bridge_identity: str | None = None
            if profile.places_outbound_call:
                identity_template = (
                    transport.participant_identity
                    or "sip-caller-{invocation_id}-{test_case_id}"
                )
                sip_participant_identity = identity_template.format(
                    test_case_id=test_case_id,
                    run_id=run_id,
                    invocation_id=invocation_id,
                )
                if effective_target_identity is None:
                    effective_target_identity = sip_participant_identity
            elif profile.uses_web_audio_bridge:
                bridge_identity = (
                    f"fagi-{profile.bridge_provider}-bridge-{test_case_id[-12:]}"
                )
                effective_target_identity = bridge_identity
            session_participant_kinds = None
            session_participant_identity: str | None = None
            if profile.joins_as_sip_participant:
                session_participant_kinds = [rtc.ParticipantKind.PARTICIPANT_KIND_SIP]
                session_participant_identity = (
                    effective_target_identity or sip_participant_identity
                )
            prompt_opening = (
                PromptOpeningGate(agent_definition.system_prompt)
                if conversation_direction == "agent_first"
                and not _answered_by_voicemail()
                else None
            )
            customer_agent._prompt_opening = prompt_opening
            session = await asyncio.wait_for(
                customer_agent.start_session(
                    room,
                    participant_kinds=session_participant_kinds,
                    participant_identity=session_participant_identity,
                    text_rehearsal=text_rehearsal,
                ),
                timeout=connect_timeout,
            )
            if turn_emitter is not None:
                def on_conversation_item_added(event: Any) -> None:
                    turn_emitter.emit_session_message(getattr(event, "item", None))

                session.on("conversation_item_added", on_conversation_item_added)
                customer_agent._on_suppressed_user_turn = (
                    lambda message, interrupted: turn_emitter.emit_session_message(
                        message, interrupted_override=interrupted
                    )
                )
                if hasattr(room, "on"):
                    def on_room_data_received(data_packet: Any, *_args: Any) -> None:
                        turn_emitter.handle_room_data(
                            data_packet,
                            target.identity if target is not None else effective_target_identity,
                            excluded_identities={simulator_identity, recorder_identity},
                        )

                    room.on("data_received", on_room_data_received)
            if text_rehearsal:
                caller_lines = CallerLineSender(
                    lambda text: room.local_participant.send_text(
                        text, topic=CHAT_TOPIC
                    ),
                    opened=lambda: target_turns_opened,
                    state=target_agent_state,
                )
                session.on("conversation_item_added", caller_lines.on_item_added)
                room.on(
                    "participant_attributes_changed",
                    lambda changed, one: _note_target_state(
                        caller_lines, target, changed, one
                    ),
                )
            if barge_in_selected:
                caller_barge_in = CallerBargeIn(
                    session=session,
                    agent=customer_agent,
                    model=models.llm,
                    tts=models.tts,
                    audio_output=_RoomInterjectionAudio(
                        _session_room_io(
                            session, getattr(customer_agent, "session_close", None)
                        ).audio_output
                    ),
                    language=caller_language(persona),
                    seed=f"{run_id}:{test_case_id}",
                    propensity=(
                        persona.behavior_policy.interruption_propensity
                        if persona.behavior_policy is not None
                        else 0.4
                    ),
                    on_turn_completed=(
                        turn_emitter.emit_caller_interjection
                        if turn_emitter is not None
                        else None
                    ),
                )
                customer_agent._caller_barge_in = caller_barge_in
                caller_barge_in.start()

                def on_simulator_state_changed(event: Any) -> None:
                    caller_barge_in.simulator_state_changed(
                        getattr(event, "new_state", "")
                    )

                session.on("agent_state_changed", on_simulator_state_changed)

            call_actors = self._call_actors_on_call(
                customer_agent,
                models,
                session,
                seed=run_id,
                on_actor_turn=(
                    turn_emitter.emit_worker_turn if turn_emitter is not None else None
                ),
            )
            customer_agent._call_actor_turn = (
                call_actors.agent_turn if call_actors else None
            )
            call_actors.prepare_menu()

            # "Agent speaks first" is a four-second race for speech ONSET, not four seconds of
            # silence after the target finishes. Register before dispatch/readiness so even an
            # immediate greeting permanently suppresses the simulator's fallback opening.
            def on_target_state_changed(event: Any) -> None:
                new_state = getattr(event, "new_state", None)
                if new_state == "speaking":
                    if (
                        caller_barge_in is not None
                        and not target_transcription_mode
                        and not conversation_ended.is_set()
                    ):
                        # Native targets have no authoritative text stream. If the
                        # waveform monitor is unavailable, stay conservative: no
                        # interjection is better than firing 400 ms into a filler.
                        caller_barge_in.target_started(wait_for_audio=True)
                    if prompt_opening is not None:
                        prompt_opening.speech_started()
                    target_speech_started.set()
                    if opening_preamble_detected.is_set():
                        target_after_preamble_started.set()
                    opening_preamble_audio_finished.clear()
                elif new_state == "listening":
                    if caller_barge_in is not None and not target_transcription_mode:
                        caller_barge_in.target_ended()
                    if prompt_opening is not None:
                        prompt_opening.speech_ended()
                    opening_preamble_audio_finished.set()

            session.on("user_state_changed", on_target_state_changed)

            def on_target_transcribed(event: Any) -> None:
                text = (getattr(event, "transcript", "") or "").strip()
                if getattr(event, "is_final", False) and text and not target_transcription_mode:
                    target_stt_finals.append(text)

            session.on("user_input_transcribed", on_target_transcribed)
            if target_dispatch_deferred:
                # Session + early buffer handler are live; now dispatch the target
                # so its greeting stream is captured, not dropped.
                assert api_client is not None
                dispatch_agent_name = (
                    agent_definition.agent_name or agent_definition.name
                )
                try:
                    dispatch = await asyncio.wait_for(
                        api_client.agent_dispatch.create_dispatch(
                            api.CreateAgentDispatchRequest(
                                agent_name=dispatch_agent_name,
                                room=room_name,
                                metadata=_dispatch_metadata_json(agent_definition),
                            )
                        ),
                        timeout=connect_timeout,
                    )
                except asyncio.TimeoutError:
                    outcome = _failure_outcome(
                        TestCaseStatus.TIMED_OUT,
                        FailureStage.PREPARING,
                        "livekit_dispatch_timeout",
                        "Target agent dispatch exceeded its deadline",
                        retryable=True,
                    )
                    raise _PreparationFailed
                except Exception as exc:
                    logger.warning(
                        "LiveKit target dispatch failed",
                        exc_info=redacted_exc_info(exc),
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                            "room_name": room_name,
                        },
                    )
                    outcome = _failure_outcome(
                        TestCaseStatus.FAILED,
                        FailureStage.PREPARING,
                        "livekit_dispatch_failed",
                        "Failed to dispatch the target agent",
                        details=_safe_provider_error_details(
                            exc, operation="agent_dispatch"
                        ),
                    )
                    raise _PreparationFailed
                # C3 §4.3: the ack budget is wall-clock from the FIRST create_dispatch return.
                first_dispatch_at = time.monotonic()
                logger.info(
                    "livekit_target_dispatched agent=%s room=%s run=%s case=%s",
                    dispatch_agent_name,
                    room_name,
                    run_id,
                    test_case_id,
                )
                announce_task = _announce_in_background(
                    _connected_call_id(room_name, getattr(dispatch, "id", None))
                )
            if profile.uses_web_audio_bridge:
                observed_throttle: list[tuple[str, int, int]] = []
                parent_throttle = PROVIDER_THROTTLED.get()

                async def _capture_bridge_throttle(
                    provider: str, status_code: int, retry_after_s: int
                ) -> None:
                    observed_throttle.append((provider, status_code, retry_after_s))
                    if parent_throttle is not None:
                        await parent_throttle(provider, status_code, retry_after_s)

                try:
                    connector = profile.build_connector(
                        provider_target,
                        conversation_direction=conversation_direction,
                    )
                    if turn_emitter is not None:
                        set_tool_listener = getattr(
                            connector, "set_tool_call_listener", None
                        )
                        if callable(set_tool_listener):
                            set_tool_listener(turn_emitter.record_tool_call)
                    audio_bridge = LiveKitAudioBridge(
                        url=str(runtime.url),
                        api_key=api_key,
                        api_secret=api_secret,
                        room_name=room_name,
                        identity=bridge_identity or "fagi-provider-bridge",
                        connector=connector,
                    )
                    throttle_token = PROVIDER_THROTTLED.set(_capture_bridge_throttle)
                    try:
                        await asyncio.wait_for(
                            audio_bridge.connect(), timeout=connect_timeout
                        )
                    finally:
                        PROVIDER_THROTTLED.reset(throttle_token)
                    provider_call_id = audio_bridge.call_id
                    bridge_task = asyncio.create_task(audio_bridge.run())
                    monitor_url = (
                        getattr(audio_bridge, "listen_url", None)
                        if profile.bridge_provider == "vapi"
                        else None
                    )
                    announce_task = _announce_in_background(
                        provider_call_id,
                        monitor_provider=(
                            profile.bridge_provider if monitor_url else None
                        ),
                        listen_url=monitor_url,
                    )
                except asyncio.TimeoutError:
                    if observed_throttle:
                        throttled_provider, throttled_status, throttled_retry_after = (
                            observed_throttle[-1]
                        )
                        outcome = _failure_outcome(
                            TestCaseStatus.FAILED,
                            FailureStage.PREPARING,
                            "web_bridge_start_failed",
                            "Failed to start the provider web bridge",
                            retryable=True,
                            details={
                                "operation": "web_bridge_start",
                                "provider": throttled_provider,
                                "http_status": throttled_status,
                                "retry_after_s": throttled_retry_after,
                            },
                        )
                    else:
                        outcome = _failure_outcome(
                            TestCaseStatus.TIMED_OUT,
                            FailureStage.PREPARING,
                            "web_bridge_start_timeout",
                            "Provider web call creation exceeded its deadline",
                            retryable=True,
                        )
                    raise _PreparationFailed
                except Exception as exc:
                    logger.warning(
                        "Provider web bridge creation failed",
                        exc_info=redacted_exc_info(exc),
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                            "transport": transport.kind,
                        },
                    )
                    outcome = _web_bridge_start_failure(
                        exc, provider=profile.bridge_provider
                    )
                    if not observed_throttle:
                        await _announce_provider_throttled(outcome, exc=exc)
                    raise _PreparationFailed
            if profile.places_outbound_call and api_client is not None:
                try:
                    logger.info(
                        "sip_outbound_dialing",
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                            "room_name": room_name,
                        },
                    )
                    sip_call_id = await asyncio.wait_for(
                        _dial_sip_participant(
                            api_client,
                            room,
                            api.CreateSIPParticipantRequest(
                                sip_trunk_id=transport.sip_trunk_id,
                                sip_number=transport.sip_number,
                                sip_call_to=transport.sip_call_to,
                                room_name=room_name,
                                participant_identity=sip_participant_identity,
                                play_ringtone=True,
                                ringing_timeout={
                                    "seconds": math.ceil(sip_answer_timeout)
                                },
                            ),
                        ),
                        timeout=sip_answer_timeout,
                    )
                    announce_task = _announce_in_background(
                        _connected_call_id(sip_call_id, room_name)
                    )
                except asyncio.TimeoutError:
                    outcome = _failure_outcome(
                        TestCaseStatus.TIMED_OUT,
                        FailureStage.PREPARING,
                        "sip_answer_timeout",
                        "Outbound SIP call was not answered before the deadline",
                        retryable=True,
                    )
                    raise _PreparationFailed
                except Exception as exc:
                    provider_error_details = _safe_provider_error_details(
                        exc, operation="sip_dial"
                    )
                    logger.warning(
                        "sip_outbound_failed details=%s run=%s case=%s",
                        json.dumps(provider_error_details, sort_keys=True),
                        run_id,
                        test_case_id,
                        exc_info=redacted_exc_info(exc),
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                            "room_name": room_name,
                        },
                    )
                    outcome = _failure_outcome(
                        TestCaseStatus.FAILED,
                        FailureStage.PREPARING,
                        "sip_dial_failed",
                        "Failed to dial the SIP participant",
                        details=provider_error_details,
                    )
                    raise _PreparationFailed
            if profile.receives_inbound_call:
                logger.info(
                    "sip_inbound_ready",
                    extra={
                        "run_id": run_id,
                        "test_case_id": test_case_id,
                        "room_name": room_name,
                        "sip_dispatch_rule_id": sip_dispatch_rule_id,
                        "sip_dispatch_rule_created": sip_dispatch_rule_created,
                    },
                )
            if runtime.room_name_verbatim and profile.receives_inbound_call:
                unexpected = _unexpected_participants(
                    room,
                    simulator_identity=simulator_identity,
                    recorder_identity=recorder_identity,
                )
                if unexpected:
                    logger.warning(
                        "leased room occupied before dial",
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                            "room_name": room_name,
                            "unexpected_participants": len(unexpected),
                        },
                    )
                    outcome = _failure_outcome(
                        TestCaseStatus.FAILED,
                        FailureStage.PREPARING,
                        "livekit_room_occupied",
                        "Another participant was already in the leased simulator room before the call was placed",
                        retryable=True,
                    )
                    raise _PreparationFailed
            if transport.inbound_call_originator is not None:
                name = transport.inbound_call_originator
                try:
                    call_originator = build_call_originator(transport)
                    originated_call = await asyncio.wait_for(
                        call_originator.start(), timeout=connect_timeout
                    )
                    provider_call_id = originated_call.call_id
                    originated_listen_url = (
                        getattr(originated_call, "listen_url", None)
                        if name == "vapi"
                        else None
                    )
                    announce_task = _announce_in_background(
                        provider_call_id,
                        monitor_provider="vapi" if originated_listen_url else None,
                        listen_url=originated_listen_url,
                    )
                except asyncio.TimeoutError:
                    outcome = _failure_outcome(
                        TestCaseStatus.TIMED_OUT,
                        FailureStage.PREPARING,
                        f"{name}_call_start_timeout",
                        f"{name.capitalize()} call creation exceeded its deadline",
                        retryable=True,
                    )
                    raise _PreparationFailed
                except Exception as exc:
                    logger.warning(
                        f"{name.capitalize()} call creation failed",
                        exc_info=redacted_exc_info(exc),
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                        },
                    )
                    originator_details = _safe_provider_error_details(
                        exc, operation=f"{name}_call_start"
                    )
                    originator_details.setdefault("provider", name)
                    originator_status = originator_details.get("http_status")
                    originator_retryable = bool(getattr(exc, "retryable", False)) or (
                        isinstance(originator_status, int)
                        and (originator_status == 429 or originator_status >= 500)
                    )
                    outcome = _failure_outcome(
                        TestCaseStatus.FAILED,
                        FailureStage.PREPARING,
                        f"{name}_call_start_failed",
                        f"Failed to start the {name.capitalize()} call",
                        retryable=originator_retryable,
                        details=originator_details,
                    )
                    await _announce_provider_throttled(outcome, exc=exc)
                    raise _PreparationFailed
            if (
                _dispatch_ack_enabled()
                and target_dispatch_deferred
                and api_client is not None
                and first_dispatch_at is not None
                and dispatch_agent_name is not None
            ):
                # Hosted lane only (C3 §4.5 opt-in): run the readiness wait under the concurrent
                # dispatch-ack ladder. On +60s exhaustion this raises DispatchUnacknowledgedError
                # (NOT an asyncio.TimeoutError), handled below into a structured-marker failure.
                target = await _await_target_audio_with_dispatch_ack(
                    room,
                    excluded_identities={simulator_identity, recorder_identity},
                    target_identity=effective_target_identity,
                    readiness_timeout=effective_readiness_timeout,
                    api_client=api_client,
                    room_name=room_name,
                    agent_name=dispatch_agent_name,
                    metadata=_dispatch_metadata_json(agent_definition),
                    first_dispatch_at=first_dispatch_at,
                )
            else:
                target = await _wait_for_target_audio(
                    room,
                    excluded_identities={simulator_identity, recorder_identity},
                    target_identity=effective_target_identity,
                    timeout=effective_readiness_timeout,
                )
            if (
                runtime.room_name_verbatim
                and profile.receives_inbound_call
                and transport.originator_from_number
            ):
                verdict = _caller_matches(
                    target.attributes, transport.originator_from_number
                )
                if verdict is False:
                    logger.warning(
                        "leased room wrong caller",
                        extra={
                            "run_id": run_id,
                            "test_case_id": test_case_id,
                            "expected_digits": len(
                                _number_digits(transport.originator_from_number)
                            ),
                            "observed_digits": len(
                                _number_digits(
                                    target.attributes.get(
                                        _SIP_REMOTE_NUMBER_ATTRIBUTE, ""
                                    )
                                )
                            ),
                        },
                    )
                    caller_verification = "mismatch"
                    raise _LeasedRoomCallerMismatch()
                elif verdict is None:
                    logger.warning(
                        "leased room caller unverified",
                        extra={"run_id": run_id, "test_case_id": test_case_id},
                    )
                    caller_verification = "unverified"
                else:
                    caller_verification = "matched"
            if announce_task is None:
                connected_id = _connected_call_id(
                    target.attributes.get("sip.callID") if profile.is_sip else None,
                    room_name,
                    target.sid,
                )
                announce_task = _announce_in_background(connected_id)
            if caller_barge_in is not None:
                for participant in room.remote_participants.values():
                    if str(participant.identity) != target.identity:
                        continue
                    for publication in participant.track_publications.values():
                        if str(publication.sid) != target.audio_track_sid:
                            continue
                        subscribed_track = getattr(publication, "track", None)
                        if subscribed_track is not None:
                            caller_barge_in.attach_target_audio(subscribed_track)
                        break

                def on_barge_target_track_subscribed(
                    track: Any, publication: Any, participant: Any
                ) -> None:
                    if (
                        str(participant.identity) == target.identity
                        and str(publication.sid) == target.audio_track_sid
                    ):
                        caller_barge_in.attach_target_audio(track)

                room.on("track_subscribed", on_barge_target_track_subscribed)
            if turn_emitter is not None and not (agent_definition.name or "").strip():
                turn_emitter.set_agent_participant(target.identity)
            logger.info(
                "livekit_target_joined identity=%s sid=%s track=%s run=%s case=%s",
                target.identity,
                target.sid,
                target.audio_track_sid,
                run_id,
                test_case_id,
            )
            # RoomIO auto-links to the first participant that joined — the
            # recorder, which publishes no audio — so the simulator's STT never
            # hears the target. Re-point it at the target readiness selected.
            target_room_io = _session_room_io(
                session, getattr(customer_agent, "session_close", None)
            )
            if target_room_io is not None:
                target_room_io.set_participant(target.identity)

            # Swap the early buffer handler for the authoritative one. The
            # unregister → def → register sequence has NO await between the
            # unregister and register, so no header can land unhandled in the gap
            # (LiveKit allows one handler per topic and raises on double-register).
            if target_transcription_handler_registered:
                room.unregister_text_stream_handler(TOPIC_TRANSCRIPTION)
                target_transcription_handler_registered = False

            # The target's mic track stays open for the whole call, so STT never
            # finalizes a turn; the agent's authoritative turns arrive on its
            # lk.transcription stream instead. Consume that stream and feed each
            # completed target utterance into the simulator as a user turn.
            def on_target_transcription(
                reader: "rtc.TextStreamReader",
                participant_identity: str,
            ) -> None:
                nonlocal target_transcription_mode, target_transcription_sequence
                attrs = reader.info.attributes or {}
                transcribed_track_id = attrs.get(ATTRIBUTE_TRANSCRIPTION_TRACK_ID)
                if transcribed_track_id:
                    if transcribed_track_id != target.audio_track_sid:
                        reader.close()
                        return
                elif str(participant_identity) != target.identity:
                    reader.close()
                    return
                # Some target agents publish authoritative text before RoomIO reports their audio
                # state. That is still proof that the target won the opening race.
                target_speech_started.set()
                target_transcription_sequence += 1
                if prompt_opening is not None:
                    prompt_opening.stream_started()
                opening_turn = target_transcription_sequence == 1
                # Only an agent-first opening is ever classified; waiting on it when the caller
                # spoke first would silence the caller for the rest of the call.
                await_opening_classification = (
                    conversation_direction == "agent_first"
                    and not opening_turn
                    and not opening_transcription_classified.is_set()
                )
                # Authoritative target transcription disables the simulator's
                # STT audio input, so a later real greeting may not produce a
                # ``user_state_changed(speaking)`` event. A stream that opens
                # only after the first stream was classified as a disclosure is
                # the real follow-up onset and must cancel the fallback timer.
                # Concurrently-opened disclosure residue takes the guarded path
                # above and is classified before it can release the gate.
                if _is_opening_followup_stream(
                    opening_turn=opening_turn,
                    opening_transcription_classified=opening_transcription_classified,
                    opening_preamble_detected=opening_preamble_detected,
                ):
                    target_after_preamble_started.set()
                # First target transcription means the target is speaking — stop
                # the redundant simulator STT so it cannot emit duplicate turns.
                if not target_transcription_mode:
                    if not conversation_ended.is_set():
                        session.input.set_audio_enabled(False)
                        session.clear_user_turn()
                    target_transcription_mode = True
                if caller_barge_in is not None and not conversation_ended.is_set():
                    caller_barge_in.target_started(wait_for_text=True)
                task = asyncio.create_task(
                    _forward_target_transcription(
                        reader,
                        session,
                        conversation_ended=conversation_ended,
                        captured_target_turns=captured_target_turns,
                        turns_opened=target_turns_opened if text_rehearsal else None,
                        transcription_errors=transcription_errors,
                        opening_turn=(
                            opening_turn and conversation_direction == "agent_first"
                        ),
                        opening_preamble_detected=opening_preamble_detected,
                        opening_preamble_audio_finished=opening_preamble_audio_finished,
                        opening_transcription_classified=opening_transcription_classified,
                        await_opening_classification=await_opening_classification,
                        opening_followup_started=target_after_preamble_started,
                        prompt_opening=prompt_opening,
                        caller_barge_in=caller_barge_in,
                        call_actor_turn=call_actors.agent_turn if call_actors else None,
                        on_target_turn=(
                            turn_emitter.emit_agent_turn
                            if turn_emitter is not None
                            else None
                        ),
                        record_forwarded_target_text=(
                            turn_emitter.record_forwarded_target_text
                            if turn_emitter is not None
                            else None
                        ),
                        discard_forwarded_target_text=(
                            turn_emitter.discard_forwarded_target_text
                            if turn_emitter is not None
                            else None
                        ),
                        text_turn=target_turn_gate,
                    )
                )
                target_transcription_tasks.add(task)
                task.add_done_callback(target_transcription_tasks.discard)

            room.register_text_stream_handler(
                TOPIC_TRANSCRIPTION, on_target_transcription
            )
            target_transcription_handler_registered = True

            # Drain greeting streams buffered before readiness through the
            # authoritative handler (it re-applies the strict track/identity
            # filter, so over-buffered non-target streams are dropped here).
            buffered_streams = list(pending_target_transcriptions)
            pending_target_transcriptions.clear()
            for buffered_reader, buffered_identity in buffered_streams:
                on_target_transcription(buffered_reader, buffered_identity)

            opener: asyncio.Task[None] | None = None
            preamble_opener: asyncio.Task[None] | None = None
            menu_answers = (
                conversation_direction == "simulator_first"
                and not _answered_by_voicemail()
            )
            if call_actors.menu() is not None and not menu_answers:
                call_actors.menu_cannot_answer(
                    "the agent spoke first, so the person's phone menu never answered"
                )
            if call_actors.menu() is not None and menu_answers:
                # The person's menu answers; the person comes on once it puts the call through. A menu that
                # could not speak leaves the call to the person, never to a silence on both sides.
                if not await call_actors.answer_first():
                    customer_agent.open_conversation()
            elif (
                conversation_direction == "simulator_first" or _answered_by_voicemail()
            ):
                # A mailbox speaks first and needs no watchdog to break a mutual silence.
                customer_agent.open_conversation()
            elif prompt_opening is not None:
                opener = asyncio.create_task(
                    prompt_opening.wait_then_open(customer_agent.open_conversation)
                )
            else:
                # The agent placed this call and should speak first. If it does not, the person
                # answers rather than both sides waiting for each other.
                opener = asyncio.create_task(
                    _open_if_nobody_speaks_first(
                        session,
                        customer_agent,
                        timeout_seconds=_OPEN_INSTEAD_AFTER_SECONDS,
                        target_started=target_speech_started,
                    )
                )
                preamble_opener = asyncio.create_task(
                    _open_after_opening_preamble(
                        customer_agent,
                        timeout_seconds=_OPEN_INSTEAD_AFTER_SECONDS,
                        preamble_detected=opening_preamble_detected,
                        preamble_audio_finished=opening_preamble_audio_finished,
                        target_started=target_after_preamble_started,
                    )
                )
            try:
                stop_reason = await _wait_for_conversation_end(
                    room,
                    session,
                    customer_agent=customer_agent,
                    target_identity=target.identity,
                    timeout=max_seconds,
                    conversation_direction=conversation_direction,
                    agent_first_silence_timeout_seconds=agent_first_silence_timeout_seconds,
                    provider_task=bridge_task,
                )
            finally:
                # However the conversation ended, including badly, the watchdog goes with it: a
                # pending task at loop close is noise in the log of every call.
                for watcher in (opener, preamble_opener):
                    if watcher is not None and not watcher.done():
                        watcher.cancel()
            logger.info(
                "livekit_conversation_ended stop_reason=%s run=%s case=%s",
                stop_reason,
                run_id,
                test_case_id,
            )
            # End the call cleanly. First let the simulator commit its own final turn — a
            # LiveKit turn only lands in history once its TTS finishes.
            conversation_ended.set()
            customer_agent.end_of_call()
            if caller_barge_in is not None:
                await caller_barge_in.close()
            await call_actors.close()
            if stop_reason == "simulator_end_call":
                wait_for_end_speech = getattr(
                    customer_agent,
                    "wait_for_end_speech",
                    None,
                )
                try:
                    if callable(wait_for_end_speech):
                        await asyncio.wait_for(
                            wait_for_end_speech(),
                            timeout=_FINAL_TURN_COMMIT_WAIT_SECONDS,
                        )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Simulator closing speech did not finish before cleanup",
                        extra={"run_id": run_id, "test_case_id": test_case_id},
                    )
            _loop = asyncio.get_running_loop()
            # A person's Stop cuts the call where it is: no wait for the turn in flight or the target's last words.
            _commit_deadline = _loop.time() + (
                0.0 if stop_reason == "user_canceled" else _FINAL_TURN_COMMIT_WAIT_SECONDS
            )
            while _loop.time() < _commit_deadline:
                try:
                    if session.current_speech is None:
                        break
                except Exception:  # noqa: BLE001
                    break
                await asyncio.sleep(0.2)
            session_messages = _session_messages(session)
            waited = 0.0 if stop_reason == "user_canceled" else await _await_target_last_words(
                speaking=lambda: bool(target_transcription_tasks)
                or getattr(session, "user_state", None) == "speaking",
                present=lambda: any(
                    str(participant.identity) == target.identity
                    for participant in room.remote_participants.values()
                ),
                simulator_spoke_last=bool(session_messages)
                and session_messages[-1]["role"] == "assistant",
                pending_target_reply=stop_reason
                in {"timeout", "conversation_stalled", "conversation_silence_timeout"},
            )
            logger.info(
                "target last words waited=%.1fs run=%s case=%s",
                waited,
                run_id,
                test_case_id,
            )
        except _PreparationFailed:
            pass
        except DispatchUnacknowledgedError as exc:
            # C3 §4.3 step 4 / §4.5: ack exhaustion is a scenario-level call failure (errored),
            # NEVER world retirement. The marker rides ``failure.code`` (structured), never the
            # message. This deliberately BYPASSES the readiness-stage asyncio.TimeoutError handler
            # below (which maps to AGENT_UNAVAILABLE -> WorldUnavailable -> world retirement).
            logger.warning(
                "livekit_dispatch_unacknowledged room=%s agent=%s attempts=%s marks=%s "
                "run=%s case=%s",
                exc.room_name,
                exc.agent_name,
                exc.attempts,
                exc.marks,
                run_id,
                test_case_id,
            )
            outcome = _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.READINESS,
                exc.marker,
                "Target agent dispatch was not acknowledged within the ack budget",
                retryable=True,
                details={
                    "room_name": exc.room_name,
                    "agent_name": exc.agent_name,
                    "attempts": str(exc.attempts),
                    "ack_marks": ",".join(str(m) for m in exc.marks),
                },
            )
        except asyncio.TimeoutError:
            stage = (
                FailureStage.READINESS
                if session is not None and target is None
                else FailureStage.PREPARING
            )
            if stage == FailureStage.READINESS and profile.receives_inbound_call:
                code = "sip_inbound_no_participant"
                message = "No inbound SIP participant joined before deadline"
            elif stage == FailureStage.READINESS:
                code = "agent_unavailable"
                message = "Target agent did not become ready" + (
                    NO_AUDIO_TRACK if text_rehearsal else ""
                )
            else:
                code = "livekit_connect_timeout"
                message = "LiveKit setup exceeded its deadline"
            status = (
                TestCaseStatus.AGENT_UNAVAILABLE
                if stage == FailureStage.READINESS
                else TestCaseStatus.TIMED_OUT
            )
            outcome = _failure_outcome(
                status,
                stage,
                code,
                message,
                retryable=True,
            )
        except _LeasedRoomCallerMismatch:
            # Unlike the pre-dial failures above, this path has a billed call and
            # a joined target; the recordings, provider evidence and metadata
            # update below all run after the try, so this must not return early.
            outcome = _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.READINESS,
                "livekit_room_wrong_caller",
                "The participant that answered is not calling from the customer's configured number",
                retryable=True,
            )
        except _SimulatorSessionClosed as closed:
            # In the message itself: the hosted log prints nothing else of a record.
            logger.error(
                "simulator voice session closed run=%s case=%s details=%s",
                run_id,
                test_case_id,
                json.dumps(closed.log_details, sort_keys=True),
            )
            outcome = _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.RUNNING,
                "livekit_simulator_session_closed",
                closed.message,
                details=closed.details,
            )
        except Exception as exc:
            logger.error(
                "LiveKit test case failed",
                exc_info=redacted_exc_info(exc),
                extra={
                    "run_id": run_id,
                    "test_case_id": test_case_id,
                    "exception_type": type(exc).__name__,
                },
            )
            outcome = _failure_outcome(
                TestCaseStatus.FAILED,
                FailureStage.RUNNING if session is not None else FailureStage.PREPARING,
                "livekit_case_failed",
                "LiveKit test case failed",
                details={"exception_type": type(exc).__name__},
            )
        finally:
            conversation_ended.set()
            logger.info(
                "voice_finalization_started stop_reason=%s native_streams=%d run=%s case=%s",
                stop_reason, len(target_transcription_tasks), run_id, test_case_id,
            )
            if caller_barge_in is not None:
                await caller_barge_in.close()
            await call_actors.close()
            if customer_agent is not None:
                customer_agent.end_of_call()
            # Stop the media source before flushing its final transcription.
            if api_client is not None and managed_room_owned:
                try:
                    await asyncio.wait_for(
                        api_client.room.delete_room(
                            api.DeleteRoomRequest(room=room_name)
                        ),
                        timeout=_cleanup_budget(),
                    )
                except Exception as exc:  # noqa: BLE001 - independent cleanup must continue
                    if not _is_not_found(exc):
                        _record_cleanup_error(
                            cleanup_errors, exc, "room_end", run_id, test_case_id
                        )
            session_to_close = session or (
                getattr(customer_agent, "started_session", None)
                if customer_agent is not None
                else None
            )
            # Flush STT before unrelated teardown can consume the shared cleanup budget.
            if session_to_close is not None:
                try:
                    await _close_agent_session(
                        session_to_close,
                        timeout=_cleanup_budget(_SESSION_CLEANUP_TIMEOUT_SECONDS),
                    )
                except Exception as exc:
                    transcription_errors.append(f"session_close:{type(exc).__name__}")
                    _record_cleanup_error(
                        cleanup_errors, exc, "session_close", run_id, test_case_id
                    )
            # Native transcripts can complete while the SDK session is draining.
            # Consume every accepted stream before sealing the transcript.
            if target_transcription_tasks:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _cleanup_budget(_FINAL_TURN_COMMIT_WAIT_SECONDS)
                while target_transcription_tasks:
                    done, pending = await asyncio.wait(
                        tuple(target_transcription_tasks),
                        timeout=max(0.0, deadline - loop.time()),
                    )
                    target_transcription_tasks.difference_update(done)
                    if pending and not done:
                        transcription_errors.append("target_transcription_timeout")
                        break
            if target_transcription_handler_registered:
                room.unregister_text_stream_handler(TOPIC_TRANSCRIPTION)
            for reader, _identity in pending_target_transcriptions:
                reader.close()
            pending_target_transcriptions.clear()
            pending_transcriptions = list(target_transcription_tasks)
            for pending in pending_transcriptions:
                pending.cancel()
            if pending_transcriptions:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending_transcriptions, return_exceptions=True),
                        timeout=_cleanup_budget(),
                    )
                except Exception as exc:  # noqa: BLE001 - independent cleanup must continue
                    _record_cleanup_error(
                        cleanup_errors, exc, "transcription_cancel", run_id, test_case_id
                    )
            if customer_agent is not None:
                try:
                    await asyncio.wait_for(
                        customer_agent._stop_background_audio(),
                        timeout=_cleanup_budget(_BACKGROUND_AUDIO_CLEANUP_TIMEOUT_SECONDS),
                    )
                except Exception as exc:  # noqa: BLE001 - independent cleanup must continue
                    _record_cleanup_error(
                        cleanup_errors, exc, "background_audio_close", run_id, test_case_id
                    )
            if models is not None:
                try:
                    await asyncio.wait_for(
                        models.aclose(),
                        timeout=_cleanup_budget(),
                    )
                except Exception as exc:
                    _record_cleanup_error(
                        cleanup_errors,
                        exc,
                        "models_close",
                        run_id,
                        test_case_id,
                    )
            if recorder is not None:
                try:
                    await asyncio.wait_for(
                        recorder.aclose(),
                        timeout=_cleanup_budget(),
                    )
                except Exception as exc:
                    _record_cleanup_error(
                        cleanup_errors,
                        exc,
                        "recorder_close",
                        run_id,
                        test_case_id,
                    )
            if audio_bridge is not None:
                try:
                    await asyncio.wait_for(
                        audio_bridge.aclose(), timeout=_cleanup_budget()
                    )
                    if bridge_task is not None:
                        await asyncio.wait_for(bridge_task, timeout=_cleanup_budget())
                except Exception as exc:
                    _record_cleanup_error(
                        cleanup_errors,
                        exc,
                        "bridge_close",
                        run_id,
                        test_case_id,
                    )
            if room_connected:
                try:
                    await asyncio.wait_for(room.disconnect(), timeout=_cleanup_budget())
                except Exception as exc:
                    _record_cleanup_error(
                        cleanup_errors,
                        exc,
                        "room_disconnect",
                        run_id,
                        test_case_id,
                    )
            if call_originator is not None:
                # Guarded like every other cleanup step below: a future escape
                # from the helper (today it never raises) must not skip the
                # dispatch-rule/room/api-client teardown that follows.
                try:
                    finalize_result = await finalize_originator(
                        call_originator,
                        provider_call_id=provider_call_id,
                        originator_name=transport.inbound_call_originator,
                        case_started_at=case_started_at,
                        cleanup_timeout=_cleanup_budget(),
                    )
                    for operation, exc in finalize_result.cleanup_errors:
                        _record_cleanup_error(
                            cleanup_errors, exc, operation, run_id, test_case_id
                        )
                    if finalize_result.termination_source:
                        provider_termination_source = finalize_result.termination_source
                    reconciled_call_ids = finalize_result.reconciled_call_ids
                    if provider_call_id is None and reconciled_call_ids:
                        # We stopped a billed call we believe is ours, so
                        # evidence fetches its record instead of reporting
                        # "not matched" after searching nothing.
                        provider_call_id = reconciled_call_ids[0]
                except Exception as exc:
                    _record_cleanup_error(
                        cleanup_errors,
                        exc,
                        f"{transport.inbound_call_originator}_call_finalize",
                        run_id,
                        test_case_id,
                    )
            if livekit_monitor_task is not None:
                await _settle_announcement(livekit_monitor_task, _cleanup_budget())
            if announce_task is not None:
                await _settle_announcement(announce_task, _cleanup_budget())
            if turn_emitter is not None:
                await turn_emitter.aclose(_cleanup_budget())
            if (
                api_client is not None
                and sip_dispatch_rule_id
                and sip_dispatch_rule_created
            ):
                try:
                    await asyncio.wait_for(
                        _delete_sip_dispatch_rule(api_client, sip_dispatch_rule_id),
                        timeout=_cleanup_budget(),
                    )
                except Exception as exc:
                    if not _is_not_found(exc):
                        _record_cleanup_error(
                            cleanup_errors,
                            exc,
                            "sip_dispatch_delete",
                            run_id,
                            test_case_id,
                        )
            if api_client is not None and managed_room_owned:
                try:
                    await asyncio.wait_for(
                        api_client.room.delete_room(
                            api.DeleteRoomRequest(room=room_name)
                        ),
                        timeout=_cleanup_budget(),
                    )
                except Exception as exc:
                    if not _is_not_found(exc):
                        _record_cleanup_error(
                            cleanup_errors,
                            exc,
                            "room_delete",
                            run_id,
                            test_case_id,
                        )
            if api_client is not None:
                try:
                    await api_client.aclose()
                except Exception as exc:
                    _record_cleanup_error(
                        cleanup_errors,
                        exc,
                        "api_close",
                        run_id,
                        test_case_id,
                    )
        messages = (
            _canonical_report_messages(session_to_close)
            if session_to_close is not None
            else []
        )
        messages = _merge_captured_target_turns(messages, captured_target_turns)
        if not target_transcription_mode:
            messages = _append_uncommitted_stt_tail(messages, target_stt_finals)
        if text_rehearsal:
            if caller_lines is not None:
                await caller_lines.settle(_cleanup_budget())
            outcome = _text_rehearsal_end(
                outcome,
                stop_reason=stop_reason,
                replied=caller_lines.answered()
                if caller_lines
                else bool(captured_target_turns),
                caller_lines=caller_lines,
            )
        if outcome is None:
            if transcription_errors:
                outcome = _failure_outcome(
                    TestCaseStatus.FAILED,
                    FailureStage.FINALIZING,
                    "transcript_finalization_failed",
                    "The final call transcript could not be completely captured",
                    retryable=True,
                )
            elif stop_reason is not None:
                outcome = _conversation_outcome(
                    stop_reason,
                    messages,
                    min_turn_messages=min_turn_messages,
                    text_rehearsal=text_rehearsal,
                )
            else:
                outcome = _failure_outcome(
                    TestCaseStatus.FAILED,
                    FailureStage.FINALIZING,
                    "livekit_outcome_missing",
                    "LiveKit test case ended without an outcome",
                )
        call_actor_events = call_actors.events()
        messages = _final_messages(
            messages, call_actor_events, text_rehearsal=text_rehearsal
        )
        # Failed calls keep their evidence and original failure, too.
        outcome.messages = messages
        outcome.transcript = "\n".join(
            f"{message['role']}: {message['content']}" for message in messages
        )
        outcome.metadata["transcript_finalization_status"] = (
            "incomplete" if transcription_errors else
            "completed" if session_to_close is not None else "not_started"
        )
        outcome.metadata["transcript_finalization_errors"] = transcription_errors
        if text_rehearsal:
            outcome.metadata["mode"] = TEXT_REHEARSAL
        if recorder is not None:
            _attach_recordings(
                outcome,
                recorder,
                simulator_identity=simulator_identity,
                target_identity=target.identity if target is not None else None,
                target_track_sid=(
                    target.audio_track_sid if target is not None else None
                ),
                case_directory=case_directory,
                sample_rate=recorder_sample_rate,
            )
            if caller_barge_in is not None:
                caller_barge_in.measure_audio(
                    outcome.audio_stereo_path, recorder.recording_started_at
                )
            if recorder.errors:
                cleanup_errors.extend(
                    f"recording:{type(error).__name__}" for error in recorder.errors
                )
        if agent_definition.provider_evidence is not None:
            provider_summary, provider_artifacts = await _collect_provider_evidence(
                config=agent_definition.provider_evidence,
                transport=transport,
                run_id=run_id,
                test_case_id=test_case_id,
                case_directory=case_directory,
                started_at=case_started_at,
                target=target,
                provider_call_id_hint=provider_call_id,
                provider_api_key=_target_api_key(provider_target),
                provider_api_base_url=_target_evidence_base_url(provider_target),
                termination_source=provider_termination_source,
            )
            if provider_summary is not None:
                outcome.evidence.append(provider_summary)
                if provider_call_id is None:
                    resolved_call_id = provider_summary.metadata.get("call_id")
                    if resolved_call_id:
                        provider_call_id = str(resolved_call_id)
                _reconcile_provider_observation(outcome, provider_summary)
                _recover_successful_provider_end_call(outcome, provider_summary)
            outcome.provider_artifacts.extend(provider_artifacts)
        outcome.metadata.update(
            {
                "simulator_participant_identity": simulator_identity,
                "call_actor_events": call_actor_events,
                "call_actors": call_actors.summary(),
                "caller_barge_in": (
                    caller_barge_in.summary() if caller_barge_in is not None
                    else {
                        "selected": False,
                        "attempted": 0,
                        "speech_state_overlaps": 0,
                        "audio_verified_overlaps": None,
                    }
                ),
                "target_participant_identity": (
                    target.identity if target is not None else None
                ),
                "target_participant_sid": target.sid if target is not None else None,
                "target_audio_track_sid": (
                    target.audio_track_sid if target is not None else None
                ),
                "target_participant_attributes": (
                    dict(target.attributes) if target is not None else {}
                ),
                "cleanup_status": "failed" if cleanup_errors else "completed",
                "cleanup_errors": cleanup_errors,
                "sip_dispatch_rule_id": sip_dispatch_rule_id,
                "sip_dispatch_rule_created": sip_dispatch_rule_created,
                "target_provider": (
                    provider_target.provider if provider_target is not None else None
                ),
                "provider_call_id": provider_call_id,
                "reconciled_call_ids": reconciled_call_ids,
                "caller_verification": caller_verification,
                "vapi_call_id": (
                    provider_call_id
                    if profile.evidence_provider == "vapi"
                    or transport.inbound_call_originator == "vapi"
                    else None
                ),
                "retell_call_id": (
                    provider_call_id
                    if profile.evidence_provider == "retell"
                    or transport.inbound_call_originator == "retell"
                    else None
                ),
                "simulator_model_usage": (
                    customer_agent.model_usage
                    if customer_agent is not None
                    and hasattr(customer_agent, "model_usage")
                    else []
                ),
            }
        )
        if provider_termination_source:
            outcome.metadata["provider_termination_source"] = provider_termination_source
        logger.info(
            "livekit_case_outcome status=%s stop_reason=%s failure=%s transcript_status=%s turns=%d transcript_errors=%s cleanup_status=%s cleanup_errors=%s run=%s case=%s",
            outcome.status.value,
            outcome.metadata.get("stop_reason", stop_reason),
            outcome.failure.code if outcome.failure is not None else None,
            outcome.metadata["transcript_finalization_status"],
            len(outcome.messages),
            transcription_errors,
            outcome.metadata.get("cleanup_status"),
            cleanup_errors,
            run_id,
            test_case_id,
        )
        return outcome

    def _call_actors_on_call(
        self,
        customer_agent: Any,
        models: Any,
        session: Any,
        *,
        seed: str,
        on_actor_turn: Any = None,
    ) -> CallActorsOnCall:
        """Every actor this call carries, each in a voice of its own."""
        llm_config = (getattr(self, "_last_simulator_setup", None) or {}).get("llm_config")
        player = getattr(customer_agent, "_background_player", None)
        base = (getattr(self, "_last_simulator_setup", None) or {}).get("tts_config")

        async def heard(note: str) -> None:
            context = customer_agent.chat_ctx.copy()
            context.add_message(role="system", content=note)
            await customer_agent.update_chat_ctx(context)

        def conversation() -> list[str]:
            # The person's context: the agent is its user, the person its assistant.
            speakers = {"user": "The agent", "assistant": "The person"}
            return [
                f"{speakers[item.role]}: {item.text_content}"
                for item in customer_agent.chat_ctx.items
                if getattr(item, "type", "") == "message"
                and item.role in speakers
                and item.text_content
            ]

        async def say(frames: AsyncIterable[Any], text: str, name: str) -> None:
            # Spoken on the person's line as its own turn, and noted in the person's context.
            started_mono = time.monotonic()
            handle = session.say(
                text, audio=frames, allow_interruptions=False, add_to_chat_ctx=False
            )
            waiter = getattr(handle, "wait_for_playout", None)
            if callable(waiter):
                try:
                    await waiter()
                except asyncio.CancelledError:
                    # Out of actor time: the line stops, so the person can take the phone back.
                    handle.interrupt(force=True)
                    raise
            stopped_mono = time.monotonic()
            if on_actor_turn is not None:
                on_actor_turn(
                    name,
                    text,
                    started_mono=started_mono,
                    stopped_mono=stopped_mono,
                    on_line=True,
                )
            await heard(f"{name} said on the line: {text}")

        async def play(
            frames: AsyncIterable[Any], ratio: float, text: str, name: str
        ) -> None:
            started_mono = time.monotonic()
            level = at_level(frames, ratio, customer_agent.voice_rms())
            handle = player.play(AudioConfig(_stream_at_mixer_rate(level), volume=1.0))
            try:
                await handle.wait_for_playout()
            except asyncio.CancelledError:
                handle.stop()
                raise
            stopped_mono = time.monotonic()
            if on_actor_turn is not None:
                on_actor_turn(
                    name,
                    text,
                    started_mono=started_mono,
                    stopped_mono=stopped_mono,
                    on_line=False,
                )
            await heard(
                f"{name} said nearby, and you heard it: {text} React as you would in person: if it calls"
                f" for an answer, answer {name} briefly in your next line, then carry on with the call."
                " What you want from the call stays your own."
            )

        voices = []
        for actor in _bound_call_actor_voices():
            delivery = {
                key: actor[key] for key in ("speed", "emotion") if actor.get(key)
            }
            try:
                tts = build_livekit_tts(
                    _with_voice(base, str(actor["voice"]), **delivery),
                    models.http_session,
                )
            except Exception:  # noqa: BLE001 - never the person's voice: the agent could not tell them apart
                logger.warning("actor %s has no voice of its own", actor.get("id"))
                tts = None
            else:
                # Connected now, as the person's voice is, so a first line is not held up by a cold start.
                tts.prewarm()
                tts.on("metrics_collected", customer_agent._usage_collector.collect)
            voices.append(
                CallActorVoice(
                    actor=actor,
                    model=actor_llm(
                        actor, models.llm, llm_config, getattr(customer_agent, "_usage_collector", None)
                    ),
                    tts=tts,
                    situation=str(actor.get("situation") or ""),
                    language=str(actor.get("language") or ""),
                    report_action=_action_reporter(_bound_call_actors()["actions_file"]),
                )
            )
        return CallActorsOnCall(
            voices,
            seed=seed,
            play=play if player is not None else None,
            say=say,
            tools_called=world_access(os.environ.get(ACTOR_WORLD_ALIAS, "")),
            records=world_records(os.environ.get(ACTOR_WORLD_ALIAS, "")),
            limits=_bound_call_actors()["limits"],
            conversation=conversation,
        )

    async def _create_customer_agent(
        self,
        persona: Persona,
        simulator: SimulatorAgentDefinition | None,
        *,
        call_type: CallType = "inbound",
        agent_name: str | None = None,
        min_turn_messages: int = 0,
        preserve_audio_during_barge_in: bool = False,
    ) -> tuple[_TestRunnerAgent, LiveKitModels]:
        customer_prompt = build_voice_simulator_prompt(
            persona,
            call_type=call_type,
            agent_name=agent_name,
            additional_instructions=(
                simulator.instructions if simulator is not None else None
            ),
            default_language=(
                simulator.stt.language if simulator is not None else None
            ),
            variables={"instruction": persona.situation or ""},
            # Delivery cues are Cartesia only. Passing the provider here rather than reading it
            # inside the prompt keeps the decision where the provider is actually known.
            tts_provider=(simulator.tts.provider if simulator is not None else None),
        )
        if simulator is None:
            voice_provider = os.environ.get(
                "SIMULATOR_VOICE_PROVIDER", "openai"
            ).lower()
            llm_config = _default_simulator_llm_config()
            stt_config = STTConfig(
                provider=voice_provider,
                model=os.environ.get("SIMULATOR_STT_MODEL", "gpt-4o-mini-transcribe"),
            )
            tts_config = TTSConfig(
                provider=voice_provider,
                model=os.environ.get("SIMULATOR_TTS_MODEL", "gpt-4o-mini-tts"),
                voice=os.environ.get("SIMULATOR_TTS_VOICE_ID", "alloy"),
            )
            instructions = customer_prompt
            allow_interruptions = None
            min_endpointing_delay = None
            max_endpointing_delay = None
            use_aligned_transcript = None
        else:
            llm_config = simulator.llm
            stt_config = simulator.stt
            tts_config = simulator.tts
            instructions = customer_prompt
            allow_interruptions = simulator.allow_interruptions
            min_endpointing_delay = simulator.min_endpointing_delay
            max_endpointing_delay = simulator.max_endpointing_delay
            use_aligned_transcript = simulator.use_tts_aligned_transcript
        # Per-persona voice: a persona may carry a ``voice`` (or ``voice_id``)
        # attribute so different simulated customers sound different. Deepgram
        # encodes the voice in the model name (``aura-*``); every other provider
        # uses the dedicated ``voice`` field. Falls back to the simulator/global
        # default when the persona does not specify one.
        persona_attrs = getattr(persona, "persona", None)
        persona_voice = (
            (persona_attrs.get("voice") or persona_attrs.get("voice_id"))
            if isinstance(persona_attrs, dict)
            else None
        )
        if persona_voice:
            tts_config = _with_voice(tts_config, str(persona_voice))
        models = await build_livekit_models(
            llm_config=llm_config,
            stt_config=stt_config,
            tts_config=tts_config,
        )
        vad = await asyncio.to_thread(_load_silero_vad_sync)
        # How long the agent must talk over this caller before it gives way: assertive callers hold on.
        policy = persona.behavior_policy
        interruption_min_duration = (
            round(
                min(0.9, max(0.45, 0.45 + 0.5 * policy.interruption_propensity + random.uniform(-0.05, 0.05))),
                2,
            )
            if policy is not None
            else None
        )
        self._last_simulator_setup = {
            "instructions": instructions,
            "llm_config": llm_config,
            "stt_config": stt_config,
            "tts_config": tts_config,
            "allow_interruptions": allow_interruptions,
            "min_endpointing_delay": min_endpointing_delay,
            "max_endpointing_delay": max_endpointing_delay,
            "interruption_min_duration": interruption_min_duration,
            "use_tts_aligned_transcript": use_aligned_transcript,
        }
        agent = _TestRunnerAgent(
            persona=persona,
            min_turn_messages=min_turn_messages,
            stt=models.stt,
            llm=models.llm,
            tts=models.tts,
            vad=vad,
            instructions=instructions,
            turn_handling=_simulator_turn_handling(
                vad=vad,
                allow_interruptions=allow_interruptions,
                min_endpointing_delay=min_endpointing_delay,
                max_endpointing_delay=max_endpointing_delay,
                interruption_min_duration=interruption_min_duration,
                preserve_audio_during_barge_in=preserve_audio_during_barge_in,
            ),
            use_tts_aligned_transcript=use_aligned_transcript,
        )
        return agent, models


async def _wait_for_target_audio(
    room: rtc.Room,
    *,
    excluded_identities: set[str],
    target_identity: str | None,
    timeout: float,
) -> _TargetParticipant:
    ready = asyncio.Event()
    selected: _TargetParticipant | None = None

    def inspect_room(*_args) -> None:
        nonlocal selected
        selected = _find_target_audio(
            room,
            excluded_identities=excluded_identities,
            target_identity=target_identity,
        )
        if selected is not None:
            ready.set()

    room.on("participant_connected", inspect_room)
    room.on("track_published", inspect_room)
    room.on("track_subscribed", inspect_room)
    inspect_room()
    try:
        await asyncio.wait_for(ready.wait(), timeout=timeout)
    finally:
        _remove_room_listener(room, "participant_connected", inspect_room)
        _remove_room_listener(room, "track_published", inspect_room)
        _remove_room_listener(room, "track_subscribed", inspect_room)
    if selected is None:
        raise asyncio.TimeoutError
    return selected


async def _remember_answered_turn(agent: Any, message: Any) -> None:
    """Keep a target turn answered by interjection in the caller model's context."""
    if agent is None or message is None:
        return
    chat_ctx = agent.chat_ctx.copy()
    if not any(item.id == message.id for item in chat_ctx.items):
        chat_ctx.insert(message)
        await agent.update_chat_ctx(chat_ctx)


async def _forward_target_transcription(
    reader: "rtc.TextStreamReader",
    session: "AgentSession",
    *,
    conversation_ended: "asyncio.Event | None" = None,
    captured_target_turns: list[dict[str, Any]] | None = None,
    turns_opened: list[float] | None = None,
    transcription_errors: list[str] | None = None,
    opening_turn: bool = False,
    opening_preamble_detected: asyncio.Event | None = None,
    opening_preamble_audio_finished: asyncio.Event | None = None,
    opening_transcription_classified: asyncio.Event | None = None,
    await_opening_classification: bool = False,
    opening_followup_started: asyncio.Event | None = None,
    prompt_opening: PromptOpeningGate | None = None,
    caller_barge_in: CallerBargeIn | None = None,
    call_actor_turn: Any = None,
    on_target_turn: Any = None,
    record_forwarded_target_text: Callable[[str], None] | None = None,
    discard_forwarded_target_text: Callable[[str], None] | None = None,
    text_turn: "TargetTurnGate | None" = None,
) -> None:
    # Receiver-side wall clock — same clock domain as the simulator's
    # ChatMessage.metrics, and the target's transcript IO is playback-synced
    # (TranscriptSynchronizer), so stream-open ~= speech start and read_all()
    # completion ~= speech end. Timestamps embedded in the stream are the
    # sender's (laptop) clock; skew there would corrupt the derived latencies.
    started_at = time.time()
    started_mono = time.monotonic()
    logger.info("target transcription stream started")
    # A turn counts as begun when its stream opens, so one the call's end cuts off still counts.
    if turns_opened is not None:
        turns_opened.append(started_at)
    heard = False
    try:
        if caller_barge_in is not None and hasattr(reader, "__aiter__"):
            chunks: list[str] = []
            async for chunk in reader:
                chunks.append(chunk)
                caller_barge_in.target_text("".join(chunks))
            transcript = "".join(chunks).strip()
        else:
            transcript = (await reader.read_all()).strip()
        if caller_barge_in is not None:
            caller_barge_in.target_ended()
        stopped_at = time.time()
        stopped_mono = time.monotonic()
        logger.info(
            "target transcription stream completed characters=%s", len(transcript)
        )
        if not transcript:
            if turns_opened is not None:
                turns_opened.remove(started_at)
            return
        heard = True
        # Capture the target's turn independently of the simulator session FIRST.
        # Once the session drains it rejects new input ("speech scheduling is
        # paused"), so a closing delivered after the simulator is done never
        # reaches the chat context. This list is merged into the report so the
        # trailing target turn survives regardless of session state.
        if captured_target_turns is not None:
            captured_target_turns.append(
                {"content": transcript}
                if text_turn is not None
                else {
                    "content": transcript,
                    "started_speaking_at": started_at,
                    "stopped_speaking_at": stopped_at,
                }
            )
        turn_emitted = False

        def emit_turn_once(*, interrupted: bool = False) -> None:
            nonlocal turn_emitted
            if turn_emitted or on_target_turn is None:
                return
            turn_emitted = True
            on_target_turn(
                transcript,
                started_mono=started_mono,
                stopped_mono=stopped_mono,
                interrupted=interrupted,
            )

        if prompt_opening is not None and not prompt_opening.accepts(transcript):
            emit_turn_once(interrupted=False)
            return
        if opening_turn and prompt_opening is None:
            if _is_opening_preamble(transcript):
                logger.info(
                    "opening legal/recording disclosure suppressed: %r", transcript
                )
                emit_turn_once(interrupted=False)
                if opening_preamble_detected is not None:
                    opening_preamble_detected.set()
                if opening_preamble_audio_finished is not None:
                    # ``read_all`` completes with the target's synchronized
                    # playback stream. This also covers disclosures buffered
                    # before the session's audio-state listener existed.
                    opening_preamble_audio_finished.set()
                return
        elif (
            prompt_opening is None
            and await_opening_classification
            and opening_transcription_classified is not None
        ):
            # Some phone agents split a synchronized disclosure across two text
            # streams (observed as the full sentence followed by a stray
            # ``it.``). Do not let that concurrently-opened tail become the
            # simulator's first conversational turn.
            await opening_transcription_classified.wait()
            if (
                opening_preamble_detected is not None
                and opening_preamble_detected.is_set()
                and _is_opening_preamble_continuation(transcript)
            ):
                logger.info(
                    "opening legal/recording disclosure continuation suppressed: %r",
                    transcript,
                )
                emit_turn_once(interrupted=False)
                return
        if opening_followup_started is not None:
            opening_followup_started.set()
        was_interrupted = False
        if caller_barge_in is not None:
            caller_barge_in.dialogue_started()
            await caller_barge_in.wait_for_interjection()
            was_interrupted = bool(
                getattr(caller_barge_in, "interjected_current_turn", False)
            )
        emit_turn_once(interrupted=was_interrupted)
        if was_interrupted:
            # The direct interjection was the response to this turn.
            message = session.history.add_message(role="user", content=transcript)
            await _remember_answered_turn(
                getattr(session, "current_agent", None), message
            )
            return
        ended = conversation_ended is not None and conversation_ended.is_set()
        if (
            call_actor_turn is not None
            and not ended
            and await call_actor_turn(transcript)
        ):
            # Someone else holds the line and has answered this turn; the person stays silent.
            message = session.history.add_message(role="user", content=transcript)
            await _remember_answered_turn(
                getattr(session, "current_agent", None), message
            )
            return
        # Only elicit a simulator response while the conversation is live; once
        # it has ended the target's turn is recorded but the simulator stays
        # silent. The turn MUST travel through ``generate_reply(user_input=...)``:
        # the reply pipeline reads the agent's own chat context, not
        # ``session.history``, so a turn only added to the history is invisible
        # to the simulator LLM (it answers as if it heard nothing). The pipeline
        # then persists the message into both contexts once the reply schedules.
        if text_turn is not None:
            # Text rehearsal answers a whole reply, not each piece of it (TargetTurnGate).
            # Numbered here, not when the stream opened: a segment dropped before this point
            # (empty, refused, held by an actor) must not take the reply's place.
            reply = await text_turn.finish(text_turn.segment_opened(), transcript)
            if reply is None:
                return
            transcript = reply
        if conversation_ended is None or not conversation_ended.is_set():
            if record_forwarded_target_text is not None:
                record_forwarded_target_text(transcript)
            try:
                session.generate_reply(user_input=transcript)
                logger.info("target transcription reply scheduled")
            except RuntimeError:
                if discard_forwarded_target_text is not None:
                    discard_forwarded_target_text(transcript)
                logger.warning("target transcription reply rejected by closing session")
                # Session is already closing; the turn is captured above.
                pass
            else:
                return
        # Conversation over (or the session rejected the reply): record the
        # turn on the transcript without eliciting a response.
        try:
            session.history.add_message(role="user", content=transcript)
        except Exception:  # noqa: BLE001
            pass
    except asyncio.CancelledError:
        if transcription_errors is not None:
            transcription_errors.append("target_transcription_cancelled")
        raise
    except Exception as exc:  # noqa: BLE001
        if turns_opened is not None and not heard:
            turns_opened.remove(started_at)
        if transcription_errors is not None:
            transcription_errors.append(f"target_transcription:{type(exc).__name__}")
        logger.warning(
            "Failed to consume target transcription stream",
            exc_info=redacted_exc_info(exc),
        )
    finally:
        if caller_barge_in is not None:
            caller_barge_in.target_ended()
        reader.close()
        if prompt_opening is not None:
            prompt_opening.stream_ended()
        if opening_turn and opening_transcription_classified is not None:
            opening_transcription_classified.set()


def _find_target_audio(
    room: rtc.Room,
    *,
    excluded_identities: set[str],
    target_identity: str | None,
) -> _TargetParticipant | None:
    candidates: list[tuple[int, int, _TargetParticipant]] = []
    agent_kind = getattr(
        rtc.ParticipantKind,
        "PARTICIPANT_KIND_AGENT",
        None,
    )
    for participant in room.remote_participants.values():
        identity = str(participant.identity)
        if identity in excluded_identities:
            continue
        if target_identity is not None and identity != target_identity:
            continue
        priority = 0 if getattr(participant, "kind", None) == agent_kind else 1
        for publication in participant.track_publications.values():
            if getattr(publication, "kind", None) != rtc.TrackKind.KIND_AUDIO:
                continue
            # Agents may publish ambient music/noise alongside their synthesized speech. The
            # first LiveKit publication is not necessarily the conversational track (the
            # official drive-thru example publishes ``background_audio``). Prefer ordinary
            # speech/microphone tracks so STT, transcription filtering, and recording all bind
            # to the same semantic stream.
            track_name = str(getattr(publication, "name", "") or "").lower()
            background = any(
                marker in track_name
                for marker in ("background", "ambient", "music", "sound_effect")
            )
            track_priority = 1 if background else 0
            attrs = dict(getattr(participant, "attributes", {}) or {})
            candidates.append(
                (
                    priority,
                    track_priority,
                    _TargetParticipant(
                        identity=identity,
                        sid=str(participant.sid),
                        audio_track_sid=str(publication.sid),
                        attributes={
                            str(key): str(value) for key, value in attrs.items()
                        },
                    ),
                )
            )
    if not candidates:
        return None
    return sorted(
        candidates,
        key=lambda item: (
            item[0],
            item[1],
            item[2].identity,
            item[2].audio_track_sid,
        ),
    )[0][2]


# A run ends naturally when the simulator calls ``endCall``; this is only the
# backstop for a conversation that has genuinely stalled or already finished but
# never hung up. Kept long so normal turn-gaps (STT endpoint + LLM + TTS latency)
# never trip it — the run is never cut off at a message count.
_SILENCE_BACKSTOP_SECONDS = 90.0

# Mutual silence in a conversation both sides joined is a finished call, not a stalled one. A
# thinking agent is working rather than silent, so the timer holds while either side is busy: no
# fixed window fits both a 4.3s and a 25.2s reply. The measured fallback covers providers that
# report no thinking state, stretching to the slowest reply this call has seen.
_SETTLED_SILENCE_FLOOR_SECONDS = 12.0
_SETTLED_LATENCY_MULTIPLE = 2.0

# LiveKit reports OUR SIMULATED CALLER as "assistant" and the TARGET AGENT as "user", because the
# caller is this session's agent and the target connects as the remote party. The published
# transcript swaps them (see _canonical_report_messages), so session-native code must never reuse
# the published convention. Named here because reading it the wrong way round is silent: a check
# still runs, still passes its tests, and watches the wrong side of the call.
_CALLER = "assistant"
_TARGET = "user"

# AgentState describes THIS SESSION'S AGENT, our caller; UserState describes the target. UserState
# has no "thinking", so this pair stops us cutting off our own caller mid-thought and cannot see a
# target composing a reply. The measured window below is what protects a slow target.
_AGENT_BUSY_STATES = frozenset({"initializing", "thinking", "speaking"})
_USER_BUSY_STATES = frozenset({"speaking"})


def _either_side_busy(session: Any) -> bool:
    """Whether work is in flight, as opposed to a conversation that has gone quiet."""
    return (
        getattr(session, "agent_state", None) in _AGENT_BUSY_STATES
        or getattr(session, "user_state", None) in _USER_BUSY_STATES
    )


def _settled_silence_window(
    observed_agent_reply: float, backstop_seconds: float
) -> float:
    """How long silence must last before a settled call is treated as over."""
    return min(
        backstop_seconds,
        max(
            _SETTLED_SILENCE_FLOOR_SECONDS,
            observed_agent_reply * _SETTLED_LATENCY_MULTIPLE,
        ),
    )


def _turn_gap_seconds(
    previous: dict[str, Any], current: dict[str, Any]
) -> float | None:
    """Silence between one turn finishing and the next starting, in seconds.

    Uses the real audio timing the transport reports and falls back to the wall-clock stamp for
    text-only turns. Returns None when neither side is timed, so a caller can tell "no gap" from
    "not measurable" rather than reading an absent measurement as zero.
    """
    start = current.get("started_speaking_at") or current.get("created_at") or None
    end = previous.get("stopped_speaking_at") or previous.get("created_at") or None
    if not start or not end:
        return None
    gap = float(start) - float(end)
    return gap if gap >= 0 else None


def _observed_agent_reply_seconds(messages: list[dict[str, Any]]) -> float:
    """The slowest reply this agent has actually produced on this call.

    Read from the transport rather than tracked against the poll loop's own clock, so it is also
    correct for history that arrives in bulk (a resume, a reconnect) where there was no live
    transition to observe. Prefers LiveKit's reported end-to-end latency and falls back to the gap
    between the caller finishing and the agent starting, which is the wait a listener would hear.
    """
    slowest = 0.0
    previous: dict[str, Any] | None = None
    for message in messages:
        if not message.get("content"):
            continue
        if message.get("role") == _TARGET:
            reported = message.get("e2e_latency")
            if reported:
                slowest = max(slowest, float(reported))
            elif previous is not None and previous.get("role") == _CALLER:
                gap = _turn_gap_seconds(previous, message)
                if gap is not None:
                    slowest = max(slowest, gap)
        previous = message
    return slowest


async def _await_target_last_words(
    *,
    speaking: Callable[[], bool],
    present: Callable[[], bool],
    simulator_spoke_last: bool,
    pending_target_reply: bool = False,
) -> float:
    """Listen on after the conversation ends until the target has finished its last words.

    Returns once the target has been quiet for the settle time after speaking, has left, or the
    hard cap is reached. A target that may still owe a reply gets a grace period to start speaking;
    otherwise nothing is pending and the wait is only the settle check.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + _TRAILING_TARGET_WAIT_SECONDS
    grace_until = started + (
        _TARGET_REPLY_GRACE_SECONDS if simulator_spoke_last or pending_target_reply else 0.0
    )
    heard = False
    quiet_since = started
    while loop.time() < deadline and present():
        now = loop.time()
        if speaking():
            heard = True
            quiet_since = now
        elif now - quiet_since >= _TARGET_TURN_SETTLE_SECONDS and (heard or now >= grace_until):
            break
        await asyncio.sleep(0.2)
    return loop.time() - started


# The hosting harness's Stop, read while a conversation runs: set by the voice environment for one run, so a person's
# Stop ends the call at once and the call is sealed with what was said up to it.
STOP_CHECK: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "livekit_stop_check", default=None
)
_STOP_POLL_SECONDS = 0.25

# The hosting harness's ear for a placed call: set by its call worker for one run, so a stop can check the call with
# its provider by id while it is still live.
CALL_CONNECTED: contextvars.ContextVar[Callable[[str], Awaitable[None]] | None] = (
    contextvars.ContextVar("livekit_call_connected", default=None)
)

PROVIDER_THROTTLED = PROVIDER_THROTTLE_NOTIFIER

CALL_MONITOR: contextvars.ContextVar[
    Callable[[str, str, str | None], Awaitable[None]] | None
] = contextvars.ContextVar("livekit_call_monitor", default=None)

CALL_MONITOR_LIVEKIT: contextvars.ContextVar[
    Callable[[str, str, str | None], Awaitable[None]] | None
] = contextvars.ContextVar("livekit_call_monitor_livekit", default=None)

SCENARIO_TURN: contextvars.ContextVar[
    Callable[[dict[str, Any]], Awaitable[None]] | None
] = contextvars.ContextVar("livekit_scenario_turn", default=None)


# After a person's Stop the call is sealed with what it has: teardown gets this much in all, so the transcript and the
# recording reach the harness inside its seal bound (15 s from the stop) however long LiveKit takes to let go.
_STOPPED_CLEANUP_SECONDS = 8.0


# Until when the target is known to be working with nobody speaking (a tool call the harness's world is holding for
# its timeout), as an epoch second; read while a conversation runs. Unset, the silence backstop is as it always was.
TARGET_BUSY_UNTIL: contextvars.ContextVar[Callable[[], float | None] | None] = contextvars.ContextVar(
    "livekit_target_busy_until", default=None
)


def _target_held() -> bool:
    """Whether the hosting harness says the target is still working on a held tool call."""
    check = TARGET_BUSY_UNTIL.get()
    if check is None:
        return False
    try:
        until = check()
    except Exception:  # noqa: BLE001 - a failing check is no hold
        return False
    return until is not None and time.time() < until


def _stop_requested() -> bool:
    check = STOP_CHECK.get()
    try:
        return bool(check is not None and check())
    except Exception:  # noqa: BLE001 - a failing check is no stop
        return False


def _cleanup_limit(cleanup_timeout: float) -> float:
    """The whole teardown's budget: the run's own, cut short once the person stopped the call."""
    return min(cleanup_timeout, _STOPPED_CLEANUP_SECONDS) if _stop_requested() else cleanup_timeout


async def _wait_for_stop(check: Callable[[], bool]) -> None:
    while True:
        try:
            if check():
                return
        except Exception:  # noqa: BLE001 - a failing check never ends the call
            pass
        await asyncio.sleep(_STOP_POLL_SECONDS)


async def _wait_for_conversation_end(
    room: rtc.Room,
    session: AgentSession,
    *,
    customer_agent: _TestRunnerAgent,
    target_identity: str,
    timeout: float,
    conversation_direction: str,
    agent_first_silence_timeout_seconds: float,
    provider_task: asyncio.Task[None] | None = None,
) -> str:
    closed = asyncio.Event()
    target_disconnected = asyncio.Event()
    room_disconnected = asyncio.Event()

    def on_close(_event) -> None:
        closed.set()

    def on_participant_disconnected(participant) -> None:
        if str(participant.identity) == target_identity:
            target_disconnected.set()

    def on_room_disconnected(*_args) -> None:
        room_disconnected.set()

    session.on("close", on_close)
    room.on("participant_disconnected", on_participant_disconnected)
    # A native target commonly hangs up by DELETING the room (the LiveKit
    # hangup recipe); the simulator then sees a room disconnect, not a
    # participant_disconnected, and without this watcher the case idled
    # through the silence backstop before ending.
    room.on("disconnected", on_room_disconnected)
    # The target may have left in the gap between readiness and this
    # registration — the event is gone, so recheck presence once.
    remote_participants = getattr(room, "remote_participants", None)
    if isinstance(remote_participants, dict) and not any(
        str(participant.identity) == target_identity
        for participant in remote_participants.values()
    ):
        target_disconnected.set()
    tasks = {
        "closed": asyncio.create_task(closed.wait()),
        "target_disconnected": asyncio.create_task(target_disconnected.wait()),
        "room_disconnected": asyncio.create_task(room_disconnected.wait()),
        "simulator_end_call": asyncio.create_task(customer_agent.end_requested.wait()),
        "conversation_stalled": asyncio.create_task(
            _wait_for_conversation_silence(
                session,
                # A stub agent in a test carries no floor; absent means never settle early.
                min_turn_messages=int(
                    getattr(customer_agent, "_min_turn_messages", 0) or 0
                ),
            )
        ),
        "closing_loop": asyncio.create_task(_wait_for_closing_loop(session)),
        "no_conversation": asyncio.create_task(
            _wait_for_conversation_never_started(
                session,
                timeout_seconds=_NO_CONVERSATION_TIMEOUT_SECONDS,
            )
        ),
    }
    if conversation_direction == "agent_first":
        tasks["conversation_silence_timeout"] = asyncio.create_task(
            _wait_for_agent_first_silence(
                session,
                timeout_seconds=agent_first_silence_timeout_seconds,
            )
        )
    if provider_task is not None:
        tasks["provider_disconnected"] = provider_task
    stop_check = STOP_CHECK.get()
    if stop_check is not None:
        tasks["user_canceled"] = asyncio.create_task(_wait_for_stop(stop_check))
    try:
        done, pending = await asyncio.wait(
            set(tasks.values()),
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        owned_pending = {
            task
            for name, task in tasks.items()
            if task in pending and name != "provider_disconnected"
        }
        for task in owned_pending:
            task.cancel()
        if owned_pending:
            await asyncio.gather(*owned_pending, return_exceptions=True)
        if not done:
            return "timeout"
        # A crashed monitor is also "done"; it must not count as its condition.
        completed: set[str] = set()
        monitor_failures: dict[str, BaseException] = {}
        for name, task in tasks.items():
            if task not in done or task.cancelled():
                continue
            exc = task.exception()
            if exc is None:
                completed.add(name)
            else:
                monitor_failures[name] = exc
        for name, exc in monitor_failures.items():
            extra: dict[str, object] = {
                "monitor": name,
                "target_identity": target_identity,
            }
            if name == "provider_disconnected" and isinstance(exc, Exception):
                # Only the sanitized code and status, never the message.
                extra.update(
                    _safe_provider_error_details(exc, operation="provider_audio")
                )
            logger.warning(
                "conversation end monitor failed",
                exc_info=redacted_exc_info(exc),
                extra=extra,
            )
        # A bridge task error is still a real provider-side disconnect.
        if "provider_disconnected" in monitor_failures:
            completed.add("provider_bridge_failed")
        for reason in (
            # The person's Stop outranks every other ending.
            "user_canceled",
            "simulator_end_call",
            "target_disconnected",
            "room_disconnected",
            "no_conversation",
            # A farewell loop is a finished conversation, so it outranks the silence backstop
            # that would otherwise report the same call as a stall.
            "closing_loop",
            "conversation_silence_timeout",
            "conversation_stalled",
            "provider_disconnected",
            "provider_bridge_failed",
            "closed",
        ):
            if reason in completed:
                return "session_closed" if reason == "closed" else reason
        if monitor_failures:
            return "monitor_failed"
        return "session_closed"
    finally:
        _remove_room_listener(session, "close", on_close)
        _remove_room_listener(
            room,
            "participant_disconnected",
            on_participant_disconnected,
        )
        _remove_room_listener(room, "disconnected", on_room_disconnected)


_CLOSING_PHRASES = (
    "goodbye",
    "bye",
    "take care",
    "have a great day",
    "have a good day",
    "have a wonderful day",
    "you too",
)

_CLOSING_EXCHANGE_LIMIT = 4


# Words a farewell is allowed to be made of. Anything outside this set is substance, whatever the
# turn's length: "yes it is, bye" is an answer and ending on it would cut a live call short.
_CLOSING_FILLER = frozenset(
    """
    a again alright and bye byebye care cheers day drive evening fine good goodbye great
    have later lovely morning much nice night ok okay perfect right safe see so soon sounds
    speak sure take talk thank thanks then to tomorrow too well wonderful you your
    """.split()
)


def _is_closing_only(text: str) -> bool:
    """Whether a turn is nothing but a farewell.

    Deliberately narrow: a turn that closes AND carries anything else (a question, a fact, a
    correction) is still conversation, and ending on it would cut a live call short.

    Decided on whether every word is farewell filler rather than on a word count. A cap of six
    words classified "Sounds great, thanks. Talk tomorrow. Bye." as a farewell and "Sounds good,
    talk to you then. Bye." as conversation, purely because the second has one more word, and the
    engine then asked the caller for two further turns and got two more goodbyes.
    """
    stripped = "".join(
        character.lower() if character.isalnum() or character.isspace() else " "
        for character in (text or "")
    ).split()
    if not stripped or len(stripped) > 12:
        return False
    joined = " ".join(stripped)
    if not any(phrase in joined for phrase in _CLOSING_PHRASES):
        return False
    return not (set(stripped) - _CLOSING_FILLER)


def _stop_any_further_speech(session: Any) -> None:
    """Cancel anything already in flight, so the farewell is the last thing said.

    Noticing the farewell only stops us asking for the NEXT turn. A reply already being generated
    still plays, which is how "Take care." arrived after a correct goodbye on a measured call. The
    farewell itself is already in history, meaning its own audio finished, so there is nothing of
    the caller's left to cut off here.
    """
    try:
        session.interrupt(force=True)
    except Exception:  # noqa: BLE001 - nothing in flight, or a session already shutting down
        logger.debug("nothing to interrupt when the call was closed", exc_info=True)


async def _wait_for_closing_loop(
    session: AgentSession,
    *,
    limit: int = _CLOSING_EXCHANGE_LIMIT,
) -> None:
    """Finish once both sides are only trading farewells.

    A simulator that does not reach for ``endCall`` leaves the target answering goodbye with
    goodbye until the deadline. One such call ran seventy-six turns, held its worker past the
    world pool's patience and cost the rest of that job its worlds, so this ends the call on the
    evidence already in the transcript rather than waiting for a timeout that arrives too late.
    """
    while True:
        messages = _session_messages(session)
        spoken = [
            message for message in messages if (message.get("content") or "").strip()
        ]
        # The caller's own farewell is the end of the call from its side, so there is no reason to
        # ask it for another turn. Waiting for a loop of farewells is what produced "Talk
        # tomorrow. Bye." followed by "Take care." and then "Bye." -- three closings where the
        # first was already correct. Rule 10 of the caller's prompt says exactly this, and an
        # instruction cannot enforce it: the model only speaks again because it was asked to.
        if (
            _turns_from_each_side(spoken) >= 1
            and spoken
            and spoken[-1].get("role") == _CALLER
            and _is_closing_only(str(spoken[-1].get("content") or ""))
        ):
            logger.info("the caller said goodbye, ending the call")
            _stop_any_further_speech(session)
            return
        tail = spoken[-limit:]
        if len(tail) == limit and all(
            _is_closing_only(str(message.get("content") or "")) for message in tail
        ):
            logger.info(
                "closing loop: last %d turns were farewells only, ending the call",
                limit,
            )
            _stop_any_further_speech(session)
            return
        # A turn lands in history only after its TTS finishes, so every poll interval between the
        # farewell committing and this noticing is time in which the caller can be asked for
        # another turn. Measured: one trailing turn survived at a one-second poll.
        await asyncio.sleep(0.25)


async def _wait_for_conversation_silence(
    session: AgentSession,
    *,
    quiet_seconds: float = _SILENCE_BACKSTOP_SECONDS,
    min_turn_messages: int = 0,
) -> None:
    """Finish only after a long, genuine stretch of mutual silence.

    The simulator ends a call by calling ``endCall`` once the scenario is done;
    this is only the backstop for a conversation that has actually stalled (or
    already finished but never hung up). It deliberately does **not** look at the
    message count — a run is never cut off at a floor, it runs as long as turns
    keep flowing. The timer resets on every new message and while either side is
    speaking, so only a real ``quiet_seconds`` gap of nothing ends the call.

    Parks until the first non-empty turn: a call where nobody ever spoke is the
    ``no_conversation`` monitor's condition, and this backstop firing first
    mislabeled dead calls as merely settled.
    """
    last_signature: tuple[tuple[str, str], ...] | None = None
    stable_since: float | None = None
    loop = asyncio.get_running_loop()
    while True:
        messages = _session_messages(session)
        signature = tuple((message["role"], message["content"]) for message in messages)
        if not any(message["content"] for message in messages):
            last_signature = signature
            stable_since = None
            await asyncio.sleep(0.1)
            continue
        now = loop.time()
        # A tool call the world holds keeps the target working in silence: the wait starts again once it is answered.
        participant_busy = _either_side_busy(session) or _target_held()
        floor, _ = _turn_requirements(min_turn_messages)
        # Far enough in for the measured window to beat the fixed one. A third of the floor is a
        # threshold, not a derived figure: enough turns to have timed a reply, well short of done.
        spoken = [message for message in messages if message["content"]]
        # After the caller's turn the agent owes a reply; a slower one than any so far is not an ending.
        settled = (
            min_turn_messages > 0
            and spoken[-1]["role"] != _CALLER
            and _turns_from_each_side(messages) >= max(2, floor // 3)
        )
        effective_quiet = (
            _settled_silence_window(
                _observed_agent_reply_seconds(messages), quiet_seconds
            )
            if settled
            else quiet_seconds
        )
        if participant_busy:
            stable_since = None
        elif stable_since is None or signature != last_signature:
            stable_since = now
        elif now - stable_since >= effective_quiet:
            return
        last_signature = signature
        await asyncio.sleep(0.1)


async def _wait_for_conversation_never_started(
    session: AgentSession,
    *,
    timeout_seconds: float,
) -> None:
    """Completes only when no non-empty turn has ever been committed; parks
    forever (until cancelled) once the conversation has actually started."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        if any(message["content"] for message in _session_messages(session)):
            await asyncio.Event().wait()
        await asyncio.sleep(0.5)


def _voicemail_tone_style() -> str:
    """The style whose tone this call plays; empty for a person, and for a full mailbox by design."""
    if not _answered_by_voicemail():
        return ""
    style = (
        os.environ.get("HARNESS_VOICEMAIL_STYLE", "").strip().lower()
        or _DEFAULT_VOICEMAIL_STYLE
    )
    return style if style in _VOICEMAIL_TONE_BY_STYLE else ""


# Clips are recorded at wildly different levels; each is scaled to the office clip's loudness,
# the level the volume above was tuned against.
_BED_RMS: dict[str, float] = {}


def _rms(pcm: bytes) -> float:
    samples = array.array("h", pcm)
    return (
        math.sqrt(sum(sample * sample for sample in samples) / len(samples))
        if samples
        else 0.0
    )


async def _bed_rms(path: str, key: str = "") -> float:
    """Root-mean-square level of up to twenty seconds of a clip, as the mixer will receive it."""
    key = key or path
    if key not in _BED_RMS:
        chunks, count = [], 0
        frames = audio_frames_from_file(path)
        try:
            async for frame in frames:
                chunks.append(bytes(frame.data))
                count += frame.samples_per_channel
                if count >= _BACKGROUND_MIXER_RATE * 20:
                    break
        finally:
            await frames.aclose()
        _BED_RMS[key] = await asyncio.to_thread(_rms, b"".join(chunks))
    return _BED_RMS[key]


async def _bed_gain(clip: Any, source: str = "") -> float:
    """The factor that brings a clip to the office clip's loudness, or 1.0 when either is unreadable."""
    try:
        path = clip.path() if isinstance(clip, BuiltinAudioClip) else str(clip)
        reference = await _bed_rms(
            BuiltinAudioClip.OFFICE_AMBIENCE.path(), "OFFICE_AMBIENCE"
        )
        level = await _bed_rms(path, source)
    except Exception:
        logger.warning("background clip level not measured", exc_info=True)
        return 1.0
    return reference / level if reference and level else 1.0


def _downloaded_audio(source: str) -> str | None:
    """A local copy of a remote audio file, or None: a call heard in the clear beats a dropped one."""
    import tempfile
    import urllib.request

    try:
        suffix = ".mp3" if ".mp3" in source else ".ogg" if ".ogg" in source else ".wav"
        with urllib.request.urlopen(source, timeout=15) as response:
            data = response.read()
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        handle.write(data)
        handle.close()
        return handle.name
    except Exception:
        return None


def _frame_at_mixer_rate(frame: "rtc.AudioFrame") -> "rtc.AudioFrame":
    """The same audio at the mixer's rate, which reinterprets rather than resamples what it is given."""
    if frame.sample_rate == _BACKGROUND_MIXER_RATE:
        return frame
    resampler = _MIXER_RESAMPLERS.get((frame.sample_rate, frame.num_channels))
    if resampler is None:
        resampler = PCMResampler(
            from_rate=frame.sample_rate,
            to_rate=_BACKGROUND_MIXER_RATE,
            channels=frame.num_channels,
        )
        _MIXER_RESAMPLERS[(frame.sample_rate, frame.num_channels)] = resampler
    converted = resampler.convert(bytes(frame.data))
    return rtc.AudioFrame(
        data=converted,
        sample_rate=_BACKGROUND_MIXER_RATE,
        num_channels=frame.num_channels,
        samples_per_channel=len(converted) // (2 * frame.num_channels),
    )


async def _stream_at_mixer_rate(frames: AsyncIterable[Any]) -> AsyncIterator[Any]:
    """A voice's audio at the mixer's rate. The mixer reinterprets what it is given, so a voice made at
    another rate would play fast and high. One resampler per stream, as its state carries between frames."""
    resampler = None
    async for frame in frames:
        if frame.sample_rate == _BACKGROUND_MIXER_RATE:
            yield frame
            continue
        resampler = resampler or PCMResampler(
            from_rate=frame.sample_rate,
            to_rate=_BACKGROUND_MIXER_RATE,
            channels=frame.num_channels,
        )
        converted = resampler.convert(bytes(frame.data))
        if converted:
            yield rtc.AudioFrame(
                data=converted,
                sample_rate=_BACKGROUND_MIXER_RATE,
                num_channels=frame.num_channels,
                samples_per_channel=len(converted) // (2 * frame.num_channels),
            )


def _tone_frame(hz: float, seconds: float) -> "rtc.AudioFrame":
    """One frame of sine, faded in and out: a burst at full amplitude clicks and a detector hears the click."""
    total = int(_BACKGROUND_MIXER_RATE * seconds)
    fade = max(1, int(_BACKGROUND_MIXER_RATE * 0.01))
    samples = array.array("h")
    for index in range(total):
        gain = min(1.0, index / fade, (total - index) / fade)
        samples.append(
            int(
                32767
                * 0.9
                * gain
                * math.sin(2 * math.pi * hz * index / _BACKGROUND_MIXER_RATE)
            )
        )
    return rtc.AudioFrame(
        data=samples.tobytes(),
        sample_rate=_BACKGROUND_MIXER_RATE,
        num_channels=1,
        samples_per_channel=total,
    )


def _with_voice(tts_config: Any, voice: str, **delivery: Any) -> Any:
    """This TTS setting in another voice. Deepgram encodes the voice in the model name (``aura-*``)."""
    field = "model" if tts_config.provider == "deepgram" else "voice"
    return tts_config.model_copy(update={field: voice, **delivery})


def _bound_call_actors() -> dict[str, Any]:
    """The speaking actors this call carries and the limits in force; set per scenario by the call runner, as
    `{"voices": [...], "limits": {...}}` (a bare list is voices with the default limits)."""
    try:
        bound = json.loads(os.environ.get(ACTOR_VOICES_ALIAS, "") or "[]")
    except ValueError:
        return {"voices": [], "limits": None, "actions_file": None}
    if isinstance(bound, list):
        bound = {"voices": bound, "limits": None}
    if not isinstance(bound, dict):
        return {"voices": [], "limits": None, "actions_file": None}
    voices = bound.get("voices")
    limits = bound.get("limits")
    actions = bound.get("actions_file")
    return {
        "voices": [one for one in voices if isinstance(one, dict)] if isinstance(voices, list) else [],
        "limits": limits if isinstance(limits, dict) else None,
        "actions_file": actions if isinstance(actions, str) and actions else None,
    }


def _action_reporter(path: str | None) -> Callable[[dict[str, Any]], None] | None:
    """Where an actor's decided action goes: one JSON line in the file the run reads during the call. The run, which
    holds the trial's token, sends it through the world's door; this process never does."""
    if not path:
        return None

    def report(action: dict[str, Any]) -> None:
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(action, default=str) + "\n")
        except OSError:
            logger.warning("an actor's action could not be handed to the run")

    return report


def _bound_call_actor_voices() -> list[dict[str, Any]]:
    """The speaking actors this call carries; set per scenario by the call runner."""
    return _bound_call_actors()["voices"]


def _answered_by_voicemail() -> bool:
    """Whether a mailbox answered rather than a person; set per scenario by the call runner."""
    return os.environ.get("HARNESS_ANSWERED_BY", "").strip().lower() == "voicemail"


def _target_has_started(session: Any) -> bool:
    """Whether the target has begun the opening turn, even if it has not committed yet."""
    if getattr(session, "user_state", None) == "speaking":
        return True
    return any(
        message["role"] == _TARGET and message["content"]
        for message in _session_messages(session)
    )


def _is_opening_preamble(transcript: str) -> bool:
    """Whether an initial phone utterance is a non-interactive legal disclosure.

    Keep this deliberately narrow: it only runs on the target's first
    authoritative utterance, and requires both a call/conversation noun and a
    recording/monitoring term. A normal greeting that happens to mention a
    recording later in the call is therefore never swallowed.
    """
    normalized = " ".join(transcript.casefold().split())
    if not normalized or "?" in normalized or len(normalized.split()) > 40:
        return False
    subject = any(word in normalized for word in ("call", "conversation"))
    disclosure = any(
        phrase in normalized
        for phrase in (
            "being recorded",
            "be recorded",
            "is recorded",
            "recording this",
            "being monitored",
            "be monitored",
            "is monitored",
        )
    )
    return subject and disclosure


def _is_opening_preamble_continuation(transcript: str) -> bool:
    """Whether a tiny concurrently-opened stream is residue from a disclosure."""
    normalized = " ".join(transcript.casefold().split()).strip(" .,!;:")
    if not normalized or "?" in transcript or len(normalized.split()) > 3:
        return False
    return all(
        word
        in {
            "it",
            "this",
            "call",
            "conversation",
            "recorded",
            "recording",
            "monitored",
            "monitoring",
            "for",
            "quality",
            "training",
            "purposes",
            "security",
        }
        for word in normalized.split()
    )


def _is_opening_followup_stream(
    *,
    opening_turn: bool,
    opening_transcription_classified: asyncio.Event,
    opening_preamble_detected: asyncio.Event,
) -> bool:
    """Whether a newly opened target stream is the post-disclosure greeting."""
    return (
        not opening_turn
        and opening_transcription_classified.is_set()
        and opening_preamble_detected.is_set()
    )


async def _open_after_opening_preamble(
    customer_agent: Any,
    *,
    timeout_seconds: float,
    preamble_detected: asyncio.Event,
    preamble_audio_finished: asyncio.Event | None = None,
    target_started: asyncio.Event,
) -> None:
    """Re-arm the four-second opening race after a legal disclosure.

    Speech onset still wins. Once the real greeting starts, normal LiveKit
    end-of-turn handling waits for it to finish before generating the reply.
    """
    await preamble_detected.wait()
    # The authoritative text stream can arrive ahead of synchronized audio
    # playback. Anchor the renewed grace period to the actual speech->listening
    # transition, otherwise a two-second disclosure consumes half of the four
    # seconds and the fallback can still collide with a delayed greeting.
    if preamble_audio_finished is not None:
        await preamble_audio_finished.wait()
    try:
        await asyncio.wait_for(target_started.wait(), timeout=timeout_seconds)
        return
    except asyncio.TimeoutError:
        pass
    if target_started.is_set():
        return
    logger.warning(
        "no greeting after opening preamble for %ss; the simulated person opens instead",
        timeout_seconds,
    )
    try:
        customer_agent.open_conversation()
    except Exception:  # noqa: BLE001 - a call that cannot be opened is the case's own failure
        logger.warning(
            "the simulated person could not open after preamble", exc_info=True
        )


async def _open_if_nobody_speaks_first(
    session: AgentSession,
    customer_agent: Any,
    *,
    timeout_seconds: float,
    target_started: asyncio.Event | None = None,
) -> None:
    """Have the simulated person open the conversation when the other side never does.

    Only for a call the target was supposed to start. The deadline is cancelled at speech onset,
    not after a transcript commits: a target that begins at 3.9 seconds may speak for as long as
    needed. Normal end-of-turn handling then decides when the simulator replies.
    """
    if _target_has_started(session):
        if target_started is not None:
            target_started.set()
        return

    if target_started is not None:
        try:
            await asyncio.wait_for(target_started.wait(), timeout=timeout_seconds)
            return
        except asyncio.TimeoutError:
            pass
    else:
        # Compatibility path for callers without session event wiring. Check the live speech state
        # frequently; history alone is too late because LiveKit commits a turn after speech ends.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while loop.time() < deadline:
            if _target_has_started(session):
                return
            await asyncio.sleep(min(0.02, max(0.0, deadline - loop.time())))

    # Resolve the boundary race in the target's favour. There is intentionally no await between
    # this final check and opening the simulator, so another coroutine cannot interleave them.
    if (target_started is not None and target_started.is_set()) or _target_has_started(
        session
    ):
        return
    logger.warning(
        "no first turn after %ss; the simulated person opens instead", timeout_seconds
    )
    try:
        customer_agent.open_conversation()
    except Exception:  # noqa: BLE001 - a call that cannot be opened is the case's own failure
        logger.warning("the simulated person could not open the call", exc_info=True)


async def _wait_for_agent_first_silence(
    session: AgentSession,
    *,
    timeout_seconds: float,
) -> None:
    last_signature: tuple[tuple[str, str], ...] = ()
    last_change = asyncio.get_running_loop().time()
    while True:
        messages = _session_messages(session)
        signature = tuple((message["role"], message["content"]) for message in messages)
        # A turn lands in history only after its TTS finishes, so an in-flight utterance longer
        # than the timeout must count as activity -- and so must an agent that is still thinking,
        # or the caller opens over the top of a reply that was on its way.
        if signature != last_signature or _either_side_busy(session):
            last_signature = signature
            last_change = asyncio.get_running_loop().time()
        roles = {message["role"] for message in messages if message["content"]}
        if {"user", "assistant"}.issubset(
            roles
        ) and asyncio.get_running_loop().time() - last_change >= timeout_seconds:
            return
        await asyncio.sleep(0.1)


def _session_messages(session: AgentSession) -> list[dict[str, Any]]:
    """Return normalized transcript messages with real per-item speech timing.

    Each dict carries:
      role, content: str
      started_speaking_at, stopped_speaking_at: float | None
          Real audio timing from ``ChatMessage.metrics`` (seconds since epoch).
          See livekit.agents.llm.chat_context.MetricsReport.
      created_at: float
          Fallback wall-clock stamp from ``ChatMessage.created_at`` (used when
          the metrics timestamps are missing, e.g. text-only turns).
      interrupted: bool
      e2e_latency: float | None
          Agent-side turn latency, when reported by LiveKit.

    Downstream code turns these into millisecond offsets so the platform can
    recompute WPM, talk-ratio and interruption counts with real overlap data.
    """
    messages: list[dict[str, Any]] = []
    for item in session.history.items:
        if getattr(item, "type", None) != "message":
            continue
        role = getattr(item, "role", None)
        text = getattr(item, "text_content", None)
        if role is None or text is None:
            continue
        interrupted = bool(getattr(item, "interrupted", False))
        created_at = float(getattr(item, "created_at", 0.0) or 0.0)
        metrics = getattr(item, "metrics", None) or {}
        started_speaking_at = _maybe_float(metrics.get("started_speaking_at"))
        stopped_speaking_at = _maybe_float(metrics.get("stopped_speaking_at"))
        e2e_latency = _maybe_float(metrics.get("e2e_latency"))
        current: dict[str, Any] = {
            "role": str(role),
            "content": str(text),
            "created_at": created_at,
            "started_speaking_at": started_speaking_at,
            "stopped_speaking_at": stopped_speaking_at,
            "interrupted": interrupted,
            "e2e_latency": e2e_latency,
        }
        if messages and messages[-1]["role"] == current["role"]:
            previous = messages[-1]
            previous_text = previous["content"]
            if current["content"].startswith(previous_text):
                # Newer emission extends the previous partial — keep the
                # earliest start we saw, adopt the latest stop.
                current["started_speaking_at"] = (
                    previous.get("started_speaking_at")
                    or current["started_speaking_at"]
                )
                current["created_at"] = previous["created_at"] or created_at
                messages[-1] = current
            elif previous_text.startswith(current["content"]):
                previous["interrupted"] = previous.get("interrupted") or interrupted
                previous["stopped_speaking_at"] = (
                    previous.get("stopped_speaking_at")
                    or current["stopped_speaking_at"]
                )
            elif previous.get("interrupted") or interrupted:
                previous["content"] = f"{previous_text} {current['content']}".strip()
                previous["interrupted"] = interrupted
                previous["stopped_speaking_at"] = current[
                    "stopped_speaking_at"
                ] or previous.get("stopped_speaking_at")
            else:
                messages.append(current)
            continue
        messages.append(current)
    return messages


def _maybe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _canonical_report_messages(session: AgentSession) -> list[dict[str, Any]]:
    """Emit report messages with roles remapped to the test-agent perspective.

    LiveKit reports our simulator as ``assistant`` and the target agent as
    ``user`` (the SDK connects with role ``agent``); we swap those so the
    downstream platform sees:
      role="user"      → simulator / customer
      role="assistant" → agent-under-test
    which matches the CallTranscript convention.

    Timing anchors (``started_speaking_at`` / ``stopped_speaking_at``) travel
    through unchanged so the platform can derive ms offsets.
    """
    role_map = {"assistant": "user", "user": "assistant"}
    messages: list[dict[str, Any]] = []
    for source in _session_messages(session):
        content = source["content"]
        if source["role"] == "assistant" and isinstance(content, str):
            content = " ".join(_DELIVERY_MARKUP.sub(" ", content).split())
        messages.append(
            {
                "role": role_map.get(source["role"], source["role"]),
                "content": content,
                "created_at": source.get("created_at"),
                "started_speaking_at": source.get("started_speaking_at"),
                "stopped_speaking_at": source.get("stopped_speaking_at"),
                "interrupted": source.get("interrupted", False),
                "e2e_latency": source.get("e2e_latency"),
            }
        )
    return messages


def _merge_captured_target_turns(
    messages: list[dict[str, Any]],
    captured_target_turns: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Restore native target-turn timing, and append any target turn that never
    reached the session history.

    Native target turns are fed to the simulator via ``generate_reply(
    user_input=text)`` — a text input with no audio metrics — so their report
    entries carry a start but no ``stopped_speaking_at``: zero-duration turns
    that leave bot WPM, latency, and talk-ratio unpopulated. Each captured turn
    carries receiver-side wall-clock timing (see ``_forward_target_transcription``);
    here we (a) patch it onto the matching ``assistant`` turns missing a real
    stop, and (b) append the trailing turn delivered after the simulator drained
    ("speech scheduling is paused"). One turn can arrive as several partial or
    extended emissions, so match by containment and aggregate min-start/max-stop.
    Only populated by the native transcription handler — VAPI/Retell are untouched.
    """
    if not captured_target_turns:
        return messages

    def _matching(text: str) -> list[dict[str, Any]]:
        result = []
        for captured in captured_target_turns:
            cap_text = (captured.get("content") or "").strip()
            if cap_text and (text in cap_text or cap_text in text):
                result.append(captured)
        return result

    # (a) Fill timing onto existing assistant turns that lack a real stop; never
    #     override genuine audio metrics if livekit-agents ever populates them.
    for message in messages:
        if message.get("role") != "assistant":
            continue
        text = (message.get("content") or "").strip()
        if not text:
            continue
        started = message.get("started_speaking_at")
        stopped = message.get("stopped_speaking_at")
        if (
            isinstance(started, (int, float))
            and isinstance(stopped, (int, float))
            and stopped > started
        ):
            continue
        matched = _matching(text)
        starts = [
            c["started_speaking_at"]
            for c in matched
            if isinstance(c.get("started_speaking_at"), (int, float))
        ]
        stops = [
            c["stopped_speaking_at"]
            for c in matched
            if isinstance(c.get("stopped_speaking_at"), (int, float))
        ]
        if starts:
            message["started_speaking_at"] = min(starts)
            if not isinstance(message.get("created_at"), (int, float)):
                message["created_at"] = min(starts)
        if stops:
            message["stopped_speaking_at"] = max(stops)

    # (b) Append target turns that never reached the report at all.
    assistant_texts = [
        (m.get("content") or "").strip()
        for m in messages
        if m.get("role") == "assistant" and m.get("content")
    ]

    def _already_present(text: str) -> bool:
        return any(text in existing or existing in text for existing in assistant_texts)

    last_ts = 0.0
    for m in messages:
        for key in ("stopped_speaking_at", "started_speaking_at", "created_at"):
            value = m.get(key)
            if isinstance(value, (int, float)) and value > last_ts:
                last_ts = value

    merged = list(messages)
    for offset, captured in enumerate(captured_target_turns, start=1):
        text = (captured.get("content") or "").strip()
        if not text or _already_present(text):
            continue
        started = captured.get("started_speaking_at")
        if not isinstance(started, (int, float)):
            started = (last_ts + offset) if last_ts else None
        stopped = captured.get("stopped_speaking_at")
        if not isinstance(stopped, (int, float)):
            stopped = started
        merged.append(
            {
                "role": "assistant",
                "content": text,
                "created_at": started,
                "started_speaking_at": started,
                "stopped_speaking_at": stopped,
                "interrupted": False,
                "e2e_latency": None,
            }
        )
        assistant_texts.append(text)
    return merged


def _append_uncommitted_stt_tail(
    messages: list[dict[str, Any]], final_segments: list[str]
) -> list[dict[str, Any]]:
    """Append the target's final STT segments that no committed turn contains.

    The simulator's STT commits each target turn as the concatenation of its final
    segments. A segment that turns final while the session is closing starts a turn
    that never ends, so livekit-agents never commits it and the target's last words
    vanish. Only the segments left after every committed target word is matched in
    order are appended; any divergence leaves the transcript untouched.
    """

    def words(text: str) -> list[str]:
        return re.findall(r"[\w']+", text.lower())

    committed = [
        word
        for message in messages
        if message.get("role") == "assistant"
        for word in words(message.get("content") or "")
    ]
    covered = 0
    for index, segment in enumerate(final_segments):
        if covered == len(committed):
            tail = " ".join(final_segments[index:])
            break
        expected = words(segment)
        if committed[covered : covered + len(expected)] != expected:
            return messages
        covered += len(expected)
    else:
        return messages
    logger.info(
        "target_stt_tail_restored segments=%d words=%d",
        len(final_segments) - index,
        len(words(tail)),
    )
    merged = list(messages)
    if merged and merged[-1].get("role") == "assistant":
        merged[-1] = {**merged[-1], "content": f"{merged[-1]['content']} {tail}".strip()}
    else:
        merged.append(
            {
                "role": "assistant",
                "content": tail,
                "created_at": None,
                "started_speaking_at": None,
                "stopped_speaking_at": None,
                "interrupted": False,
                "e2e_latency": None,
            }
        )
    return merged


def _caller_never_spoke(messages: list[dict[str, Any]]) -> bool:
    """Whether the simulated caller's turns exist as text with no audio behind them.

    Speech synthesis that fails still leaves the caller's line in the transcript, so a mute
    simulator and a silent agent produce the same stall unless the missing audio is read directly.
    """

    def timed(message: dict[str, Any]) -> bool:
        return isinstance(message.get("started_speaking_at"), (int, float))

    spoken = [
        message
        for message in messages
        if message.get("role") == "user" and (message.get("content") or "").strip()
    ]
    if not spoken or any(timed(message) for message in spoken):
        return False
    # Only the agent's turns carrying timing makes the caller's missing timing evidence of
    # silence rather than a transcript that simply does not record when anyone spoke.
    return any(
        timed(message) for message in messages if message.get("role") == "assistant"
    )


_AGENT_ENDED_REASONS = frozenset(
    {
        "assistant-ended-call",
        "assistant-ended-call-after-message-spoken",
        "assistant-ended-call-with-hangup-task",
        "assistant-forwarded-call",
        "assistant-said-end-call-phrase",
        "agent_hangup",
    }
)
_AGENT_ENDING_TOOLS = frozenset({"endcall", "transfercall"})
_END_CALL_TOOLS = frozenset({"endcall"})


def _recover_successful_provider_end_call(
    outcome: _CaseOutcome,
    provider_summary: EvidenceSourceSummary,
) -> None:
    """Keep a clean provider hangup separate from scenario correctness.

    Retell can disconnect immediately after its ``end_call`` tool succeeds, before the final
    synthesized farewell is committed into LiveKit's transcript.  A minimum-turn guard may have
    provisionally classified that as an incomplete conversation.  Provider evidence is the
    authoritative lifecycle signal here: promote the call to completed and let scenario checks
    report any business-goal failure.  Requiring both roles protects genuine mute/no-conversation
    failures from being hidden by a malformed provider trace.
    """
    if outcome.failure is None or outcome.failure.code not in {
        "insufficient_conversation",
        "target_disconnected",
        "room_disconnected",
    }:
        return
    if not _has_role_alternation(outcome.messages):
        return
    if not _provider_reports_agent_ending(provider_summary.metadata):
        return
    outcome.status = TestCaseStatus.COMPLETED
    outcome.failure = None
    outcome.metadata["provider_end_call_recovered"] = True


def _provider_reports_agent_ending(metadata: dict[str, Any]) -> bool:
    reason = (
        str(metadata.get("ended_reason") or metadata.get("end_reason") or "")
        .strip()
        .lower()
    )
    if reason in _AGENT_ENDED_REASONS:
        return True
    unfinished = _caller_or_unfinished_transfer(reason)
    if "transfer" in reason and not unfinished:
        return True
    calls = metadata.get("tool_calls")
    if not isinstance(calls, list):
        return False
    ending_tools = _END_CALL_TOOLS if unfinished else _AGENT_ENDING_TOOLS
    return any(
        isinstance(call, dict)
        and call.get("ok") is not False
        and any(
            str(call.get(field) or "").strip().lower().replace("_", "") in ending_tools
            for field in ("name", "type")
        )
        for call in calls
    )


def _caller_or_unfinished_transfer(reason: str) -> bool:
    return reason.startswith(("customer", "user")) or any(
        word in reason for word in ("cancel", "fail", "error")
    )


def _reconcile_provider_observation(
    outcome: _CaseOutcome,
    provider_summary: EvidenceSourceSummary,
) -> None:
    """Recover provider-native speech and deterministic target tool failures."""
    raw_messages = provider_summary.metadata.get("messages")
    provider_messages: list[dict[str, Any]] = []
    if isinstance(raw_messages, list):
        for raw in raw_messages:
            if not isinstance(raw, dict):
                continue
            role = str(raw.get("role") or "").strip().lower()
            content = str(raw.get("content") or "").strip()
            if role not in {"user", "assistant"} or not content:
                continue
            provider_messages.append(dict(raw))
    if provider_messages and not outcome.messages:
        outcome.messages = provider_messages
        outcome.transcript = "\n".join(
            f"{message['role']}: {message['content']}" for message in provider_messages
        )
        outcome.metadata["provider_transcript_recovered"] = True

    calls = provider_summary.metadata.get("tool_calls")
    failed_call = (
        next(
            (
                call
                for call in calls
                if isinstance(call, dict)
                and call.get("ok") is False
                and str(call.get("type") or "").lower() != "end_call"
            ),
            None,
        )
        if isinstance(calls, list)
        else None
    )
    if failed_call is None or outcome.failure is None:
        return
    if outcome.failure.code not in {
        "insufficient_conversation",
        "target_disconnected",
        "room_disconnected",
        "no_conversation",
        "conversation_stalled",
        "conversation_silence_timeout",
    }:
        return
    name = str(failed_call.get("name") or "unknown")
    error = str(failed_call.get("error") or "tool call failed")
    if len(error) > 500:
        error = error[:500]
    outcome.status = TestCaseStatus.FAILED
    outcome.failure = SimulationFailure(
        stage=FailureStage.RUNNING,
        code="target_agent_tool_failed",
        message=f"Target agent tool {name!r} failed: {error}",
        retryable=False,
        provider=str(provider_summary.metadata.get("provider") or "provider"),
        details={
            "tool_name": name,
            "provider_end_reason": str(
                provider_summary.metadata.get("end_reason") or ""
            ),
        },
    )
    outcome.metadata["provider_tool_failure_attributed"] = True


def _turn_requirements(min_turn_messages: int) -> tuple[int, bool]:
    """The turn floor and whether alternation is required: a mailbox is held to its greeting alone."""
    if _answered_by_voicemail():
        return min(min_turn_messages, _VOICEMAIL_MIN_TURN_MESSAGES), False
    return min_turn_messages, True


def _has_role_alternation(messages: list[dict[str, Any]]) -> bool:
    roles = {msg.get("role") for msg in messages if msg.get("content")}
    return "user" in roles and "assistant" in roles


def _turns_from_each_side(messages: list[dict[str, Any]]) -> int:
    """How many turns the quieter speaker took; a total is inflated by one side's own filler."""
    spoken = [msg for msg in messages if msg.get("content")]
    return min(
        sum(1 for msg in spoken if msg.get("role") == "assistant"),
        sum(1 for msg in spoken if msg.get("role") == "user"),
    )


# Two unanswered turns: one can be the caller finishing a thought, two means nobody is replying.
_QUIET_AFTER_UNANSWERED_TURNS = 2


def _target_has_gone_quiet(messages: list[dict[str, Any]]) -> bool:
    """Whether the agent has stopped replying, so the floor can never be reached honestly.

    The floor counts messages, and the caller's own turns count toward it, so a caller that is
    refused the tool talks to fill the silence and eventually buys its own permission. That is the
    opposite of what the floor is for. When the agent has spoken and then stopped, the caller is
    allowed to hang up instead.
    """
    spoken = [message for message in messages if message.get("content")]
    if not any(message.get("role") == "assistant" for message in spoken):
        return False
    trailing = 0
    for message in reversed(spoken):
        if message.get("role") != "user":
            break
        trailing += 1
    return trailing >= _QUIET_AFTER_UNANSWERED_TURNS


_TARGET_ENDED_STOP_REASONS = frozenset(
    {"target_disconnected", "room_disconnected", "provider_disconnected"}
)


_STALLED = frozenset({"conversation_stalled", "conversation_silence_timeout"})
# The only endings a missing reply explains: the call stalled or ran out of time.
_UNANSWERED = _STALLED | {"timeout"}


def _text_rehearsal_end(
    outcome: "_CaseOutcome | None",
    *,
    stop_reason: str | None,
    replied: bool,
    caller_lines: CallerLineSender | None,
) -> "_CaseOutcome | None":
    """A text-rehearsal call's own ending. No reply to any line of ours is not the agent failing
    the scenario, and retrying cannot change it. A line of ours that was lost before the agent
    answered, or before it stalled, is our failure and can be tried again. Any other ending, and
    a call where no line of ours went out, keeps the usual ending, as on a spoken call."""
    if outcome is not None or stop_reason not in _UNANSWERED:
        return outcome
    if not caller_lines or not (caller_lines.sent or caller_lines.errors):
        return outcome
    sent = str(caller_lines.sent)
    errors = caller_lines.errors
    if errors and (not replied or stop_reason in _STALLED):
        return _failure_outcome(
            TestCaseStatus.FAILED,
            FailureStage.RUNNING,
            LINE_NOT_SENT,
            line_not_sent_message(errors),
            retryable=True,
            details={"caller_lines_sent": sent, "caller_line_errors": ",".join(errors)},
        )
    if replied:
        return None
    words = ONE_ANSWER_MESSAGE if caller_lines.answered_once() else NO_REPLY_MESSAGE
    return _failure_outcome(
        TestCaseStatus.FAILED,
        FailureStage.RUNNING,
        NO_REPLY,
        f"{words} Lines of ours sent: {sent}.",
        details={"caller_lines_sent": sent},
    )


def _note_target_state(
    caller_lines: CallerLineSender, target: Any, changed, participant
) -> None:
    """Passes each change of the agent's published state to our caller's lines (heard by event)."""
    if target is not None and participant.identity == target.identity:
        if AGENT_STATE_ATTRIBUTE in changed:
            caller_lines.note_state(changed[AGENT_STATE_ATTRIBUTE])


def _final_messages(
    messages: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    text_rehearsal: bool,
) -> list[dict[str, Any]]:
    """The call's messages with each actor line placed where it was heard; then, in text
    rehearsal, every time removed, so the actors' rows keep their place and no time."""
    merged = with_call_actor_turns(messages, events)
    return without_timings(merged) if text_rehearsal else merged


def _conversation_outcome(
    stop_reason: str,
    messages: list[dict[str, str]],
    *,
    min_turn_messages: int,
    text_rehearsal: bool = False,
) -> _CaseOutcome:
    transcript = "\n".join(
        f"{message['role']}: {message['content']}" for message in messages
    )
    if stop_reason == "user_canceled":
        # Stopped by the person: the call is kept as said up to the stop; the harness reports it as cancelled.
        return _CaseOutcome(
            status=TestCaseStatus.COMPLETED,
            transcript=transcript,
            messages=messages,
            metadata={"stop_reason": stop_reason},
        )
    if (
        stop_reason in _TARGET_ENDED_STOP_REASONS
        and _has_role_alternation(messages)
        and _has_natural_terminal_exchange(messages, target_ended=True)
    ):
        # A provider target can deliberately end a short call before the generated
        # minimum-turn budget (for example, by accepting a caller's request to hang
        # up).  The transport still completed successfully.  Keep call lifecycle
        # separate from business-goal correctness: the scenario checks/evals decide
        # whether ending early was acceptable instead of reporting a false
        # connectivity failure.
        return _CaseOutcome(
            status=TestCaseStatus.COMPLETED,
            transcript=transcript,
            messages=messages,
            metadata={
                "stop_reason": stop_reason,
                "short_terminal_exchange": True,
            },
        )
    if (
        stop_reason == "conversation_silence_timeout"
        and len(messages) >= min_turn_messages
        and _has_role_alternation(messages)
        and _has_natural_terminal_exchange(messages)
    ):
        # Agent-first calls use a short silence watchdog because the tested
        # agent owns the opening turn.  A simulator can occasionally omit its
        # endCall tool even after both sides have clearly closed the call.  Do
        # not turn a fully recorded farewell/transfer into an infrastructure
        # failure merely because the now-idle room remained open.  Evaluation
        # still decides whether the agent actually completed the requested
        # business action.
        return _CaseOutcome(
            status=TestCaseStatus.COMPLETED,
            transcript=transcript,
            messages=messages,
            metadata={
                "stop_reason": stop_reason,
                "terminal_exchange_recovered": True,
            },
        )
    if stop_reason == "timeout":
        return _failure_outcome(
            TestCaseStatus.TIMED_OUT,
            FailureStage.RUNNING,
            "conversation_timeout",
            "Conversation exceeded its deadline",
            transcript=transcript,
            messages=messages,
            retryable=True,
        )
    if (
        stop_reason == "conversation_silence_timeout"
        and not text_rehearsal
        and _caller_never_spoke(messages)
    ):
        # The target sat in real silence because nothing was ever spoken at it. Retrying cannot
        # put a voice back on the line, so fail fast and name the synthesis rather than spending
        # the attempt budget reporting the agent as stalled.
        return _failure_outcome(
            TestCaseStatus.FAILED,
            FailureStage.RUNNING,
            "simulator_tts_silent",
            "Simulated caller produced transcript text but no audio",
            transcript=transcript,
            messages=messages,
            retryable=False,
            details={"stop_reason": stop_reason, "turn_count": str(len(messages))},
        )
    stalled = {
        "conversation_silence_timeout",
        "conversation_stalled",
        "session_closed",
        "no_conversation",
        "monitor_failed",
    }
    if _answered_by_voicemail():
        # Silence after a mailbox greeting is the call's natural end, not a stall.
        stalled.discard("conversation_silence_timeout")
    if stop_reason in stalled:
        code = stop_reason
        message = {
            "conversation_silence_timeout": (
                "Agent-first conversation stalled after it began"
            ),
            "conversation_stalled": (
                "Conversation produced no new speech for the stall deadline"
            ),
            "session_closed": (
                "Conversation session closed before a natural end condition"
            ),
            "no_conversation": (
                "No conversation turns were committed before the inactivity deadline"
            ),
            "monitor_failed": (
                "Conversation end monitoring failed before a natural end condition"
            ),
        }[stop_reason]
        return _failure_outcome(
            TestCaseStatus.FAILED,
            FailureStage.RUNNING,
            code,
            message,
            transcript=transcript,
            messages=messages,
            retryable=True,
        )
    floor, alternation_required = _turn_requirements(min_turn_messages)
    if len(messages) < floor or (
        alternation_required and not _has_role_alternation(messages)
    ):
        code = (
            stop_reason
            if stop_reason in {"target_disconnected", "room_disconnected"}
            else "insufficient_conversation"
        )
        return _failure_outcome(
            TestCaseStatus.FAILED,
            FailureStage.RUNNING,
            code,
            "Conversation ended before the required alternating turns completed",
            transcript=transcript,
            messages=messages,
            retryable=stop_reason
            in {"target_disconnected", "room_disconnected", "session_closed"},
            details={
                "stop_reason": stop_reason,
                "turn_count": str(len(messages)),
                "minimum_turn_count": str(floor),
            },
        )
    return _CaseOutcome(
        status=TestCaseStatus.COMPLETED,
        transcript=transcript,
        messages=messages,
        metadata={"stop_reason": stop_reason},
    )


_TRANSFER_WORD = re.compile(r"\btransfer(?:r(?:ing|ed))?\b")
_TRANSFER_DIRECT_PHRASE = re.compile(
    r"\b(?:transfer|transferring|connect|connecting)\s+(?:you|your\s+call)\b"
)
_TRANSFER_HANDOFF_PHRASE = re.compile(
    _TRANSFER_DIRECT_PHRASE.pattern
    + r"|\btransfer(?:r(?:ing|ed))?\s+(?:(?:the|this)\s+call\s+)?(?:over\s+)?to\b"
    r"|\btransfer(?:ring)?\s+(?:the|this)\s+call\b"
    r"|\btransferring\s+now\b"
    r"|\b(?:be|being|get\s+you|have\s+you)\s+transferred\b"
)
_TRANSFER_HANDOFF_MARKER = re.compile(r"\b(?:now|connect|connecting|please\s+wait)\b")
_TRANSFER_REFUSAL = re.compile(
    r"\b(?:can['\u2019]?t|cannot|can\s+not|unable|not\s+able|won['\u2019]?t)\b"
)


def _is_transfer_handoff(role: str, text: str) -> bool:
    return (
        role == "assistant"
        and _TRANSFER_WORD.search(text) is not None
        and _TRANSFER_HANDOFF_PHRASE.search(text) is not None
        and _TRANSFER_HANDOFF_MARKER.search(text) is not None
    )


def _is_direct_transfer_handoff(role: str, text: str) -> bool:
    return (
        _is_transfer_handoff(role, text)
        and _TRANSFER_DIRECT_PHRASE.search(text) is not None
        and _TRANSFER_REFUSAL.search(text) is None
    )


def _has_natural_terminal_exchange(
    messages: list[dict[str, str]], *, target_ended: bool = False
) -> bool:
    """Recognize only explicit terminal language near the end of a call.

    This deliberately avoids broad sentiment or short-answer heuristics.  A
    normal unanswered question must remain a silence failure.  The two safe
    cases are an explicit farewell, or a transfer handoff followed by the
    caller's acknowledgement.
    """
    tail = [
        (
            str(message.get("role") or "").lower(),
            str(message.get("content") or "").strip().lower(),
        )
        for message in messages[-4:]
        if str(message.get("content") or "").strip()
    ]
    if not tail:
        return False
    farewell_markers = (
        "goodbye",
        "bye",
        "take care",
        "have a great day",
        "have a good day",
        "have a nice day",
        # Natural customer-side completion language.  Provider agents commonly end
        # the room immediately after the caller declines anything further, without
        # producing a separate assistant farewell.  That is a completed transport
        # whose business correctness belongs to evaluation, not an infrastructure
        # failure caused solely by the generated minimum-turn floor.
        "that's everything",
        "that is everything",
        "that's all",
        "that is all",
        "nothing else",
        "cheers",
    )
    if any(marker in text for _role, text in tail for marker in farewell_markers):
        return True

    if target_ended and _is_direct_transfer_handoff(*tail[-1]):
        return True
    for index, (role, text) in enumerate(tail[:-1]):
        if not _is_transfer_handoff(role, text):
            continue
        next_role, acknowledgement = tail[index + 1]
        if next_role == "user" and acknowledgement.rstrip(".! ") in {
            "ok",
            "okay",
            "alright",
            "please do",
            "thank you",
            "thanks",
        }:
            return True
    return False


def _web_bridge_start_failure(
    exc: BaseException, *, provider: str | None = None
) -> _CaseOutcome:
    """The case outcome when a provider's web bridge doesn't start. A cause the bridge marks
    as passing (a rate limit, media servers at capacity, a timeout) can be retried."""
    details = _safe_provider_error_details(exc, operation="web_bridge_start")
    resolved_provider = provider or getattr(exc, "provider", None)
    if (
        isinstance(resolved_provider, str)
        and re.fullmatch(r"[a-z0-9_-]{1,64}", resolved_provider.strip().lower())
    ):
        details.setdefault("provider", resolved_provider.strip().lower())
    return _failure_outcome(
        TestCaseStatus.FAILED,
        FailureStage.PREPARING,
        "web_bridge_start_failed",
        "Failed to start the provider web bridge",
        retryable=bool(getattr(exc, "retryable", False)),
        details=details,
    )


# What a closed session's error was raised by, in the words a person reads.
_SESSION_ERROR_SOURCES = {
    "stt_error": "speech-to-text",
    "tts_error": "text-to-speech",
    "llm_error": "language model",
}


class _SimulatorSessionClosed(Exception):
    """The simulator's own voice session closed before the conversation began.

    livekit-agents closes a session on an unrecoverable STT, TTS or LLM error and records
    that error on its close event. The error's message is never kept: like every error
    here, it may carry a provider's response.

    ``message`` and ``details`` reach the customer, in a receipt or in the report a run
    returns. The message names only the part that failed; the report's details also hold
    the close reason, which part it was and the status. Which plugin it was and the
    cause's class are in ``log_details``, for the log alone. A status is an HTTP status,
    or the code a plugin's websocket closed with.
    """

    def __init__(self, close_event: Any) -> None:
        reason = getattr(close_event, "reason", None)
        details = {"close_reason": str(getattr(reason, "value", reason) or "unknown")}
        log_details = dict(details)
        error = getattr(close_event, "error", None)
        message = "The simulator's voice session closed before the conversation began"
        if error is None:
            message += f" (reason: {details['close_reason']})"
        else:
            error_type = str(getattr(error, "type", "") or type(error).__name__)
            log_details["error_type"] = error_type
            # A type not listed is the library's own name for it: for the log only.
            source = _SESSION_ERROR_SOURCES.get(error_type, "")
            if source:
                details["error_type"] = error_type
            message += f": its {source} failed" if source else " on an error"
            label = str(getattr(error, "label", "") or "")
            if label:
                log_details["error_label"] = label
            cause = getattr(error, "error", None)
            if cause is not None:
                log_details["cause"] = type(cause).__name__
                status = getattr(cause, "status_code", None)
                if isinstance(status, int) and status > 0:
                    details["status_code"] = log_details["status_code"] = str(status)
        super().__init__(message)
        self.message = message
        self.details = details
        self.log_details = log_details


def _session_room_io(session: Any, close_event: Any | None) -> Any | None:
    """The session's RoomIO, or the error that closed the session.

    livekit-agents drops a session's RoomIO when it closes, and reading ``room_io`` then
    raises RuntimeError ("not started with a room"), which ``getattr``'s default does not
    catch. That error would be reported in place of the one that closed the session.
    """
    if close_event is not None:
        raise _SimulatorSessionClosed(close_event)
    return getattr(session, "room_io", None)


def _failure_outcome(
    status: TestCaseStatus,
    stage: FailureStage,
    code: str,
    message: str,
    *,
    transcript: str = "",
    messages: list[dict[str, str]] | None = None,
    retryable: bool = False,
    details: dict[str, str] | None = None,
) -> _CaseOutcome:
    return _CaseOutcome(
        status=status,
        transcript=transcript,
        messages=messages or [],
        failure=SimulationFailure(
            stage=stage,
            code=code,
            message=message,
            retryable=retryable,
            provider="livekit",
            details=details or {},
        ),
    )


def _record_simulator_setup(
    case_directory: Path,
    *,
    persona: Persona,
    instructions: str,
    llm_config: Any,
    stt_config: Any,
    tts_config: Any,
    turn_handling: Any = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Write the exact prompt and voice settings this call is about to use.

    Reconstructing either one afterwards from a transcript is guesswork, and the simulator's
    prompt is what decides how the caller behaves. Written before the call connects so it
    survives a run that dies mid-conversation.
    """

    def settings(config: Any) -> Any:
        if config is None:
            return None
        for method in ("model_dump", "dict"):
            dump = getattr(config, method, None)
            if callable(dump):
                try:
                    return dump()
                except Exception:  # noqa: BLE001 - never fail a call over logging
                    pass
        return str(config)

    try:
        case_directory.mkdir(parents=True, exist_ok=True)
        (case_directory / "simulator-prompt.txt").write_text(
            instructions or "", encoding="utf-8"
        )
        payload = {
            "persona": settings(persona),
            "simulator_system_prompt": instructions or "",
            "llm": settings(llm_config),
            "stt": settings(stt_config),
            "tts": settings(tts_config),
            "turn_handling": settings(turn_handling),
        }
        payload.update(extra or {})
        (case_directory / "simulator-setup.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
    except Exception as error:  # noqa: BLE001 - logging must never break a run
        logger.warning("could not record simulator setup: %s", error)


def _attach_recordings(
    outcome: _CaseOutcome,
    recorder: RoomRecorder,
    *,
    simulator_identity: str,
    target_identity: str | None,
    target_track_sid: str | None,
    case_directory: Path,
    sample_rate: int,
) -> None:
    simulator_paths = recorder.paths_for_participant(simulator_identity)
    target_paths = (
        recorder.paths_for_participant(
            target_identity,
            track_sid=target_track_sid,
        )
        if target_identity is not None
        else []
    )
    # ``audio_track_sid`` identifies the track used to establish target
    # readiness, but it is not necessarily the track that remains published for
    # the conversation.  Agents using ``BackgroundAudioPlayer`` publish more
    # than one audio track and can replace the initially selected publication.
    # Recording is evidence of the whole participant, so fall back to all of the
    # target participant's tracks instead of silently producing no artifact.
    if target_identity is not None and not target_paths:
        target_paths = recorder.paths_for_participant(target_identity)

    # The simulator normally publishes with ``simulator_identity``.  Retain a
    # conservative fallback for SDKs that expose the local publication under a
    # different participant identity: only use it when there is exactly one
    # non-target publishing participant, so another caller can never be folded
    # into the customer channel accidentally.
    if not simulator_paths:
        non_target_identities = {
            record.participant_identity
            for record in recorder.records
            if record.participant_identity != target_identity
        }
        if len(non_target_identities) == 1:
            simulator_paths = recorder.paths_for_participant(
                next(iter(non_target_identities))
            )
    audio_directory = case_directory / "audio"
    input_path = _collapse_recordings(
        simulator_paths,
        audio_directory / "simulator.wav",
        sample_rate=sample_rate,
    )
    output_path = _collapse_recordings(
        target_paths,
        audio_directory / "target.wav",
        sample_rate=sample_rate,
    )
    combined_path = mix_recordings(
        [path for path in (input_path, output_path) if path is not None],
        audio_directory / "combined.wav",
        sample_rate=sample_rate,
    )
    stereo_path = mix_recordings_stereo(
        [path for path in (input_path,) if path is not None],
        [path for path in (output_path,) if path is not None],
        audio_directory / "stereo.wav",
        sample_rate=sample_rate,
    )
    outcome.audio_input_path = str(input_path) if input_path is not None else None
    outcome.audio_output_path = str(output_path) if output_path is not None else None
    outcome.audio_combined_path = (
        str(combined_path) if combined_path is not None else None
    )
    outcome.audio_stereo_path = str(stereo_path) if stereo_path is not None else None
    outcome.metadata["recording_tracks"] = [
        {
            "participant_identity": record.participant_identity,
            "participant_sid": record.participant_sid,
            "track_sid": record.track_sid,
            "path": str(record.path),
            "start_offset_frames": record.start_offset_frames,
        }
        for record in recorder.records
    ]
    outcome.metadata["recording_diagnostics"] = {
        "simulator_identity": simulator_identity,
        "target_identity": target_identity,
        "target_track_sid": target_track_sid,
        "simulator_track_count": len(simulator_paths),
        "target_track_count": len(target_paths),
        "recorder_error_types": [type(error).__name__ for error in recorder.errors],
    }
    if combined_path is None:
        logger.warning(
            "LiveKit call completed without captured audio tracks",
            extra={
                "simulator_identity": simulator_identity,
                "target_identity": target_identity,
                "target_track_sid": target_track_sid,
                "recorded_track_count": len(recorder.records),
                "recorder_error_types": [
                    type(error).__name__ for error in recorder.errors
                ],
            },
        )
    speech_starts = [
        float(message["started_speaking_at"])
        for message in outcome.messages
        if isinstance(message.get("started_speaking_at"), (int, float))
    ]
    if recorder.recording_started_at is not None and speech_starts:
        outcome.metadata["recording_offset_ms"] = max(
            0,
            round((min(speech_starts) - recorder.recording_started_at) * 1000),
        )


def _collapse_recordings(
    paths: list[Path],
    destination: Path,
    *,
    sample_rate: int,
) -> Path | None:
    if not paths:
        return None
    if len(paths) == 1:
        return paths[0]
    return mix_recordings(paths, destination, sample_rate=sample_rate)


def _target_api_key(target: VoiceProviderTarget | None) -> str | None:
    if target is None:
        return None
    return os.environ.get(target.api_key_env) or None


def _target_evidence_base_url(target: VoiceProviderTarget | None) -> str | None:
    if isinstance(target, VapiTargetConfig):
        return str(target.api_base_url).rstrip("/")
    if isinstance(target, RetellTargetConfig):
        parsed = urlsplit(str(target.api_url))
        return f"{parsed.scheme}://{parsed.netloc}"
    return None


def actor_llm(actor: dict[str, Any], shared: Any, llm_config: Any, collector: Any, build: Any = None) -> Any:
    """A speaking actor's own model when it names one, on the simulator's provider, its calls counted as simulator
    usage like the caller's. Otherwise the caller's model, whose calls the session already counts."""
    named = str(actor.get("model") or "")
    if not named or llm_config is None or named == getattr(llm_config, "model", None):
        return shared
    try:
        own = (build or build_livekit_llm)(llm_config.model_copy(update={"model": named}))
    except Exception:  # noqa: BLE001 - an actor on the caller's model is still played
        logger.warning("actor %s cannot use model %s; it uses the caller's", actor.get("id"), named)
        return shared
    if collector is not None:
        own.on("metrics_collected", collector.collect)
    return own


def _default_simulator_llm_config() -> LLMConfig:
    return LLMConfig(
        provider=os.environ.get("SIMULATOR_LLM_PROVIDER", "openai"),
        model=os.environ.get("SIMULATOR_LLM_MODEL", "gpt-4o-mini"),
        temperature=0.6,
    )


def _resolve_livekit_runtime(
    agent_definition: AgentDefinition,
    runtime: LiveKitSimulatorRuntime | None,
) -> LiveKitSimulatorRuntime:
    if runtime is not None:
        return runtime
    if agent_definition.url is None or not agent_definition.room_name:
        raise ValueError(
            "livekit_runtime_required: provide LiveKitSimulatorRuntime or legacy "
            "AgentDefinition url and room_name"
        )
    return LiveKitSimulatorRuntime(
        url=agent_definition.url,
        room_name=agent_definition.room_name,
        room_mode=agent_definition.room_mode,
    )


def _resolve_room_name(
    runtime: LiveKitSimulatorRuntime,
    *,
    run_id: str,
    test_case_id: str,
    index: int,
    invocation_id: str,
) -> str:
    rendered = runtime.room_name.format(
        run_id=run_id,
        test_case_id=test_case_id,
        index=index,
        invocation_id=invocation_id,
    )
    if runtime.room_mode == "external" or getattr(runtime, "room_name_verbatim", False):
        return rendered
    prefix = _SAFE_ROOM.sub("-", rendered).strip("-._") or "simulation"
    suffix_parts = []
    if invocation_id not in prefix:
        suffix_parts.append(invocation_id)
    if test_case_id not in prefix:
        suffix_parts.append(test_case_id[-12:])
    suffix = "-" + "-".join(suffix_parts) if suffix_parts else ""
    return f"{prefix[: 255 - len(suffix)]}{suffix}"


def _has_room_template(room_name: str) -> bool:
    return any(
        marker in room_name for marker in ("{run_id}", "{test_case_id}", "{index}")
    )


def _api_url(url: str) -> str:
    if url.startswith("wss://"):
        return "https://" + url.removeprefix("wss://")
    if url.startswith("ws://"):
        return "http://" + url.removeprefix("ws://")
    return url


def _remove_room_listener(room: rtc.Room, event: str, listener) -> None:
    try:
        room.off(event, listener)
    except (AttributeError, ValueError):
        logger.debug("LiveKit listener was already removed", extra={"event": event})


class SIPCallEndedError(Exception):
    """The dialed SIP participant left the room before the call was answered."""

    def __init__(self, disconnect_reason: str) -> None:
        super().__init__(disconnect_reason)
        # Surfaces through _safe_provider_error_details as provider_code, e.g.
        # user_unavailable for SIP 480 and user_rejected for SIP 486.
        self.code = disconnect_reason.lower()


async def _dial_sip_participant(
    api_client: api.LiveKitAPI,
    room: rtc.Room,
    request: api.CreateSIPParticipantRequest,
) -> str | None:
    """Place an outbound SIP call and return once the callee answers.

    ``wait_until_answered`` is deliberately not used: LiveKit servers whose
    internal SIP RPC client retries (v1.9.11 uses 3s, 5s and 7s attempt
    deadlines) cancel the ringing INVITE and redial, so a person or a slow line
    never gets long enough to answer. The SIP participant joins the room while
    dialing and reports ``sip.callStatus == "active"`` once answered.
    """
    identity = request.participant_identity
    settled = asyncio.Event()
    ended_reason: list[str] = []
    answered_call_id: list[str] = []

    def check_answered(participant) -> None:
        if (
            participant.identity == identity
            and participant.attributes.get("sip.callStatus") == "active"
        ):
            sip_attr_id = participant.attributes.get("sip.callID")
            if isinstance(sip_attr_id, str) and sip_attr_id.strip():
                answered_call_id.append(sip_attr_id.strip())
            settled.set()

    def on_attributes_changed(_changed, participant) -> None:
        check_answered(participant)

    def on_disconnected(participant) -> None:
        if participant.identity == identity and not settled.is_set():
            ended_reason.append(
                rtc.DisconnectReason.Name(participant.disconnect_reason or 0)
            )
            settled.set()

    listeners = (
        ("participant_connected", check_answered),
        ("participant_attributes_changed", on_attributes_changed),
        ("participant_disconnected", on_disconnected),
    )
    for event, listener in listeners:
        room.on(event, listener)
    try:
        sip_info = await api_client.sip.create_sip_participant(request)
        for participant in list(room.remote_participants.values()):
            check_answered(participant)
        await settled.wait()
    finally:
        for event, listener in listeners:
            _remove_room_listener(room, event, listener)
    if ended_reason:
        raise SIPCallEndedError(ended_reason[0])
    return _connected_call_id(
        getattr(sip_info, "sip_call_id", None),
        answered_call_id[0] if answered_call_id else None,
        getattr(sip_info, "participant_id", None),
        getattr(sip_info, "room_name", None),
    )


async def _close_agent_session(session: AgentSession, *, timeout: float) -> None:
    """Close a session without abandoning teardown on the event loop.

    A shielded, timed-out ``aclose`` used to keep running after the case had
    returned. Repeating that in a soak test accumulated SDK activities until
    the guest process failed. Graceful close gets a bounded opportunity; after
    that, cancel and reap it because room and process teardown are independent.
    """
    close_session = getattr(session, "aclose", None)
    if close_session is None:
        session.shutdown(drain=False)
        return
    close_task = asyncio.create_task(close_session())
    try:
        await asyncio.wait_for(asyncio.shield(close_task), timeout=timeout)
    except asyncio.TimeoutError:
        close_task.cancel()
        try:
            await asyncio.wait_for(close_task, timeout=1.0)
        except (Exception, asyncio.CancelledError):
            if not close_task.done():
                close_task.add_done_callback(_consume_background_task_result)
        raise


def _consume_background_task_result(task: asyncio.Task) -> None:
    try:
        task.result()
    except (Exception, asyncio.CancelledError):
        pass


def _is_not_found(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    return str(getattr(code, "value", code)).lower() in {
        "not_found",
        "404",
    }


def _record_cleanup_error(
    errors: list[str],
    exc: Exception,
    operation: str,
    run_id: str,
    test_case_id: str,
) -> None:
    errors.append(f"{operation}:{type(exc).__name__}")
    logger.error(
        "LiveKit cleanup operation failed",
        exc_info=redacted_exc_info(exc),
        extra={
            "run_id": run_id,
            "test_case_id": test_case_id,
            "operation": operation,
            "exception_type": type(exc).__name__,
        },
    )


_LIVEKIT_INBOUND_TRUNK_ENV = "LIVEKIT_INBOUND_TRUNK_ID"


def _safe_provider_error_details(
    exc: BaseException, *, operation: str
) -> dict[str, object]:
    """Extract sanitized error attributes for report failures.

    Never returns the exception message; only structural fields that are
    known to be safe from LiveKit/Twirp exception classes.
    """

    code = getattr(exc, "code", None)
    code_value = getattr(code, "value", code)
    response = getattr(exc, "response", None)
    status = (
        getattr(exc, "status", None)
        or getattr(exc, "status_code", None)
        or getattr(response, "status_code", None)
    )
    details: dict[str, object] = {
        "operation": operation,
        "exception_type": type(exc).__name__,
    }
    provider_name = getattr(exc, "provider", None)
    if (
        isinstance(provider_name, str)
        and re.fullmatch(r"[a-z0-9_-]{1,64}", provider_name.strip().lower())
    ):
        details["provider"] = provider_name.strip().lower()
    if isinstance(code_value, (str, int)) and re.fullmatch(
        r"[a-z_]{1,64}|[0-9]{3}", str(code_value)
    ):
        details["provider_code"] = code_value
    http_status: int | None = None
    if status is not None:
        try:
            http_status = int(status)
        except (TypeError, ValueError):
            http_status = None
        if http_status is not None and 100 <= http_status <= 599:
            details["http_status"] = http_status
    if http_status in PROVIDER_THROTTLE_STATUS_CODES:
        retry_after_s = getattr(exc, "retry_after_s", None)
        if retry_after_s is None:
            retry_after_s = resolve_provider_retry_after_seconds(
                status=http_status,
                retry_after_s=parse_retry_after_seconds(
                    getattr(response, "headers", None)
                ),
            )
        if isinstance(retry_after_s, int) and not isinstance(retry_after_s, bool):
            details["retry_after_s"] = max(
                0, min(retry_after_s, MAX_PROVIDER_RETRY_AFTER_SECONDS)
            )
    metadata = getattr(exc, "metadata", None)
    if isinstance(metadata, dict):
        for key in ("sip_status_code", "sip-code"):
            try:
                sip_status = int(metadata.get(key))
            except (TypeError, ValueError):
                continue
            if 100 <= sip_status <= 699:
                details["sip_status_code"] = str(sip_status)
                break
    return details


async def _ensure_sip_inbound_dispatch(
    api_client: api.LiveKitAPI,
    *,
    transport: TelephonyTransport,
    room_name: str,
) -> tuple[str, bool]:
    """Return ``(sip_dispatch_rule_id, created_by_sdk)``.

    When ``transport.dispatch_rule_name`` is supplied the SDK verifies
    the rule exists and reuses it. Otherwise the SDK provisions a
    per-run direct rule bound to ``LIVEKIT_INBOUND_TRUNK_ID`` that routes
    incoming calls into ``room_name`` — the same room the local
    simulator has already joined — and returns its id so the caller can
    tear it down.
    """

    existing = await api_client.sip.list_sip_dispatch_rule(ListSIPDispatchRuleRequest())
    if transport.dispatch_rule_name:
        for rule in existing.items:
            if rule.name != transport.dispatch_rule_name:
                continue
            direct = (
                getattr(rule.rule, "dispatch_rule_direct", None) if rule.rule else None
            )
            direct_room = getattr(direct, "room_name", "") if direct is not None else ""
            if not direct_room:
                raise RuntimeError(
                    "sip_inbound_rule_mismatch: "
                    f"{transport.dispatch_rule_name} is not a direct rule"
                )
            if direct_room != room_name:
                raise RuntimeError(
                    "sip_inbound_rule_mismatch: "
                    f"{transport.dispatch_rule_name} targets a different room"
                )
            return rule.sip_dispatch_rule_id, False
        raise RuntimeError(f"sip_inbound_rule_missing: {transport.dispatch_rule_name}")
    trunk_id = os.environ.get(_LIVEKIT_INBOUND_TRUNK_ENV)
    if not trunk_id:
        raise RuntimeError(
            f"sip_inbound_trunk_missing: set {_LIVEKIT_INBOUND_TRUNK_ENV}"
        )
    for rule in existing.items:
        if trunk_id and trunk_id in rule.trunk_ids:
            raise RuntimeError(
                "sip_inbound_route_conflict: existing dispatch rule "
                f"{rule.sip_dispatch_rule_id} already covers this trunk"
            )
    rule_name = f"sim-inbound-{room_name[-24:]}"
    resp = await api_client.sip.create_sip_dispatch_rule(
        CreateSIPDispatchRuleRequest(
            rule=SIPDispatchRule(
                dispatch_rule_direct=SIPDispatchRuleDirect(
                    room_name=room_name,
                ),
            ),
            trunk_ids=[trunk_id],
            hide_phone_number=False,
            name=rule_name,
        )
    )
    return resp.sip_dispatch_rule_id, True


async def _ensure_room_absent(
    api_client: api.LiveKitAPI, room_name: str, *, poll_interval: float = 0.5
) -> int:
    """Make ``room_name`` absent before the caller (re-)creates it.

    The pool's dispatch rule stays live for the whole run, so an inbound call
    can re-create this room between our own delete and our next poll — hence
    the re-delete inside the loop rather than a single delete-then-poll. No
    internal deadline: the caller bounds this with ``asyncio.wait_for``.
    """

    try:
        await api_client.room.delete_room(api.DeleteRoomRequest(room=room_name))
    except Exception as exc:  # noqa: BLE001
        if not _is_not_found(exc):
            raise
    polls = 0
    while True:
        resp = await api_client.room.list_rooms(api.ListRoomsRequest(names=[room_name]))
        polls += 1
        if not resp.rooms:
            return polls
        try:
            await api_client.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception as exc:  # noqa: BLE001
            if not _is_not_found(exc):
                raise
        await asyncio.sleep(poll_interval if polls < 4 else 5.0)


def _unexpected_participants(
    room, *, simulator_identity: str, recorder_identity: str
) -> set[str]:
    return {str(p.identity) for p in room.remote_participants.values()} - {
        simulator_identity,
        recorder_identity,
    }


# LiveKit: the other party's number on a SIP participant (the caller, for an
# inbound call). sip.trunkPhoneNumber is OUR number — never use it.
_SIP_REMOTE_NUMBER_ATTRIBUTE = "sip.phoneNumber"


def _number_digits(value) -> str:
    text = str(value or "")
    if text.startswith("sip:"):
        text = text[len("sip:") :]
        text = text.split("@", 1)[0]
        text = text.split(";", 1)[0]
    return re.sub(r"\D", "", text)


def _caller_matches(attributes, expected: str | None) -> bool | None:
    if not expected:
        return None
    observed = attributes.get(_SIP_REMOTE_NUMBER_ATTRIBUTE) if attributes else None
    if not observed:
        return None
    expected_digits = _number_digits(expected)
    observed_digits = _number_digits(observed)
    if len(expected_digits) < 7 or len(observed_digits) < 7:
        return None
    longer, shorter = (
        (expected_digits, observed_digits)
        if len(expected_digits) >= len(observed_digits)
        else (observed_digits, expected_digits)
    )
    return longer.endswith(shorter)


class _LeasedRoomCallerMismatch(Exception):
    """Module-private: raised by the leased-room caller check (step 4a), caught
    by the case's top-level try so the post-try recordings/evidence/metadata
    block still runs for a call that was billed and answered."""


async def _delete_sip_dispatch_rule(api_client: api.LiveKitAPI, rule_id: str) -> None:
    await api_client.sip.delete_sip_dispatch_rule(
        DeleteSIPDispatchRuleRequest(sip_dispatch_rule_id=rule_id)
    )


async def _collect_provider_evidence(
    *,
    config: ProviderEvidenceConfig,
    transport: TelephonyTransport,
    run_id: str,
    test_case_id: str,
    case_directory: Path,
    started_at: datetime,
    target: _TargetParticipant | None,
    provider_call_id_hint: str | None = None,
    provider_api_key: str | None = None,
    provider_api_base_url: str | None = None,
    termination_source: str | None = None,
) -> tuple[EvidenceSourceSummary | None, list[ArtifactManifestEntry]]:
    call_id_hint = provider_call_id_hint
    caller_phone = transport.sip_number if transport.kind == "sip_outbound" else None
    callee_phone = transport.sip_call_to if transport.kind == "sip_outbound" else None
    if target is not None:
        if call_id_hint is None and config.participant_attribute:
            call_id_hint = target.attributes.get(config.participant_attribute)
        caller_phone = caller_phone or (
            target.attributes.get("sip.from")
            or target.attributes.get("sip.fromUser")
            or target.attributes.get("sip.callerNumber")
        )
        callee_phone = callee_phone or (
            target.attributes.get("sip.to")
            or target.attributes.get("sip.toUser")
            or target.attributes.get("sip.calledNumber")
        )
    context = EvidenceContext(
        run_id=run_id,
        test_case_id=test_case_id,
        case_directory=case_directory,
        started_at=started_at,
        call_id_hint=call_id_hint,
        caller_phone=caller_phone,
        callee_phone=callee_phone,
        termination_source=termination_source,
    )
    try:
        if config.provider == "vapi":
            adapter = VapiEvidenceSource(
                config,
                api_key=provider_api_key,
                api_base_url=provider_api_base_url,
            )
        elif config.provider == "retell":
            adapter = RetellEvidenceSource(
                config,
                api_key=provider_api_key,
                api_base_url=provider_api_base_url,
            )
        else:
            raise ProviderConfigError(
                f"unsupported_provider_evidence: {config.provider}"
            )
    except ProviderConfigError as exc:
        summary = EvidenceSourceSummary(
            source_id=f"{config.provider}:unconfigured",
            adapter=config.provider,
            evidence_class=_EVIDENCE_PROVIDER_REPORTED,
            available=False,
            redactions=["auth", "phone_e164"],
            metadata={"provider": config.provider, "reason": str(exc)},
        )
        return summary, []
    try:
        await adapter.connect(context)
        result: ProviderFetchResult = await adapter.fetch_final()
    except Exception as exc:  # noqa: BLE001 — provider failures are first-class evidence
        logger.warning(
            "Provider evidence adapter failed",
            exc_info=redacted_exc_info(exc),
            extra={
                "provider": config.provider,
                "run_id": run_id,
                "test_case_id": test_case_id,
            },
        )
        summary = EvidenceSourceSummary(
            source_id=f"{config.provider}:error",
            adapter=config.provider,
            evidence_class=_EVIDENCE_PROVIDER_REPORTED,
            available=False,
            redactions=["auth", "phone_e164"],
            metadata={
                "provider": config.provider,
                "reason": "adapter_exception",
                "exception_type": type(exc).__name__,
            },
        )
        return summary, []
    finally:
        try:
            await adapter.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Provider evidence adapter close failed",
                extra={
                    "provider": config.provider,
                    "exception_type": type(exc).__name__,
                },
            )
    return result.summary, result.artifacts


# Import lazily to avoid a module-import cycle with ProviderConfigError above.
from fi.simulate.evidence.base import EvidenceClass as _EvidenceClass  # noqa: E402

_EVIDENCE_PROVIDER_REPORTED = _EvidenceClass.PROVIDER_REPORTED
