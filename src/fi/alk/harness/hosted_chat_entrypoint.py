from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import logging
import os
import re
import signal
import sys
import threading
import time
import traceback
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..providers.agent import (
    _LETTER,
    _QUERY_OR_FRAGMENT,
    _REDACTED,
    _START,
    _URL_BREAKS,
    _redact,
    redact_strings,
)
from . import bundle_author_v2
from .authoring_entrypoint import _load_provider_import_profile, agent_source_kind
from .backends import (
    ASK_TOOL,
    DELEGATE_TOOL,
    ConversationSession,
    SessionSpec,
    resolve,
    tool,
    tool_server,
)
from .catalogue import load_catalogue
from .job import FailureDomain, HarnessFailure, HarnessStage, publish_actors_switch
from .releases import ReleaseError
from .reviewed_build import PIN_FILE, ReviewedBuild, prepare_reviewed_build
from .chat_policy import EffectiveChatPolicy, apply_chat_policy, load_chat_policy
from .dropped import restore_note
from .failure_file import FAILURE_FILE, write_failure_file, write_retryable_timeout_failure
from .handler_child import source_isolation_scope
from .hosted_conversation import (
    _UNAVAILABLE_BUDGET_SECONDS,
    ConversationClient,
    ConversationLeaseEnded,
    ConversationTransportError,
    PENDING_QUESTION,
    PlatformSessionStore,
    cleaned_pending_question,
    load_conversation_capabilities,
)
from .proofs import load_proofs, proof_counts, proof_key
from .privilege import IsolationUnavailable, disable_dumpable, establish_isolation
from .progress import (
    AsyncProgressBridge,
    StepAbandonedError,
    StepGuard,
    StepInFlightError,
    progress_bridge_factory_scope,
    run_blocking_with_progress,
    suite_budget_seconds,
    tool_error_result,
    with_tool_timeout,
)
from .session import (
    ARTIFACT,
    DONE,
    RESULT,
    STAGE_IDLE_TIMEOUT_SECONDS,
    TEXT,
    TOOL,
    Event,
    Stage,
    StageIdleTimeout,
    asking_a_person,
)
from .tools import schema
from .understand import PROVIDER_IMPORT_PROFILE_PATH_ENV
from .understand import load as load_contract
from ..providers.secret_shapes import ChatHold

_NUMBERS = {"type": "array", "items": {"type": "integer"}}
_RANGES = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"from": {"type": "integer"}, "to": {"type": "integer"}},
        "required": ["from", "to"],
    },
}
# Commands that steer the conversation rather than say something to it.
_NOT_MESSAGES = {"interrupt", "cancel_operation", "user_response", "approval"}
_PENDING_QUESTION = PENDING_QUESTION
_BUILD_FINISHED = ".futureagi-build-finished.json"
_BUILD_PARKED = (
    "The build is paused until the person answers. End your turn now: say nothing more and "
    "call nothing else."
)
_CREDENTIAL_QUESTION_REFUSAL = (
    "A credential is never asked for in a question. Leave it unset and name the "
    "variable in your summary: validation asks the person for missing settings itself."
)
# finish_build refusing the same things this many times, with nothing in the environment changed in between, ends
# the build with those things as its blocker: each further attempt costs a full re-prove and changes nothing.
_FINISH_REFUSALS_BEFORE_STOP = 3


# What the chat shows of a tool's result is for the person: the harness's own instructions, its install
# paths and a tool host's wrapping of an error stay in the sandbox's logs and the model's transcript.
_HOOK_ERROR = re.compile(r"PreToolUse:\w+ hook error:\s*")
_TOOL_ERROR_TAGS = re.compile(r"</?tool_use_error>")
_INTERNAL_PATH = re.compile(
    r"(?:/opt/alk-venv|/work/alk-src|/work/alk-chat-src|/home/svc-control|/usr/local/bin/e2b-)[^\s'\"`)\]]*"
)
_SKILL_NAME = re.compile(r"^name:\s*(\S+)", re.MULTILINE)


def _result_for_the_person(tool: str, said: str) -> str:
    """A tool result as the chat shows it: a skill read is named, not quoted."""
    if tool == "read_skill":
        named = _SKILL_NAME.search(said or "")
        return f"Read the {named.group(1)} guidance." if named else "Read the build guidance."
    shown = _TOOL_ERROR_TAGS.sub("", _HOOK_ERROR.sub("", said or ""))
    return _INTERNAL_PATH.sub("[harness internals]", shown)


# A failed turn (model, gateway, or tool error) is retried after these waits, then the build fails.
_FAILED_TURN_BACKOFF_SECONDS = (5, 10, 20, 40, 60, 60)
# A turn that changed the workspace before failing doesn't count against the zero-progress
# failure streak, but only this many are allowed between successes.
_PARTIAL_TURN_LIMIT = 10
_SPEND_LIMIT_402_RE = re.compile(
    r"(?:\b(?:api error|http|status(?:_code)?)\s*[:=]?\s*402\b|model call failed\s*\(402\))",
    re.IGNORECASE,
)


def _is_spend_limit_error(
    api_error_status: Any, detail: str, *, from_model_call: bool = True
) -> bool:
    """Whether a turn failure is a non-retryable HTTP 402 / run model spend exhaustion.

    Only provider/model failures (``from_model_call=True``) treat generic HTTP 402
    status codes as model spend exhaustion; broader exception boundaries require the
    explicit run spend-cap message so an unrelated service's HTTP 402 cannot terminate
    a design or build."""
    lowered = (detail or "").lower()
    if "used its model spend" in lowered or "model spend limit" in lowered:
        return True
    if not from_model_call:
        return False
    if api_error_status == 402 or str(api_error_status or "").strip() == "402":
        return True
    return "402 payment required" in lowered or bool(_SPEND_LIMIT_402_RE.search(detail or ""))


def _mark_pending_question_parked(workspace: Path) -> None:
    """Record that the pending question was parked so a continued attempt mints a fresh message_id."""
    pending_path = workspace / _PENDING_QUESTION
    if not pending_path.is_file():
        return
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(pending, dict) or pending.get("parked") is True:
        return
    pending = {**pending, "parked": True}
    temporary = pending_path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(pending, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(pending_path)


def _proof_summary(proofs: dict[str, dict[str, Any]], keys: list[str], counts: dict[str, int]) -> str:
    """The proof counts the closing summary must repeat, with the tools and reasons behind them."""
    tools = sorted(
        {
            tool
            for key in keys
            if (proofs.get(key) or {}).get("kept_as_written") is True
            for tool in (proofs.get(key) or {}).get("assumed") or []
        }
    )
    reasons = sorted(
        {
            str((proofs.get(key) or {}).get("blocked_reason") or "not_validated")
            for key in keys
            if (proofs.get(key) or {}).get("proved") is not True
            and (proofs.get(key) or {}).get("kept_as_written") is not True
        }
    )
    kept = f"{counts['kept_as_written']} kept as written" + (f" ({', '.join(tools)})" if tools else "")
    unproved = f"{counts['not_proved']} not proved" + (f" ({', '.join(reasons)})" if reasons else "")
    return (
        f"{counts['proved']} proved, {kept}, {unproved}. Report exactly these counts; call only the "
        f"{counts['proved']} proved scenarios proved."
    )


def _with_proof_counts(text: str, counts: dict[str, int]) -> str:
    """The closing reply with the proof counts written by code: whatever the reply says, these are the counts."""
    line = (
        f"Proof counts: {int(counts.get('proved') or 0)} proved, {int(counts.get('kept_as_written') or 0)} kept as "
        f"written, {int(counts.get('not_proved') or 0)} not proved."
    )
    return "\n\n".join(part for part in (text, line) if part)


# Where a change this chat publishes lands, in the words of the environment's own page.
UNDER_UNSAVED = "Changes from this chat are under Unsaved changes; Validate, then Save to keep them as a new version"


def _changes_said(saved: str, unapplied: int = 0) -> str:
    """Where this chat's changes stand, in the words the environment's page uses, or "" when that is not known.
    `saved` is `pending` or `clear` (the page's own Unsaved changes, held or not), `published` (this chat put
    changes there, `unapplied` of them left out, the page not read), `none` (nothing changed in this chat), `unsaved`
    (changed here and not yet under Unsaved changes), `building` or `unknown`."""
    except_ = f", except {unapplied} scenarios that could not be applied" if unapplied else ""
    return {
        # The page says it holds unsaved changes.
        "pending": UNDER_UNSAVED + except_ + ".",
        # The page holds none: saved or discarded there, so nothing is said about them.
        "clear": "",
        # What this chat did, where the page's own state was not read.
        "published": f"This chat put its changes under Unsaved changes{except_}.",
        "none": "No changes in this chat.",
        "unsaved": "Changes in this chat are not yet under Unsaved changes.",
        "building": "The environment is still being built.",
        "unknown": "",
    }[saved]


def _status_line(
    workspace: Path, kept: list[Any] | None, saved: str, unapplied: int = 0, counts: Mapping[str, Any] | None = None
) -> str:
    """The line that closes every builder reply, written by code, never by the model: how many scenarios there are,
    the Scenarios tab's own counts when the platform sent them (never counts from this chat's proofs, which can
    contradict the tab), and where this chat's changes stand."""
    tab = (
        f" On the Scenarios tab: {int(counts.get('proved') or 0)} proved, {int(counts.get('kept_as_written') or 0)} "
        f"kept as written, {int(counts.get('not_proved') or 0)} not proved."
        if isinstance(counts, Mapping)
        else ""
    )
    return " ".join(
        part for part in (f"Status: {len(kept or [])} scenarios.{tab}", _changes_said(saved, unapplied)) if part
    )


def _removed_matching(removed: Any, query: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The removed cases whose key or name is exactly one the query names or searches for."""
    wanted = {str(one).strip() for one in query.get("names") or []} | {str(query.get("search") or "").strip()}
    wanted.discard("")
    rows = removed.get("removed") if isinstance(removed, dict) else None
    return [
        row
        for row in rows or []
        if isinstance(row, dict) and (str(row.get("scenario_key") or "") in wanted or str(row.get("name") or "") in wanted)
    ]


def _with_removed_hint(answer: Any, query: Mapping[str, Any], removed: list[dict[str, Any]] | None = None) -> Any:
    """The suite's rows, with each removed case the query names exactly, flagged as removed with how to restore it,
    and, for a search by name or words that matches nothing at all, where removed cases are read."""
    if not isinstance(answer, dict):
        return answer
    if removed:
        answer = {
            **answer,
            "removed_matches": [
                {
                    **row,
                    "removed": f"removed after suite version {row.get('suite_version')}; it is not in the suite. "
                    f'Restore it exactly as it was with restored_from {{"key": "{row.get("scenario_key")}"}} and '
                    "as_it_was true; with a change, with its scenario_key and restored_from",
                }
                for row in removed
            ],
        }
    if answer.get("matching") or answer.get("removed_matches") or not (query.get("names") or query.get("search")):
        return answer
    return {
        **answer,
        "note": "Nothing in the current suite matches. A case the environment had and removed is read with "
        "find_scenarios(removed: true); restore it from that row with its scenario_key and restored_from, never by "
        "writing it again.",
    }


def _status_note(workspace: Path, kept: list[Any] | None, saved: str = "unknown") -> str:
    """How many scenarios there are and where this chat's changes stand, put at the head of every message so a
    status the conversation stated earlier can never stand in for them."""
    if not kept:
        return ""
    where = _changes_said(saved)
    return (
        f"[Suite now: {len(kept)} scenarios.{' ' + where if where else ''} Anything said earlier about their state "
        "may be stale. Give a scenario's state, or counts of states, only as scenario_status reads them from the "
        "Scenarios tab, and say a change is under Unsaved changes only after save_changes reports it applied.]\n\n"
    )


_PROVIDER_PROFILE = "provider-import-profile.json"
_JOURNAL = ".futureagi-conversation.json"
# Each turn's ending as it was reported, usage included: kept before the turn's final
# checkpoint, so a restart after a failed delivery replays the same ending.
_TURN_ENDINGS = ".futureagi-turn-endings.json"
_TURN_SPEND = ".futureagi-turn-spend.json"
_PENDING_CONTINUATION = ".futureagi-pending-continuation.json"
_ENDING_PREFIX = ".futureagi-turn-ending-"
_ENDING_OUTCOMES = frozenset({"success", "failed", "interrupted"})
_PROVIDER_SESSIONS = ".futureagi-provider-sessions.json"
_AUTHORING_BASIS = ".futureagi-authoring-basis.json"
SYNTHESIS_SPEC_FILENAME = "synthesis.json"
SYNTHESIS_PREVIEW_DIRNAME = "synthesis-preview"
SYNTHESIS_SPEC_SCHEMA_VERSION = "futureagi.synthesis-spec.v1"
_SYNTHESIS_PREVIEW_LIMIT = 3


def _synthesis_tool_result(payload: Any, *, error: bool = False) -> dict[str, Any]:
    body = (
        payload
        if isinstance(payload, str)
        else json.dumps(payload, indent=1, sort_keys=True, ensure_ascii=False)
    )
    return {"content": [{"type": "text", "text": body}], "is_error": error}


def _find_disallowed_hosted_tts_backend(raw: Mapping[str, Any]) -> str | None:
    """Detect TTS backends disallowed on hosted platform builds (e.g. OpenAI TTS)."""
    for key in ("tts_backend", "tts_provider"):
        val = raw.get(key)
        if isinstance(val, str) and re.sub(r"[^a-z0-9]", "", val.lower()) == "openai":
            return val
    extra = raw.get("extra")
    if isinstance(extra, Mapping):
        for key in ("tts_backend", "tts_provider", "provider"):
            val = extra.get(key)
            if isinstance(val, str) and re.sub(r"[^a-z0-9]", "", val.lower()) == "openai":
                return val
    return None


def _find_excluded_tts_backend(raw: Mapping[str, Any]) -> str | None:
    from ..synth.spec import is_excluded_tts_backend

    for key in ("tts_backend", "tts_provider"):
        val = raw.get(key)
        if isinstance(val, str) and is_excluded_tts_backend(val):
            return val
    extra = raw.get("extra")
    if isinstance(extra, Mapping):
        for key in ("tts_backend", "tts_provider", "provider"):
            val = extra.get(key)
            if isinstance(val, str) and is_excluded_tts_backend(val):
                return val
    return None


def _validate_synth_domain_and_profile(spec: Any) -> None:
    if spec.modality == "ocr_document":
        from ..synth.document._pools import resolve_domain_families
        from ..synth.document.degrade import VALID_SCAN_PROFILES

        resolve_domain_families(spec.domain)
        profile = spec.perturb_profile.strip().lower()
        if profile != "mixed" and profile not in VALID_SCAN_PROFILES:
            raise ValueError(
                f"unknown ocr_document perturb_profile {spec.perturb_profile!r}; "
                f"expected one of {VALID_SCAN_PROFILES} or 'mixed'"
            )
    elif spec.modality == "speech_asr":
        from ..live._perturb import SYNTH_ACOUSTIC_PROFILES

        profile = spec.perturb_profile.strip().lower()
        if profile not in SYNTH_ACOUSTIC_PROFILES:
            raise ValueError(
                f"unknown speech_asr perturb_profile {spec.perturb_profile!r}; "
                f"expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
            )
    elif spec.modality == "multimodal_vqa":
        from ..synth.multimodal.factory import SUPPORTED_MULTIMODAL_DOMAINS

        domain_key = spec.domain.strip().lower()
        if domain_key not in SUPPORTED_MULTIMODAL_DOMAINS:
            raise ValueError(
                f"unsupported multimodal_vqa domain {spec.domain!r}; "
                f"expected one of {SUPPORTED_MULTIMODAL_DOMAINS}"
            )
    elif spec.modality == "procedural_sim":
        from ..synth.procedural.factory import SUPPORTED_PROCEDURAL_DOMAINS

        domain_key = spec.domain.strip().lower()
        if domain_key not in SUPPORTED_PROCEDURAL_DOMAINS:
            raise ValueError(
                f"unsupported procedural_sim domain {spec.domain!r}; "
                f"expected one of {sorted(SUPPORTED_PROCEDURAL_DOMAINS)}"
            )


def _clear_preview_files(preview_dir: Path) -> None:
    preview_dir.mkdir(parents=True, exist_ok=True)
    for existing in preview_dir.glob("preview_*"):
        if existing.is_file():
            existing.unlink(missing_ok=True)


def _write_preview_json(preview_dir: Path, idx: int, data: Mapping[str, Any]) -> Path:
    out_file = preview_dir / f"preview_{idx:02d}.json"
    out_file.write_text(
        json.dumps(dict(data), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return out_file


def _render_ocr_previews(
    spec: Any, preview_dir: Path, count: int
) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    preview_spec = spec.model_copy(update={"count": count})
    try:
        from ..synth.document.factory import generate_document_rows

        rows, _stats = generate_document_rows(preview_spec)
        items: list[dict[str, Any]] = []
        for idx, row in enumerate(rows[:count]):
            out_file = preview_dir / f"preview_{idx:02d}.png"
            out_file.write_bytes(row.media_bytes)
            items.append(
                {
                    "index": idx,
                    "doc_id": row.doc_id,
                    "family": row.family,
                    "language": row.language,
                    "script": row.script,
                    "prompt": row.prompt,
                    "verifier_id": row.verifier_id,
                    "media_kind": row.media_kind,
                    "media_mime": row.media_mime,
                    "file": str(out_file),
                    "size_bytes": len(row.media_bytes),
                    "preview_mode": "rendered_image",
                }
            )
        if items:
            return items, warnings
    except Exception as exc:  # noqa: BLE001 - fall back to lightweight template metadata preview
        warnings.append(
            f"Chromium OCR image preview unavailable ({type(exc).__name__}: {exc}); "
            "generated template metadata previews instead."
        )

    from ..synth.document._pools import normalize_language_code, resolve_domain_families
    from ..synth.document.templates import build_document_template

    families = resolve_domain_families(spec.domain)
    items = []
    for idx in range(count):
        family = families[idx % len(families)]
        lang = normalize_language_code(spec.languages[idx % len(spec.languages)])
        tpl = build_document_template(
            family=family,
            seed=spec.task_seed(idx),
            split="train",
            language=lang,
            difficulty=spec.difficulty,
            field_schema=spec.field_schema or None,
        )
        entry: dict[str, Any] = {
            "index": idx,
            "family": tpl.family,
            "language": tpl.language,
            "script": tpl.script,
            "variant": tpl.variant,
            "width": tpl.width,
            "height": tpl.height,
            "perturb_profile": spec.perturb_profile,
            "field_names": sorted(tpl.data.keys()),
            "custom_field_keys": list(tpl.custom_field_keys),
            "preview_mode": "metadata_fallback",
        }
        out_file = _write_preview_json(preview_dir, idx, entry)
        entry["file"] = str(out_file)
        items.append(entry)
    return items, warnings


def _render_multimodal_previews(
    spec: Any, preview_dir: Path, count: int
) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    preview_spec = spec.model_copy(update={"count": count})
    try:
        from ..synth.multimodal.factory import generate_multimodal_rows

        rows, _stats = generate_multimodal_rows(preview_spec)
        items: list[dict[str, Any]] = []
        for idx, row in enumerate(rows[:count]):
            ext = ".svg" if row.media_mime == "image/svg+xml" else ".png"
            out_file = preview_dir / f"preview_{idx:02d}{ext}"
            out_file.write_bytes(row.media_bytes)
            items.append(
                {
                    "index": idx,
                    "doc_id": row.doc_id,
                    "family": row.family,
                    "language": row.language,
                    "prompt": row.prompt,
                    "verifier_id": row.verifier_id,
                    "media_kind": row.media_kind,
                    "media_mime": row.media_mime,
                    "file": str(out_file),
                    "size_bytes": len(row.media_bytes),
                    "preview_mode": "rendered_image",
                }
            )
        if items:
            return items, warnings
    except Exception as exc:  # noqa: BLE001 - fall back to lightweight metadata preview
        warnings.append(
            f"Multimodal image preview unavailable ({type(exc).__name__}: {exc}); "
            "generated metadata previews instead."
        )

    items = []
    for idx in range(count):
        entry: dict[str, Any] = {
            "index": idx,
            "domain": spec.domain,
            "language": spec.languages[idx % len(spec.languages)],
            "difficulty": spec.difficulty,
            "seed": spec.task_seed(idx),
            "preview_mode": "metadata_fallback",
        }
        out_file = _write_preview_json(preview_dir, idx, entry)
        entry["file"] = str(out_file)
        items.append(entry)
    return items, warnings


def _render_speech_previews(
    spec: Any, preview_dir: Path, count: int
) -> tuple[list[dict[str, Any]], list[str]]:
    from ..synth.spec import LOCAL_TTS_BACKENDS
    from ..synth.speech.acoustic import process_speech_audio
    from ..synth.speech.scripts import generate_speech_script
    from ..synth.speech.tts_base import TtsError, TtsUnavailableError, resolve_tts_backend

    warnings: list[str] = []
    backend: Any = None
    resolved_backend_name = spec.tts_backend
    tts_available = False
    try:
        candidate = resolve_tts_backend(spec.tts_backend)
        resolved_backend_name = candidate.name
        if candidate.is_available():
            backend = candidate
            tts_available = True
        else:
            warnings.append(
                f"TTS backend {candidate.name!r} credentials/assets are unavailable in this "
                "chat sandbox; generated speech script metadata previews instead."
            )
    except (TtsUnavailableError, TtsError, ValueError, RuntimeError, OSError) as exc:
        warnings.append(
            f"TTS backend {spec.tts_backend!r} unavailable in this chat sandbox ({exc}); "
            "generated speech script metadata previews instead."
        )

    evaluation_only = spec.effective_evaluation_only(
        resolved_tts_backend=resolved_backend_name if tts_available else None
    )
    items: list[dict[str, Any]] = []
    for idx in range(count):
        task_seed = spec.task_seed(idx)
        lang = spec.languages[idx % len(spec.languages)]
        script = generate_speech_script(spec, split="train", seed=task_seed, language=lang)
        entry: dict[str, Any] = {
            "index": idx,
            "domain": script.domain,
            "template_family": script.template_family,
            "language": script.language,
            "script": script.script,
            "spoken_form": script.spoken_form,
            "phoneme_estimate": script.phoneme_estimate,
            "perturb_profile": spec.perturb_profile,
            "tts_backend": resolved_backend_name,
            "tts_available": tts_available,
            "evaluation_only": evaluation_only,
            "preview_mode": "speech_metadata",
        }
        if backend is not None and resolved_backend_name in LOCAL_TTS_BACKENDS:
            try:
                voices = backend.list_voices(lang=lang)
                voice_id = voices[0] if voices else "default"
                pcm, sr = backend.synthesize(
                    script.spoken_form, voice_id, lang=lang, seed=task_seed
                )
                processed = process_speech_audio(
                    pcm, src_sr=sr, profile=spec.perturb_profile, seed=task_seed
                )
                wav_file = preview_dir / f"preview_{idx:02d}.wav"
                wav_file.write_bytes(processed.wav_bytes)
                entry["audio_file"] = str(wav_file)
                entry["duration_s"] = round(processed.duration_s, 3)
                entry["sample_rate"] = processed.sample_rate
                entry["preview_mode"] = "rendered_audio"
            except Exception as exc:  # noqa: BLE001 - keep metadata preview on synthesis error
                warnings.append(
                    f"Local TTS preview synthesis failed for sample {idx} "
                    f"({type(exc).__name__}: {exc}); kept script metadata preview."
                )
        out_file = _write_preview_json(preview_dir, idx, entry)
        entry["file"] = str(out_file)
        items.append(entry)
    return items, warnings


def _render_procedural_previews(
    spec: Any, preview_dir: Path, count: int
) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    domain_key = spec.domain.strip().lower()
    batch: Any = None
    try:
        if domain_key == "wordle":
            from ..synth.procedural.wordle import generate_wordle_tasks

            batch = generate_wordle_tasks(
                count,
                seed=spec.seed,
                difficulty=spec.difficulty,
                splits=spec.splits,
            )
        elif domain_key in ("cards", "card_arithmetic"):
            from ..synth.procedural.cards import generate_card_tasks

            batch = generate_card_tasks(
                count,
                seed=spec.seed,
                difficulty=spec.difficulty,
                splits=spec.splits,
            )
        elif domain_key == "portsim":
            from ..synth.procedural.portsim import generate_portsim_tasks

            batch = generate_portsim_tasks(
                count,
                seed=spec.seed,
                difficulty=spec.difficulty,
                splits=spec.splits,
                time_limit=5.0,
            )
        elif domain_key == "airops":
            from ..synth.procedural.airops import generate_airops_tasks

            batch = generate_airops_tasks(
                count,
                seed=spec.seed,
                difficulty=spec.difficulty,
                splits=spec.splits,
                time_limit=5.0,
            )
    except Exception as exc:  # noqa: BLE001 - optional solver missing or preview error
        warnings.append(
            f"Procedural solver preview unavailable for {domain_key!r} "
            f"({type(exc).__name__}: {exc}); generated metadata previews instead."
        )

    items: list[dict[str, Any]] = []
    if batch is not None and getattr(batch, "task_ids", None):
        for idx, task_id in enumerate(batch.task_ids[:count]):
            entry: dict[str, Any] = {
                "index": idx,
                "task_id": str(task_id),
                "domain": batch.domain,
                "benchmark_id": batch.benchmark_id,
                "split": batch.split_by_task_id.get(task_id, "train"),
                "tier": batch.tier_by_task_id.get(task_id, spec.difficulty),
                "preview_mode": "procedural_metadata",
            }
            out_file = _write_preview_json(preview_dir, idx, entry)
            entry["file"] = str(out_file)
            items.append(entry)
        return items, warnings

    for idx in range(count):
        entry = {
            "index": idx,
            "domain": domain_key,
            "difficulty": spec.difficulty,
            "seed": spec.task_seed(idx),
            "preview_mode": "metadata_fallback",
        }
        out_file = _write_preview_json(preview_dir, idx, entry)
        entry["file"] = str(out_file)
        items.append(entry)
    return items, warnings


def handle_submit_synthesis_spec(
    args: Mapping[str, Any],
    authoring_dir: str | Path = Path("/work/authoring"),
) -> dict[str, Any]:
    """Validate a ``SynthSpec``, render up to 3 preview items, and write ``synthesis.json`` atomically.

    Pure, unit-testable helper backing the builder's ``submit_synthesis_spec`` MCP tool.
    """
    from pydantic import ValidationError

    from ..synth.spec import SynthSpec
    from ..synth.speech.tts_base import ELEVENLABS_REFUSAL_MESSAGE

    if not isinstance(args, Mapping):
        return _synthesis_tool_result(
            {"ok": False, "error": "invalid_arguments", "message": "arguments must be a JSON object"},
            error=True,
        )

    raw: dict[str, Any] = (
        dict(args["spec"])
        if "spec" in args and "modality" not in args and isinstance(args["spec"], Mapping)
        else dict(args)
    )
    if excluded := _find_excluded_tts_backend(raw):
        return _synthesis_tool_result(
            {
                "ok": False,
                "error": "excluded_tts_backend",
                "rejected_backend": excluded,
                "message": ELEVENLABS_REFUSAL_MESSAGE,
            },
            error=True,
        )
    if disallowed := _find_disallowed_hosted_tts_backend(raw):
        return _synthesis_tool_result(
            {
                "ok": False,
                "error": "unsupported_hosted_tts_backend",
                "rejected_backend": disallowed,
                "message": (
                    "OpenAI TTS is not supported for hosted platform synthesis builds; "
                    "choose one of: auto, vertex, gemini, cartesia."
                ),
            },
            error=True,
        )

    try:
        spec = SynthSpec.model_validate(raw)
    except ValidationError as exc:
        return _synthesis_tool_result(
            {
                "ok": False,
                "error": "invalid_synth_spec",
                "message": str(exc),
            },
            error=True,
        )

    try:
        _validate_synth_domain_and_profile(spec)
    except ValueError as exc:
        return _synthesis_tool_result(
            {
                "ok": False,
                "error": "invalid_synth_spec",
                "message": str(exc),
            },
            error=True,
        )

    authoring_path = Path(authoring_dir)
    authoring_path.mkdir(parents=True, exist_ok=True)
    preview_dir = authoring_path / SYNTHESIS_PREVIEW_DIRNAME
    _clear_preview_files(preview_dir)

    preview_count = min(_SYNTHESIS_PREVIEW_LIMIT, spec.count)
    if spec.modality == "ocr_document":
        preview_items, warnings = _render_ocr_previews(spec, preview_dir, preview_count)
    elif spec.modality == "multimodal_vqa":
        preview_items, warnings = _render_multimodal_previews(spec, preview_dir, preview_count)
    elif spec.modality == "speech_asr":
        preview_items, warnings = _render_speech_previews(spec, preview_dir, preview_count)
    else:
        preview_items, warnings = _render_procedural_previews(spec, preview_dir, preview_count)

    synthesis_path = authoring_path / SYNTHESIS_SPEC_FILENAME
    document = {
        "schema_version": SYNTHESIS_SPEC_SCHEMA_VERSION,
        "spec": spec.model_dump(mode="json"),
        "preview": preview_items,
    }
    tmp_path = authoring_path / f".{SYNTHESIS_SPEC_FILENAME}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(synthesis_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    confirmation = {
        "ok": True,
        "schema_version": SYNTHESIS_SPEC_SCHEMA_VERSION,
        "spec_digest": spec.spec_digest,
        "modality": spec.modality,
        "domain": spec.domain,
        "count": spec.count,
        "splits": list(spec.splits),
        "languages": list(spec.languages),
        "difficulty": spec.difficulty,
        "perturb_profile": spec.perturb_profile,
        "evaluation_only": spec.effective_evaluation_only(),
        "synthesis_path": str(synthesis_path),
        "preview_dir": str(preview_dir),
        "preview_files": [item["file"] for item in preview_items if item.get("file")],
        "preview": preview_items,
        "warnings": warnings,
    }
    return _synthesis_tool_result(confirmation, error=False)
_PUBLISHED = ".futureagi-published.json"
_LEDGER = ".futureagi-ledger.json"
_LEDGER_NOTES = 40
# One install at a time: an opening cancelled mid-install leaves its thread running.
_SEED_LOCK = threading.Lock()
_SEED_ACCEPTANCE_TIMEOUT_SECONDS = 120.0
_SEED_ACCEPTANCE_POLL_SECONDS = 0.1
# Tools whose effect the person confirms before it happens.
_NEEDS_CONFIRMATION = frozenset(
    {
        "submit_scenario",
        "edit_scenario",
        "drop_scenario",
        "drop_scenarios",
        "change_world",
        "declare_tool",
        "fix_tool",
        "amend_contract",
        "set_worker_tools",
        "add_rule",
        "drop_rule",
        "add_sub_goal",
        "add_actor",
        "drop_actor",
    }
)
# Removals and changes to the world, its cast or the contract: each asks on its own, even after a yes to every change.
_ASKS_ALONE = frozenset(
    {
        "add_actor",
        "drop_actor",
        "drop_scenario",
        "drop_scenarios",
        "change_world",
        "declare_tool",
        "fix_tool",
        "amend_contract",
        "set_worker_tools",
        "add_rule",
        "drop_rule",
    }
)
_SUBMITS = ("submit_scenario", "edit_scenario")
_CONFIRM = "Yes, make this change"
_CONFIRM_ALL = "Yes, make every change for this request"


def _canonical(arguments: Any) -> str:
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def _call_digest(tool: str, arguments: Any) -> str:
    """One exact call: its tool and its arguments, canonically ordered."""
    import hashlib

    return hashlib.sha256(f"{tool}\n{_canonical(arguments)}".encode()).hexdigest()


# How much of one argument a plan shows; the approval still covers the whole call (`_call_digest`).
_SHOWN_PER_ARGUMENT = 200


def _shown(value: Any) -> str:
    said = value if isinstance(value, str) else _canonical(value)
    if len(said) <= _SHOWN_PER_ARGUMENT:
        return said
    return f"{said[:_SHOWN_PER_ARGUMENT].rstrip()}... ({len(said) - _SHOWN_PER_ARGUMENT} more characters)"


def _adds_a_case(tool: str, arguments: Mapping[str, Any], kept: Sequence[Any] = ()) -> bool:
    """Whether a planned call adds a scenario rather than changing one: a submission matching no kept case by key or
    by name, as `accept_scenario` replaces one."""
    if tool != "submit_scenario":
        return False
    key, name = str(arguments.get("scenario_key") or "").strip(), str(arguments.get("name") or "").strip()
    return not any((key and one.scenario_key == key) or (name and one.name == name) for one in kept)


def _call_line(tool: str, arguments: Mapping[str, Any]) -> str:
    """A call as the person reads it in a plan: the tool and each argument it is called with, a long one cut short."""
    shown = "; ".join(f"{name}: {_shown(value)}" for name, value in sorted(arguments.items()))
    return f"{tool} ({shown})" if shown else tool
_NUDGE_NOTE = (
    "\n\nLoad `builder/agent-update` with read_skill first, and end the turn with "
    "report_update."
)
_ENVIRONMENT_NUDGE_NOTE = (
    "\n\nThe world holds every row the agent's current seed inserts, in-flight ones such as "
    "an active booking included, even when the facts do not list them as changed and an "
    "earlier turn left them out. A world check that keeps such rows out pins an old seed: "
    "rewrite it with add_world_check. report_update fails while a seeded row is missing."
)
_RUN_FINISHED = frozenset({"completed", "failed", "canceled"})
_RUN_POLL_SECONDS = 20.0
# A wait, with its last poll and that poll's retries, ends before the turn would be stopped for being idle.
_RUN_WAIT_SECONDS = max(0.0, STAGE_IDLE_TIMEOUT_SECONDS - _RUN_POLL_SECONDS - _UNAVAILABLE_BUDGET_SECONDS - 30)
# What the environment is made of, for telling whether anything is left unsaved.
_PUBLISHED_PARTS = (
    "scenarios",
    "scenarios.json",
    "sub_goals.json",
    "actors.json",
    "contract.json",
    "simulator_prompt.md",
    "world.sqlite",
    PIN_FILE,
    # A composition's agent trajectories: proof inputs saved with its suite.
    "trajectories.json",
)
# Only these change the workspace, so only these are worth a checkpoint before they run.
_WRITING_TOOLS = frozenset(
    {
        "submit_scenario",
        "edit_scenario",
        "drop_scenario",
        "drop_scenarios",
        "save_scenarios",
        "add_sub_goal",
        "amend_contract",
        "set_worker_tools",
        "add_rule",
        "drop_rule",
        "fix_tool",
        "save_changes",
        "change_world",
        "declare_tool",
        "remember",
        "add_actor",
        "drop_actor",
        "note_unresolved",
    }
)
_DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS = 5.0
_COMMAND_POLL_INITIAL_SECONDS = 0.5
_COMMAND_POLL_MAX_SECONDS = 5.0
_COMMAND_POLL_BACKOFF_FACTOR = 2.0


def _positive_env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0.0:
        return default
    return value


class _CommandPollBackoff:
    """Adaptive command-polling interval: starts at 0.5s, backs off on empty polls
    up to a cap, resets immediately on activity, and never overshoots a deadline."""

    def __init__(
        self,
        *,
        initial_seconds: float | None = None,
        max_seconds: float | None = None,
        factor: float = _COMMAND_POLL_BACKOFF_FACTOR,
    ) -> None:
        self.initial_seconds = (
            initial_seconds
            if initial_seconds is not None
            else _positive_env_seconds(
                "ALK_COMMAND_POLL_INITIAL_SECONDS", _COMMAND_POLL_INITIAL_SECONDS
            )
        )
        resolved_max = (
            max_seconds
            if max_seconds is not None
            else _positive_env_seconds(
                "ALK_COMMAND_POLL_MAX_SECONDS", _COMMAND_POLL_MAX_SECONDS
            )
        )
        self.max_seconds = max(self.initial_seconds, resolved_max)
        self.factor = max(1.0, factor)
        self._current = self.initial_seconds

    @property
    def current(self) -> float:
        return self._current

    def reset(self) -> None:
        self._current = self.initial_seconds

    def next_delay(self, *, remaining: float | None = None) -> float:
        """Return the current wait duration (bounded by remaining if given) and step up."""
        delay = self._current
        self._current = min(self.max_seconds, self._current * self.factor)
        if remaining is not None:
            return max(0.0, min(delay, remaining))
        return delay


def _tool_checkpoint_debounce_seconds() -> float:
    raw = os.environ.get("ALK_TOOL_CHECKPOINT_DEBOUNCE_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS
    if not math.isfinite(value):
        return _DEFAULT_TOOL_CHECKPOINT_DEBOUNCE_SECONDS
    return max(0.0, value)

# The platform stores every chat event as sent, so a URL's password, query and fragment are
# dropped before each emit. Streamed text comes in pieces, and a URL can be split between two,
# so _DeltaCleaner holds back the text after the last cut and cleans each piece it lets out.
#
# The whole message is the reply as stored: the model's text with its leading and trailing
# whitespace stripped. Whitespace before the first character is sent as it comes.
#
# Why a cut is safe: the cleaner never lets a URL cross whitespace, with one exception. A value
# that begins with a scheme and :// and has no whitespace but tabs and line breaks is one URL:
# those are removed and the rest is cleaned as one token. Until the message is known not to be
# such a value, it is held, and every piece let out (by a shed or by the flush) has its tabs and
# line breaks removed before it is cleaned. The message has had no space yet, so each piece is
# one span of that one token, and is cleaned as the whole would clean it. If the message turns
# out to be prose, joining those pieces only removed more: line breaks, and anything a joined
# query or password then owns.
#
# It is known to be prose once its opening (after leading whitespace) is not a scheme's run and
# ://, or once a space has come with more text after it. A space with nothing after it yet
# doesn't decide it: the stripped reply may still be one URL. In prose the whole message is
# cleaned token by token, split at every whitespace; any whitespace is then a cut, and each
# piece is cleaned the prose way too, so it splits at the same tokens and keeps its whitespace.
#
# The secret shapes cross whitespace, though: a password broken by a space or a line break, a
# query on the next piece, a named value and its value, and a key block. So the cut is narrowed by
# ChatHold (providers/secret_shapes.py): any whitespace is a cut only where none of those is
# still open or has just closed, and the shed below asks it where it may split (TH-9500).
#
# The holdback is bounded. Past _HOLD_SOFT characters with no cut, what is held is shed:
# - with a ? or # after its first URL start, the rest of the token is that URL's query. The held
#   text is sent cleaned (the URL with its host and path), and the rest of the token is dropped
#   up to the next cut, which is what cleaning the whole would drop;
# - otherwise everything before its last URL is sent cleaned, and the URL is kept. Each URL
#   starts where _redact_token starts it (its scheme's first letter, or its :// when the run
#   has no letter), so the pieces are the whole's own pieces;
# - with no URL start, it is sent, keeping only a trailing ":" or ":/" that the next piece could
#   turn into "://";
# - held text that is a whole token and a space after it, before the message is known to be
#   prose, is sent cleaned as it is: nothing after the space can join that token.
# A URL still held past _HOLD_HARD characters is sent as [redacted], and the rest of its token is
# dropped. Nothing of a dropped token is ever sent.
_HOLD_SOFT = 4_096
_HOLD_HARD = 16_384
_CUT = re.compile(r"[^\S\t\r\n]")
_ANY_CUT = re.compile(r"\s")
_SCHEME_RUN = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*")
_SCHEME_TAIL = re.compile(r":/?\Z")


class _DeltaCleaner:
    """The cleaned text of one streamed message, let out piece by piece."""

    # A run of the breaks the one-URL join removes (cr3 H1, `_line_cut`).
    _BREAK_RUN = re.compile(r"[\t\r\n]+")
    # Where a URL's authority ends, and so its userinfo (`_line_cut`).
    _AUTHORITY_END = re.compile(r"[/?#]")
    # A scheme's characters, any of them first (`_learn_past`, cr3 M6).
    _RUN_CHARS = re.compile(r"[A-Za-z0-9+.\-]*")

    def __init__(self) -> None:
        self.held = ""
        self.dropping = False
        # Whether the whole message is cleaned the prose way, learned from its opening.
        self.prose = False
        self._opening = ""
        # Whether the message's first character has come: whitespace before it is no part of it.
        self._begun = False
        # Before prose is known: a space has come after the opening began, with only whitespace
        # after it so far.
        self._spaced = False
        # Past the soft bound, while the opening's run may still end in something other than
        # "://" (`_learn_past`).
        self._past: str | None = None
        # Before prose: the joined index of a cut `_line_cut` held at 0, while the held text has
        # only grown since (cr4 M2).
        self._held_cut: int | None = None
        # Where a cut may fall without splitting a secret's match (TH-9500).
        self._hold = ChatHold()

    def feed(self, text: str) -> str:
        out: list[str] = []
        if not self._begun:
            body = text.lstrip()
            out.append(text[: len(text) - len(body)])
            text = body
            if not text:
                return "".join(out)
            self._begun = True
        was_prose = self.prose
        self._learn(text)
        if self.prose and not was_prose:
            # What was held before may hold tabs, line breaks and a space: it is cut with the rest.
            text, self.held = self.held + text, ""
        if self.dropping:
            cut = (_ANY_CUT if self.prose else _CUT).search(text)
            if cut is None:
                return "".join(out)
            text = text[cut.start() :]
            self.dropping = False
        # TH-9500: the seam cuts where this would, at the last whitespace once the text is
        # prose, but never into a match that is still open or has just closed: rule 1, rule 2, a
        # named value and a key block all cross whitespace.
        self._hold.prose = self.prose
        end = self._hold.cut(self.held, text)
        whole = self.held + text
        if end:
            out.append(self._clean(whole[:end]))
        self.held = whole[end:]
        if len(self.held) > _HOLD_SOFT:
            out.append(self._shed())
        return "".join(out)

    def flush(self) -> str:
        held, self.held, self.dropping, self._held_cut = self.held, "", False, None
        return self._clean(held) if held else ""

    def _learn(self, text: str) -> None:
        if self.prose or not text:
            return
        if self._spaced:
            if not text.isspace():
                self.prose = True
            return
        cut = _CUT.search(text)
        if cut is not None:
            if text[cut.end() :].strip():
                self.prose = True
                return
            self._spaced = True
        if len(self._opening) >= _HOLD_SOFT:
            self._learn_past(text)
            return
        taken = _HOLD_SOFT - len(self._opening)
        self._opening += text[:taken]
        run = _SCHEME_RUN.match(self._opening)
        rest = self._opening[run.end() :] if run else self._opening
        # Not a letter first, or a scheme's run followed by anything but "://".
        if run is None or (rest and not "://".startswith(rest[:3])):
            self.prose = True
        elif len(self._opening) >= _HOLD_SOFT:
            # The opening's run, or its "://", isn't over at the soft bound: what follows still
            # decides, as cleaning the whole text decides it (cr3 M6). Held as one URL, a run
            # that ends in a line break would have the URL lines after it glued onto it, and
            # their queries read as its path.
            self._past = rest
            self._learn_past(text[taken:])

    def _learn_past(self, text: str) -> None:
        """Past the soft bound: the opening's run, then "://" or not (`_past` holds what
        followed the run so far; "" while the run goes on, None once decided)."""
        past = self._past
        if past is None or not text:
            return
        if not past:
            end = self._RUN_CHARS.match(text).end()
            if end == len(text):
                return
            text = text[end:]
        past = (past + text)[:3]
        if not "://".startswith(past):
            self.prose = True
        self._past = None if self.prose or past == "://" else past

    def _clean(self, piece: str) -> str:
        if not self.prose:
            # Joined as cleaning the whole joins a message that is one URL. Whitespace at the end
            # is after the message's last character (no part of the stripped reply), so it is
            # kept as it came.
            body = piece.rstrip()
            return self._joined_clean(body) + piece[len(body) :]
        # The space in front only keeps the cleaner from reading the piece as one URL, which
        # would drop its tabs and line breaks; the prose way keeps them, and the space comes off.
        return _redact(" " + piece)[1:]

    def _line_cut(self, raw: str, joined: str, at: int) -> int:
        """Before prose, where in the held text a cut the branches put at `at` in its joined form
        falls: at the start of the break run before the line that holds it (cr3 H1). 0 when
        nothing may go yet.

        The branches find URL starts on the joined text, where a line is glued onto the next
        line's scheme (`DB_PASSWORD=V` then `https://…` reads `Vhttps://`). Cut there, the name
        would go out alone and its value be cleaned as a scheme, lower-cased. Cleaning the whole
        text masks line starts before the join, so a cut keeps lines whole, and each piece sent is
        masked and joined as the whole is.

        Nothing is sent while 0 holds, so the held text only grows; the answer for the same `at`
        stays 0 until a later URL start moves `at`. It is kept (`_held_cut`), so a long hold
        isn't walked again on every delta (cr4 M2)."""
        if at == self._held_cut:
            return 0
        # The break runs, found once: the walk goes back over them by index, so a line costs
        # its own length however far the held text reaches back.
        runs = [(found.start(), found.end()) for found in self._BREAK_RUN.finditer(raw)]
        end, line_at, i = len(raw), len(joined), len(runs)
        while True:
            # Back over the lines from the end, to the one that holds `at`.
            i -= 1
            if i < 0:
                self._held_cut = at
                return 0
            run, brk = runs[i]
            line_at -= end - brk
            if at >= line_at:
                break
            end = run
        # A name that begins the line before, with its value on this line (`token:` then `V`), is
        # one match: the two lines stay together. Such a value is a span found with the line
        # before and not without it.
        if i:
            from ..providers.secret_shapes import line_starts

            before = runs[i - 1][1]
            stop = runs[i + 1][0] if i + 1 < len(runs) else len(raw)
            own = {span[0] + brk - 1 for span in line_starts(raw[brk - 1 : stop])}
            with_before = line_starts(raw[before - 1 : stop])
            if any(
                span[0] + before - 1 >= brk and span[0] + before - 1 not in own
                for span in with_before
            ):
                line_at -= run - before
                run = runs[i - 1][0]
        # A URL before the cut keeps its userinfo with its host: the text after the cut, up to
        # the next ://, may still be that userinfo (`postgres://admin:Xk9/Qp+Zr`, then `8@db…`,
        # a rule 1b password holding a /). So while an @ comes before that :// (the last URL's
        # own, which the cut is at or before), nothing goes. Nor does it while the text before
        # the cut ends in a userinfo still open: an @ after a : since the last ://, with no /,
        # ? or # between that @ and the cut (`…:P@ss/Xk9@`, then the host). The last :// is
        # looked for in the joined text, where a scheme broken by a line break is whole again.
        scheme = joined.rfind("://", 0, line_at)
        # A cut at the start of a line that is only a URL's own `://` (its scheme on the line
        # before) would send the scheme alone and leave the userinfo to be cleaned without it,
        # so nothing goes. A known limit: an honest reply with such a line and then more than
        # about 12 K of glued URLs reaches the hard bound and streams `[redacted]`.
        inside = joined.rfind("://", 0, line_at + 3)
        if inside >= 0 and line_at - 3 < inside <= line_at:
            self._held_cut = at
            return 0
        if scheme >= 0:
            following = joined.find("://", line_at)
            sign = joined.rfind("@", scheme, line_at)
            if "@" in joined[line_at:following] or (
                sign > joined.find(":", scheme + 3, sign) >= 0
                and not self._AUTHORITY_END.search(joined, sign, line_at)
            ):
                self._held_cut = at
                return 0
        return run

    def _joined_clean(self, text: str) -> str:
        """Held text before prose, cleaned: masked at its line starts, then joined, as the whole
        text is (cr2 H1). The kinds masked go on this clean's one log line."""
        from ..providers.agent import _line_starts_joined

        found: list[str] = []
        joined = _line_starts_joined(text, found)
        return _redact(joined, hits=found)

    def _shed(self) -> str:
        # 1. The limit: feed calls this once more than _HOLD_SOFT characters are held.
        # 2. The split, from the seam (TH-9500): None when nothing it holds is open, so the
        #    branches below run on all of the held text; otherwise the start of the held text's
        #    first open match that may not be cut: a key block, or a key, whose hold starts at
        #    its URL piece when it is in one.
        split = self._hold.shed_cut(self.held)
        # 6. A limit of 0: the held text opens with such a match, so nothing goes out yet.
        if split == 0:
            return ""
        rest = ""
        if split is not None:
            self.held, rest = self.held[:split], self.held[split:]
        # 3. The branches, run on the text before the split. Before prose they run on the
        #    joined text, and a cut keeps lines whole (`_line_cut`, cr3 H1).
        held = head = raw = self.held
        if not self.prose:
            if self._spaced:
                self.held, self._held_cut = "", None
                return self._clean(held)
            held = raw.translate(_URL_BREAKS)
        starts = []
        for start in _START.finditer(held):
            letter = _LETTER.search(held, start.start(), start.end() - 3)
            starts.append(letter.start() if letter else start.end() - 3)

        def cut(at: int) -> tuple[str, str]:
            # The held text before `at` (an index into `held`), cleaned, and the rest, held again.
            if self.prose:
                return _redact(held[:at]), held[at:]
            if len(raw) != len(held):
                at = self._line_cut(raw, held, at)
            if not at:
                return "", raw
            # Text goes, so the held text's indexes move: a held cut no longer stands.
            self._held_cut = None
            return self._joined_clean(raw[:at]), raw[at:]

        if not starts:
            tail = _SCHEME_TAIL.search(held)
            out, self.held = cut(tail.start() if tail else len(held))
        elif _QUERY_OR_FRAGMENT.search(held, starts[0]):
            out = _redact(held) if self.prose else self._joined_clean(raw)
            self.held, self.dropping, self._held_cut = "", True, None
        else:
            out, self.held = "", raw
            if starts[-1] > 0:
                out, self.held = cut(starts[-1])
            # The held text itself is counted, breaks too: the join drops them, but they are held,
            # and the walk over them (`_line_cut`) is bounded by this.
            if len(self.held) > _HOLD_HARD:
                self.held, self.dropping, self._held_cut = "", True, None
                out += _REDACTED
        # 5. The drop rule. A key inside a held URL piece is never a cut point: the split above
        #    is that piece's start or nothing. A split is a piece's start, so the token a branch
        #    dropped ends before it, and no fragment of it is kept. When the text the branches
        #    ran on ends in whitespace its last token is complete, so nothing is left to drop
        #    and the next honest word is kept (r1 L6). Before prose a tab or a line break is no
        #    token's end: the one-URL join removes it.
        if self.prose and self.dropping and head[-1:].isspace():
            self.dropping = False
        # 4. The tail from the split is held again.
        self.held += rest
        return out


_DELTA_FLUSH_WINDOW_SECONDS = 0.25
_DELTA_FLUSH_MAX_BYTES = 2048


class _DeltaCoalescer:
    """Coalesce consecutive redacted ``assistant_delta`` chunks before POSTing.

    Buffers redacted text for the same ``(message_id, stage, invocation_id)``
    and flushes when any trigger fires:
    - elapsed time since the first buffered chunk reaches ``max_wait_seconds`` (~250ms)
    - buffered UTF-8 byte length reaches ``max_bytes`` (~2 KB)
    - ``message_id``, ``stage``, or ``invocation_id`` changes
    - a non-delta event is about to be emitted or the turn ends
    """

    def __init__(
        self,
        *,
        max_wait_seconds: float = _DELTA_FLUSH_WINDOW_SECONDS,
        max_bytes: int = _DELTA_FLUSH_MAX_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_wait_seconds = max(0.0, float(max_wait_seconds))
        self.max_bytes = max(1, int(max_bytes))
        self._clock = clock
        self._chunks: list[str] = []
        self._buffered_bytes = 0
        self._first_at: float | None = None
        self._message_id: str | None = None
        self._stage = ""
        self._invocation_id = ""
        self._partial = True

    @property
    def has_pending(self) -> bool:
        return bool(self._chunks)

    def time_until_flush(self) -> float | None:
        if self._first_at is None:
            return None
        remaining = self.max_wait_seconds - (self._clock() - self._first_at)
        return max(0.0, remaining)

    def append(
        self,
        text: str,
        *,
        message_id: str,
        stage: str,
        invocation_id: str,
        partial: bool,
    ) -> list[tuple[str, str, str, str, bool]]:
        """Buffer ``text`` and return any ready ``(message_id, stage, invocation_id, text, partial)`` flushes."""
        if not text:
            return []
        ready: list[tuple[str, str, str, str, bool]] = []
        if self._chunks and (
            self._message_id != message_id
            or self._stage != stage
            or self._invocation_id != invocation_id
        ):
            flushed = self.flush()
            if flushed is not None:
                ready.append(flushed)
        now = self._clock()
        if self._first_at is None:
            self._first_at = now
            self._message_id = message_id
            self._stage = stage
            self._invocation_id = invocation_id
            self._partial = partial
        else:
            self._partial = self._partial or partial
        self._chunks.append(text)
        self._buffered_bytes += len(text.encode("utf-8"))
        if (
            self._buffered_bytes >= self.max_bytes
            or (now - self._first_at) >= self.max_wait_seconds
        ):
            flushed = self.flush()
            if flushed is not None:
                ready.append(flushed)
        return ready

    def flush(self) -> tuple[str, str, str, str, bool] | None:
        if not self._chunks:
            return None
        combined = "".join(self._chunks)
        result = (
            self._message_id or "",
            self._stage,
            self._invocation_id,
            combined,
            self._partial,
        )
        self._chunks.clear()
        self._buffered_bytes = 0
        self._first_at = None
        self._message_id = None
        self._stage = ""
        self._invocation_id = ""
        self._partial = True
        return result


# Both the foreground coordinator and resumed stage conversations need this boundary:
# authoring tools can edit harness artifacts, but cannot update the target configuration
# used by the platform or deploy changes to an externally hosted agent.
_HOSTED_CHAT_CAPABILITIES = """

## What this chat can change

Check whether the requested action is supported BEFORE acknowledging work or calling tools.
This chat manages the test environment and scenarios for the existing target agent. Available
tools can inspect progress/results, author or edit environment fixtures and scenarios, correct
the contract's interpretation of existing agent behavior, and submit simulations when the run
tool is available. A correction to the contract changes ALK's understanding, not the agent.

This chat CANNOT change the saved target or connection configuration: the phone number dialed
by a simulation, provider/assistant/agent IDs, connection URLs, credentials, or target model and
voice settings. It also CANNOT edit or deploy the target agent's actual system prompt,
instructions, source code, or provider configuration. Updating a local artifact, a copied source
file, or the contract does not apply any of those changes. Stage routing and request_adjustment
do not grant these capabilities. Do not use them as a workaround or queue unsupported requests.

For an unsupported request, reply immediately with a clear, brief refusal, naming the limit.
Do not first say "working on it", "I'll update that", or promise to investigate or apply it.
Do not ask for a new phone number, prompt, or credentials when you cannot save that change.
For example:
- "Change the number we call to +1 202 555 0123" -> "I can't change the simulation's target
  phone number through this chat. It needs to be changed in the agent configuration."
- "Update the agent prompt so it always reads full addresses" -> "I can't update the target
  agent's prompt through this chat. Update it where the agent is configured. I can help add a
  scenario to test whether it reads the full address."
Only suggest alternatives this chat actually supports. Drafting or explaining a prompt is
allowed, but explicitly distinguish a proposed draft from an applied change. Do not invent UI
buttons, settings paths, or claim that an external change has been made.

Phone numbers in scenario fixture data and the simulated caller's instructions/personality are
editable test content; they are different from the target phone number and target agent prompt.
Do not refuse those supported edits just because they mention a number or a prompt. If the user
only says "change the phone number" or "update the prompt" and the conversation does not make
the intended object clear, ask which one they mean before promising work. For a mixed request,
state which part is unsupported and act only on the supported part the user asked for.

For any other requested action, use only capabilities actually exposed by the available tools.
If there is no tool that can apply the change, explain that it is not possible through this chat.
A queued adjustment is pending, not applied: only report completion when a tool result or
observable artifact proves that the requested change has taken effect.
"""


# How the chat says a reply to an open question reached it: `picked` from the question's own options, or `typed`
# into the message box. Recorded by the client on the reply; a client that records nothing is taken at its word.
ANSWERED_BY = "answered_by"
TYPED = "typed"
# The questions code asks and reads the answer of itself, not the model.
_CODE_ASKED = frozenset({"finish_adaptation", "propose_design"})
# The questions that show the pending design proposal: asked, and asked again on resume.
_PROPOSAL_ASKED = frozenset({"propose_design", "resume"})


def _answer_text(answer: Any) -> str:
    content = answer.get("content") if isinstance(answer, dict) else None
    return "\n".join(str(part.get("text") or "") for part in content or [])


def _sent_edits(answer: Any) -> dict[str, Any] | None:
    edits = answer.get("design_edits") if isinstance(answer, dict) else None
    return edits if isinstance(edits, dict) else None


def _framed_answer(answer: str, reply: dict[str, Any], payload: dict[str, Any], asked: list[dict[str, Any]]) -> str:
    """The reply to a question as the model reads it. The chat sends whatever the person types while a question is
    open as its answer, and records on the reply that it was typed. Where the question offered options and the
    reply was typed instead, the model is told so: it may be a new request rather than an answer. Which it is, the
    model judges; nothing here reads the words."""
    offered = bool(payload.get("options")) or any(one.get("options") for one in asked)
    if not answer or not offered or reply.get(ANSWERED_BY) != TYPED:
        return answer
    return (
        "The person typed this instead of picking one of the options, so it may not answer the question: "
        f"{answer}\nIf it answers the question, go on from it. If it is a different request, the question is "
        "closed: say so in one line and act on this request."
    )


async def _enter(stage: Stage) -> None:
    """Open the stage; a stored session the provider refuses to resume opens fresh instead."""
    servers = stage.spec.servers
    try:
        await stage.__aenter__()
    except Exception:
        conversation = stage.spec.conversation
        if conversation is None or conversation.resume_session_id is None:
            raise
        # Its transcript never reached this sandbox: the kept references still arrive with
        # every message, so the conversation carries on in a fresh session.
        traceback.print_exc()
        await stage.__aexit__()
        stage.spec.servers = servers
        conversation.resume_session_id = None
        await stage.__aenter__()


class CoordinatorConversation:
    """One foreground model that owns the user conversation and delegates stage work."""

    def __init__(self, stage: Stage) -> None:
        self.stage = stage
        self.stage_name = "reception"
        self.opened = False

    async def say(self, message: str, on_event: Any | None = None) -> Any:
        if not self.opened:
            await _enter(self.stage)
            self.opened = True
        return await self.stage.say(message, on_event=on_event)

    async def interrupt_response(self) -> bool:
        return await self.stage.interrupt_response()

    async def close(self) -> None:
        if self.opened:
            await self.stage.__aexit__()
            self.opened = False


class BuilderConversation:
    """The one builder session, opened on the first message and kept for the conversation."""

    stage_name = "builder"

    def __init__(self, open_stage: Any) -> None:
        self._open_stage = open_stage
        self.stage: Stage | None = None
        self._said = False
        self.on_health: Any = None

    async def _opened(self, *, resume: bool = True) -> Stage:
        if self.stage is None:
            self.stage = await self._open_stage(resume=resume)
            await _enter(self.stage)
        return self.stage

    async def say(self, message: str, on_event: Any | None = None) -> Any:
        opening = self.stage is None
        stage = await self._opened()
        health = list(getattr(stage, "health_at_open", None) or []) if opening else []
        if health and not message.lstrip().startswith("/"):
            # Put first, so a resumed session that remembers an older, healthy suite cannot miss it.
            listed = "\n- ".join(health[:40]) + ("\n- and more" if len(health) > 40 else "")
            message = (
                "[The health check taken as this conversation opened found these broken:"
                f"\n- {listed}]\n\n" + message
            )
            if self.on_health is not None:
                self.on_health("\n".join(health))
        try:
            said = await stage.say(message, on_event=on_event)
        except StageIdleTimeout:
            # A running turn timing out is not a missing stored provider session.
            raise
        except Exception:
            if self._said:
                raise
            # A stored session that cannot be resumed (its transcript never reached the
            # platform) must not cost the conversation: start a fresh session; the kept
            # references still arrive with every message.
            traceback.print_exc()
            await self.close()
            said = await (await self._opened(resume=False)).say(message, on_event=on_event)
        self._said = True
        return said

    async def interrupt_response(self) -> bool:
        return await self.stage.interrupt_response() if self.stage is not None else False

    async def close(self) -> None:
        if self.stage is not None:
            await self.stage.__aexit__()
            self.stage = None


# Exceptions whose own text is the SDK's wire detail, not a reason anyone can act on. The
# traceback (printed where the turn fails) keeps that detail in the sandbox log.
_READABLE_TURN_EXCEPTIONS = {
    # claude-agent-sdk: a line of the Claude CLI's output that could not be parsed, or that
    # exceeded the SDK's message buffer.
    "CLIJSONDecodeError": "the builder's reply couldn't be read.",
}


def _turn_exception_reason(exc: BaseException) -> str:
    readable = _READABLE_TURN_EXCEPTIONS.get(type(exc).__name__)
    if readable is not None:
        return readable
    return f"{type(exc).__name__}: {_redact(str(exc))[:400]}"


def _is_valid_turn_spend_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if "usd" in entry:
        usd = entry["usd"]
        if (
            usd is not None
            and (
                isinstance(usd, bool)
                or not isinstance(usd, (int, float))
                or not math.isfinite(float(usd))
            )
        ):
            return False
    if "models" in entry:
        models = entry["models"]
        if models is not None and (
            not isinstance(models, list)
            or not all(isinstance(m, str) for m in models)
        ):
            return False
    for key, val in entry.items():
        if key in {"usd", "models"} or val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, int):
            return False
    return True


def _merge_usage(
    prior: dict[str, Any] | None, current: dict[str, Any]
) -> dict[str, Any]:
    """Combine prior-attempt usage with current-attempt usage for a retried turn."""
    if not isinstance(prior, dict) or not prior:
        return current
    merged: dict[str, Any] = dict(current)
    for key, val in prior.items():
        if key == "usd":
            merged["usd"] = round(
                max(0.0, float(val or 0.0))
                + max(0.0, float(current.get("usd") or 0.0)),
                6,
            )
        elif key == "models":
            prior_models = val if isinstance(val, list) else []
            cur_models = current.get("models")
            cur_list = cur_models if isinstance(cur_models, list) else []
            merged["models"] = sorted({*prior_models, *cur_list})
        elif isinstance(val, int) and not isinstance(val, bool):
            cur_val = current.get(key)
            cur_int = (
                cur_val
                if isinstance(cur_val, int) and not isinstance(cur_val, bool)
                else 0
            )
            merged[key] = max(0, val) + max(0, cur_int)
    return merged


class HostedChatRuntime:
    reviewed: ReviewedBuild | None = None
    # Whether this process's first opening has decided on the seed, and what it decided.
    _seed_taken = False
    _seed_outcome: tuple[str, list[str]] | None = None

    def __init__(
        self,
        *,
        client: ConversationClient,
        policy: EffectiveChatPolicy,
        workspace: Path,
        source: Path,
        job: dict[str, Any],
        reviewed_snapshot: Path | None = None,
        job_path: Path | None = None,
    ) -> None:
        self.client = client
        self.policy = policy
        self.workspace = workspace
        self.source = source
        self.job, self.reviewed = prepare_reviewed_build(
            job, workspace=workspace, source=source, snapshot=reviewed_snapshot, job_path=job_path,
        )
        job = self.job
        # A builder chat is always a hosted job: with no switch in it, actors are off.
        publish_actors_switch(job.get("metadata") if isinstance(job, dict) else None, hosted=True)
        from .scenario import seed_used_keys

        seed_used_keys(workspace, job.get("metadata"))
        backend = resolve()
        self.backend_name = backend.name
        self.event_store: Any = None
        if backend.name == "vertex-gemini":
            from google.adk.sessions import DatabaseSessionService

            session_db = (workspace / ".futureagi-adk.db").resolve()
            self.event_store = DatabaseSessionService(
                db_url=f"sqlite+aiosqlite:///{session_db.as_posix()}"
            )
        self.transcript_store = PlatformSessionStore(client)
        self.stopping = asyncio.Event()
        self._from_platform = False
        self._land_on_turn_complete = False
        self._turn_acknowledged_through = 0
        self._tool_names: dict[str, str] = {}
        # Calls to a tool the session was never offered (a name the model made up): logged, never shown as a card.
        self._unoffered_calls: set[str] = set()
        self._checkpoint_lock = asyncio.Lock()
        self._last_tool_checkpoint_at: float | None = None
        self._tool_checkpoint_debounce_seconds = _tool_checkpoint_debounce_seconds()
        # The message whose turn is running, and the one whose every change the person approved.
        self._turn_message_id = ""
        self._approved_all_in: str | None = None
        # A plan the person said yes to (`confirm_plan`): the message it answers, and the exact calls it still covers,
        # each by its digest (`_call_digest`), one use per listed call.
        self._plan_turn: str | None = None
        self._plan_left: Counter[str] = Counter()
        # One confirmation open at a time: the platform takes an answer to the latest only.
        self._confirming = asyncio.Lock()
        self._restart_after_turn = False
        # Endings the coordinator state already holds, as stored: each control-only checkpoint
        # adds only new or changed endings, not the whole history of them.
        self._endings: dict[str, dict[str, Any]] | None = None
        self._pending_endings: dict[str, dict[str, Any]] = {}
        self._checkpointed_journal: dict[str, str] = {}
        self._loose_ending_paths: set[Path] = set()
        self._skipped_endings: set[str] = set()
        # The rebuild command this sandbox runs.
        self._nudge: dict[str, Any] | None = None
        # The spend when the running turn began: every turn reports what it spent with its
        # ending, so the platform can meter a turn no build ledger covers.
        self._turn_spent: dict[str, Any] = {}
        self._turn_prior_usage: dict[str, Any] | None = None
        # The last report_update's arguments, and whether a write came after it.
        self._nudge_reported: dict[str, Any] = {}
        self._nudge_dirty = False
        self._last_health = ""
        # Set when the person answered a question in this turn, or when the opening health check
        # asked for a small repair: then consequential writes are allowed.
        self._opened_with: tuple[bool, bool] | None = None
        self._last_progress: Any = None
        self._last_finish_progress = 0.0
        self._idle_turns = 0
        # finish_build's last refusal (the environment it saw and what it said was missing) and how often in a row.
        self._finish_refused: tuple[str, tuple[str, ...]] | None = None
        self._finish_refusals = 0
        self._failed_turns = 0
        self._partial_turns = 0
        self._retry_at = 0.0
        self._last_failure_error = ""
        self._after_saved_guard = StepGuard("environment seal")
        self._reseal_guard = StepGuard("scenario reseal")
        self._composition_seal_guard = StepGuard("composition seal")
        self._nudge_guard = StepGuard("suite update check")
        # Set when an adaptation job's session opens: the binding work and its gates.
        self.workbench: Any = None
        # Set when this conversation edits a composition's suite: its verified workspace.
        self.composition: Any = None
        # Set when a design job's session opens: the design tools, whose state says whether the
        # design is finished or the session must be opened again.
        self.design_tools: Any = None
        # A design's proofs run on a PostgreSQL cluster this process starts on first use and
        # stops at exit; its superuser DSN stays in memory.
        self._design_cluster = ExitStack()
        self._design_dsn = ""
        # The design view's PostgreSQL proof, kept across the session's reopenings.
        self._view_proof: Any = None
        # True while `_ask` waits for the person, so a pending question on disk without one is
        # a parked question to ask again.
        self._asking = False
        self.conversation = self._conversation()
        if isinstance(self.conversation, BuilderConversation):
            if self.reviewed is not None:
                self.reviewed.persist_pin(workspace)
            # What the sandbox started from is what the environment holds, unless an earlier
            # sandbox of this conversation already recorded otherwise.
            self._mint_published()

    def _step_guard(self, attr: str, label: str) -> StepGuard:
        """Return a per-runtime StepGuard, initializing lazily when constructed without __init__."""
        guard = getattr(self, attr, None)
        if guard is None:
            guard = StepGuard(label)
            setattr(self, attr, guard)
        return guard

    def _conversation(self) -> BuilderConversation | CoordinatorConversation:
        if self._side_chat():
            return self._coordinator()
        # One harness for the environment's whole life: it builds, talks, changes and repairs.
        builder = BuilderConversation(self._open_builder)
        builder.on_health = self._note_health
        return builder

    async def _open_builder(self, *, resume: bool = True) -> Stage:
        from .builder import BUILDER

        if self._designing():
            stage = await self._open_for_designing()
        elif self._adapting():
            stage = await self._open_for_adapting()
        elif self._composing():
            stage = await self._open_for_composition()
        else:
            # A reading the platform handed this build is used before anything opens.
            await asyncio.to_thread(self._take_seed)
            from .seed_contract import seed_beside

            contract = load_contract(self.workspace)
            if contract is None and self._is_website_job():
                await self._run_website_capture()
                contract = load_contract(self.workspace)
            if contract is None and seed_beside(self.workspace).exists() and (
                (self.workspace / FAILURE_FILE).exists() or self._build_is_over()
            ):
                raise RuntimeError("The build stopped before the approved design could be used.")
            self._opened_with = self._what_exists()
            if not self._opened_with[1]:
                if contract is not None:
                    try:
                        # What follows a saved contract is done before the world stage opens.
                        await run_blocking_with_progress(
                            self._after_saved,
                            max_duration_seconds=600.0,
                            bridge=self._make_progress_bridge(),
                            keepalive_message="sealing environment",
                            guard=self._step_guard("_after_saved_guard", "environment seal"),
                        )
                    except StepAbandonedError as exc:
                        await self._fail_on_seal_timeout(exc, code="step_abandoned")
                        self.stopping.set()
                        raise
                    except Exception as exc:  # noqa: BLE001 - the world stage opens without it; it is tried again after a turn, at finish_build and at the next opening
                        from .seed_contract import print_trace

                        print(
                            f"source model not written before the world stage; class: {type(exc).__name__}",
                            file=sys.stderr,
                            flush=True,
                        )
                        print_trace(exc)
                stage = self._open_for_building(contract)
            else:
                try:
                    overview = await self.client.overview()
                except ConversationTransportError:
                    overview = None
                stage = self._open_built(contract, overview)
        # A design's approval is its gate: per-call confirmations do not apply to it.
        if not self._control_only() and not self._designing() and self._nudge is None:
            self._guard(stage.spec)
        capabilities = self.client.capabilities
        stage.configure(
            apply_chat_policy(
                replace(
                    stage.spec,
                    conversation=ConversationSession(
                        app_name=capabilities.identity.app_name,
                        user_id=capabilities.identity.user_id,
                        session_id=f"{capabilities.conversation_id}-{BUILDER}",
                        event_store=self.event_store,
                        transcript_store=self.transcript_store,
                        resume_session_id=(
                            self._provider_sessions().get(f"{self.backend_name}:{BUILDER}")
                            if resume
                            else None
                        ),
                        config_dir=str(self.workspace / ".claude"),
                        turn_context={**self.client.turn_context, "stage": BUILDER},
                        streaming=True,
                    ),
                ),
                stage=BUILDER,
                policy=self.policy,
            )
        )
        if stage.tool_progress_at is None:
            stage.tool_progress_at = lambda: self._last_finish_progress
        if self._control_only():
            stage.validation_progress = self._progress_mark
        return stage

    def _hosted_prompt(self) -> str:
        from .input_needed import load_user_inputs, user_inputs_guidance

        base = (
            "\n\n## Hosted conversation behavior\n"
            "Reply directly to the user in this conversation. First check the capability "
            "boundaries below. Refuse unsupported changes immediately. Never describe "
            "requested work as completed until a tool result proves it."
            + _HOSTED_CHAT_CAPABILITIES
        )
        guidance = user_inputs_guidance(load_user_inputs(None))
        if not guidance:
            return base
        return (
            base
            + "\n\n## User inputs provided to resume this build\n"
            + "\n".join(f"- {line}" for line in guidance)
        )

    def _adapting(self) -> bool:
        """An adaptation job: the harness binds the person's agent to a prebuilt environment."""
        return isinstance((self.job.get("metadata") or {}).get("adaptation"), dict)

    def _is_website_job(self) -> bool:
        """Whether this hosted build targets a source-less website (URL-to-Gym)."""
        source = self.job.get("source")
        if isinstance(source, Mapping):
            if str(source.get("kind") or "").strip().lower() == "website":
                return True
        metadata = self.job.get("metadata")
        if isinstance(metadata, Mapping):
            if str(metadata.get("source_kind") or "").strip().lower() == "website":
                return True
            req = metadata.get("url_gym_request")
            if isinstance(req, Mapping) and str(req.get("url") or "").strip():
                return True
        return False

    def _website_job_spec(self) -> Any:
        from .job import HarnessJob

        job_doc = dict(self.job)
        source = dict(job_doc.get("source") or {}) if isinstance(job_doc.get("source"), Mapping) else {}
        metadata = job_doc.get("metadata") if isinstance(job_doc.get("metadata"), Mapping) else {}
        req = metadata.get("url_gym_request") if isinstance(metadata, Mapping) else None
        if not isinstance(source.get("website"), Mapping) and isinstance(req, Mapping) and str(req.get("url") or "").strip():
            source["kind"] = "website"
            source["website"] = dict(req)
            job_doc["source"] = source
        elif str(source.get("kind") or "").strip().lower() != "website" and isinstance(source.get("website"), Mapping):
            source["kind"] = "website"
            job_doc["source"] = source
        return HarnessJob.model_validate(job_doc)

    async def _run_website_capture(self) -> dict[str, Any]:
        """Run the URL-to-Gym capture -> classify -> replay-compile pipeline before opening the builder."""
        if (self.workspace / FAILURE_FILE).exists() or self._build_is_over():
            raise RuntimeError("The build stopped before website capture could run.")

        from .browser_environment import refuse_saved_contract
        from .outbound import redact_outbound_text
        from .url_gym.blueprint import CaptureFailureError
        from .url_gym.pipeline import DEFAULT_HOSTED_SECRETS_PATH, run_website_capture_pipeline

        job_spec = self._website_job_spec()
        raw_secrets_env = os.environ.get("ALK_HOSTED_SECRETS_PATH", "").strip()
        if raw_secrets_env:
            secrets_path: Path | None = Path(raw_secrets_env)
        elif DEFAULT_HOSTED_SECRETS_PATH.is_file():
            secrets_path = DEFAULT_HOSTED_SECRETS_PATH
        else:
            secrets_path = None

        def emit(event_type: str, stage: str, **fields: Any) -> None:
            logger.info(
                "hosted_chat_website_capture_event type=%s stage=%s keys=%s",
                event_type,
                stage,
                sorted(fields.keys()),
            )

        try:
            outcome = await run_website_capture_pipeline(
                job_spec,
                self.workspace,
                emit=emit,
                secrets_path=secrets_path,
            )
        except (CaptureFailureError, ReleaseError, ValueError, RuntimeError) as exc:
            safe_msg = redact_outbound_text(str(exc))
            if not (self.workspace / FAILURE_FILE).exists():
                self._write_build_failure(
                    FailureDomain.ENVIRONMENT,
                    "website_capture_failed",
                    safe_msg,
                )
            with suppress(Exception):
                await self.client.emit(
                    "assistant_message",
                    message_id=str(uuid.uuid4()),
                    stage="capturing_site",
                    payload={"text": f"Website capture stopped: {safe_msg}", "error": "website_capture_failed"},
                )
            self.stopping.set()
            raise

        updated_meta = getattr(job_spec, "metadata", None)
        if isinstance(updated_meta, Mapping):
            self.job["metadata"] = dict(updated_meta)

        refusal = refuse_saved_contract(
            self.workspace,
            updated_meta if isinstance(updated_meta, Mapping) else {},
        )
        if refusal is not None:
            self.stopping.set()
            raise ReleaseError(refusal, f"Website capture contract refused: {refusal}")

        with suppress(ConversationTransportError):
            await self._checkpoint(force=True)
        return outcome

    async def _open_for_adapting(self) -> Stage:
        from . import spend
        from .adaptation.hosted import load_workbench
        from .builder import open_for_adapting

        # The platform reads this ledger before the sandbox is deleted and bills it as authoring.
        spend.journal_to(self.workspace / "cost.json")
        self.workbench = await load_workbench(self.workspace)
        return open_for_adapting(
            self.workbench,
            approve=self._approve,
            ask=self._ask,
            hosted_prompt=(
                "\n\n## Hosted conversation behavior\n"
                "Reply directly to the user in this conversation. Never describe requested work "
                "as completed until a tool result proves it."
            ),
        )

    def _designing(self) -> bool:
        """A design job: the harness designs an environment from requirements (and a template)."""
        return isinstance((self.job.get("metadata") or {}).get("design"), dict)

    async def _open_for_designing(self) -> Stage:
        from . import spend
        from .container_image.hosted import load_hosted_container_image
        from .design.hosted import OUTPUT, design_job, wait_for_design
        from .design.session import open_for_designing

        # The platform reads this ledger before the sandbox is deleted and bills it as authoring.
        spend.journal_to(self.workspace / "cost.json")
        # A resumed design file predates validation for this launch.
        job_spec = design_job(self.job)
        attempt_id = job_spec.attempt_id
        await wait_for_design(self.workspace, attempt_id)
        container_image = (
            load_hosted_container_image(self.workspace, job_spec.container_image)
            if job_spec.container_image is not None
            else None
        )
        if self._view_proof is None:
            from .design.proof import ViewProof

            self._view_proof = ViewProof(self.workspace, self._design_postgres)
        stage, self.design_tools = open_for_designing(
            self.workspace,
            approve=self._approve_design,
            ask=self._ask,
            postgres_dsn=self._design_postgres,
            output=self.workspace / OUTPUT,
            view_proof=self._view_proof,
            attempt_id=attempt_id,
            before_validation=self._checkpoint_design_validation,
            validation_update=self._design_validation_update,
            container_image=container_image,
            hosted_prompt=(
                "\n\n## Hosted conversation behavior\n"
                "Reply directly to the person in this conversation. Never describe work as done "
                "until a tool result proves it."
            ),
        )
        if stage.tool_progress_at is None:
            stage.tool_progress_at = lambda: self._last_finish_progress
        return stage

    async def _checkpoint_design_validation(self) -> None:
        # The approved world is stable here: validation has not started yet. Design
        # conversations normally keep only their journal, which cannot restore a copy.
        try:
            async with self._checkpoint_lock:
                checkpoint = await self.client.checkpoint(self.workspace)
            await self.client.emit("checkpoint_committed", payload=checkpoint)
        except ConversationLeaseEnded:
            raise
        except ConversationTransportError:
            # Recovery is best effort. A storage outage must not prevent a local proof.
            traceback.print_exc()

    async def _design_validation_update(self, progress: dict[str, Any]) -> None:
        try:
            await self.client.emit(
                "authoring_activity",
                payload={"event_type": "design_validation_progress", "event": progress},
            )
        except ConversationLeaseEnded:
            raise
        except ConversationTransportError:
            # A lost UI update must not invalidate a real proof. The next update
            # carries the latest counts; the final tool result remains authoritative.
            traceback.print_exc()

    async def _emit_progress(
        self, message: str, *, event_type: str = "tool_progress"
    ) -> None:
        """Emit a tool progress update to the hosted conversation event stream."""
        conversation = getattr(self, "conversation", None)
        stage_name = getattr(conversation, "stage_name", None) or "builder"
        try:
            await self.client.emit(
                "authoring_activity",
                stage=stage_name,
                payload={
                    "event_type": event_type,
                    "event": {"text": message, "message": message},
                },
            )
        except ConversationLeaseEnded:
            pass
        except Exception:  # noqa: BLE001 - progress updates must not fail tool calls
            traceback.print_exc()

    def _record_tool_progress(self, timestamp: float) -> None:
        self._last_finish_progress = timestamp

    def _make_progress_bridge(
        self, *, event_type: str = "tool_progress"
    ) -> AsyncProgressBridge:
        """Return a thread-safe progress bridge bound to the current event loop."""
        return AsyncProgressBridge(
            lambda message: self._emit_progress(message, event_type=event_type),
            on_timestamp=self._record_tool_progress,
        )

    def _design_postgres(self) -> str:
        if not self._design_dsn:
            from .adaptation.scratch_postgres import scratch_cluster

            self._design_dsn = self._design_cluster.enter_context(scratch_cluster())
        return self._design_dsn

    async def _approve_design(self, question: str, options: list[dict[str, str]]) -> str:
        from .design.edits import Answer

        payload: dict[str, Any] = {"question": question, "options": options, **self._proposal_shown()}
        answer = await self._ask("propose_design", payload, None)
        return Answer(_answer_text(answer), _sent_edits(answer))

    def _proposal_shown(self) -> dict[str, Any]:
        """The pending proposal as the platform's review page shows it, and the edits it takes."""
        from .design.edits import offer
        from .design.reviewed_sources import load_evidence, proposal_rule_sources
        from .design.workspace import load_design

        design = load_design(self.workspace)
        proposal = design.pending_proposal
        if not proposal:
            return {}
        shown: dict[str, Any] = {"design_proposal": proposal.model_dump(), "design_edits": offer(proposal)}
        if design.reviewed_source:
            links = proposal_rule_sources(proposal.rules, load_evidence(self.workspace, design))
            if links:
                shown["design_proposal"]["rule_sources"] = links
        return shown

    def _edits_refused(self, said: str, edits: Any) -> dict[str, str] | None:
        if not isinstance(edits, dict) or not self._designing():
            return None
        from .design.tools import edits_refusal

        try:
            refused = edits_refusal(self.workspace, said, edits)
        except ReleaseError:
            return None
        return refused.refusal() if refused else None

    def _composing(self) -> bool:
        """A composition's chat: the suite of a prebuilt environment bound to the person's agent."""
        from .composition_edit import is_composition

        return is_composition(self.workspace)

    async def _open_for_composition(self) -> Stage:
        from .builder import open_for_composition
        from .composition_edit import SuiteProof, open_composition

        self.composition, laid_out = await asyncio.to_thread(open_composition, self.workspace)
        if laid_out:
            # The working copy is the composition's suite as published: nothing is unsaved yet.
            self._write_dotfile(_PUBLISHED, {"fingerprint": self._environment_fingerprint()})
        if self._view_proof is not None:
            await asyncio.to_thread(self._view_proof.close)
        self._view_proof = SuiteProof(self.composition, self._design_postgres)
        return open_for_composition(
            self.composition,
            platform=self._builder_platform_server(),
            ask=self._ask,
            hosted_prompt=self._hosted_prompt(),
            check_opening_health=not getattr(self, "_land_on_turn_complete", False),
            postgres_proof=self._view_proof.scenario if self._view_proof.needed() else None,
            progress_factory=self._make_progress_bridge,
        )

    async def _seal_composition(self) -> dict[str, Any] | None:
        """Seal the edited suite as a child of the composition's and prove the binding against
        it. None when the change is ready to publish; otherwise the result to report."""
        from .adaptation.scratch_postgres import scratch_cluster
        from .composition_edit import (
            CompositionEditError,
            open_composition,
            plan_change,
            seal_change,
        )

        def seal() -> dict[str, Any] | None:
            if self.composition is None:
                self.composition, _laid_out = open_composition(self.workspace)
            plan = plan_change(self.composition)
            if plan is None:
                return None
            with scratch_cluster() as dsn:
                return seal_change(plan, postgres_dsn=dsn)

        try:
            sealed = await run_blocking_with_progress(
                seal,
                max_duration_seconds=600.0,
                bridge=self._make_progress_bridge(),
                keepalive_message="sealing suite changes",
                guard=self._step_guard("_composition_seal_guard", "composition seal"),
            )
        except CompositionEditError as exc:
            return {"applied": False, "code": exc.code, "message": exc.message[:2000]}
        except StepAbandonedError as exc:
            await self._fail_on_seal_timeout(exc, code="step_abandoned")
            return {"applied": False, "code": "step_abandoned", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - reported to the model, never swallowed
            traceback.print_exc()
            return {
                "applied": False,
                "code": "composition_seal_failed",
                "message": f"the edited suite could not be sealed: {exc}"[:600],
            }
        if sealed is None:
            self._write_dotfile(_PUBLISHED, {"fingerprint": self._environment_fingerprint()})
            return {"applied": True, "unchanged": True, "message": "the suite is unchanged; nothing to save"}
        return None

    async def _approve(self, question: str, options: list[str]) -> str:
        """The person's answer to a question code asks, not the model."""
        answer = await self._ask(
            "finish_adaptation",
            {
                "question": question,
                "options": options,
                # The same review as data, for the platform's review page.
                "data": getattr(self.workbench, "recovery", None) or self.workbench.approval_data(),
            },
            None,
        )
        content = answer.get("content") if isinstance(answer, dict) else None
        return "\n".join(str(part.get("text") or "") for part in content or [])

    def _open_built(self, contract: Any, overview: Any) -> Stage:
        from .builder import environment_brief, open_builder
        from .job import HarnessJob
        from .nudge import ENVIRONMENT
        from .understand import job_requires_tool_entrypoints

        try:
            parsed_job = HarnessJob.model_validate(self.job)
        except Exception:  # noqa: BLE001
            parsed_job = None
        source_root = self.source if self.source.is_dir() else None
        # World tools and the planner must see each other's edits on the first build too.
        # Separate loads leave aim_for/submit_scenario reporting newly added goals missing.
        catalogue = load_catalogue(self.workspace)
        world = self._control_only() or (self._nudge or {}).get("stage") == ENVIRONMENT
        deferred_landing = getattr(self, "_land_on_turn_complete", False)
        stage = open_builder(
            contract,
            brief=environment_brief(contract, self.workspace, overview),
            out=self.workspace,
            source_root=source_root,
            platform=self._builder_platform_server(),
            ask=self._ask,
            hosted_prompt=self._hosted_prompt(),
            sealed=not self._control_only() and not deferred_landing,
            check_opening_health=not deferred_landing,
            # While building, the world itself (tools, data, caller prompt) can still change; once built, only the cast.
            more_servers=self._world_servers(contract, catalogue)
            if world
            else self._cast_servers(contract),
            catalogue=catalogue,
            reviewed=self.reviewed,
            removed_lookup=self._removed_with_key,
            tab_status=self._tab_status,
            progress_factory=self._make_progress_bridge,
            require_tool_entrypoints=job_requires_tool_entrypoints(parsed_job, source_root),
        )
        if self._nudge is not None:
            self._nudge_tools(stage, catalogue)
        if stage.tool_progress_at is None:
            stage.tool_progress_at = lambda: self._last_finish_progress
        return stage

    def _cast_servers(self, contract: Any) -> dict[str, Any] | None:
        from .world.tools import ACTOR_SERVER, actor_tools_server

        server = actor_tools_server(contract, self.workspace)
        return {ACTOR_SERVER: server} if server is not None else None

    def _world_servers(self, contract: Any, catalogue: Any = None) -> dict[str, Any]:
        from .build import open_stage as build_stage

        stage, _ = build_stage(
            contract,
            out=self.workspace,
            source_root=str(self.source if self.source.is_dir() else ""),
            deferred_runtime=True,
            catalogue=catalogue,
            isolate_source=True,
        )
        return dict(stage.spec.servers)

    def _nudge_tools(self, stage: Stage, catalogue: Any) -> None:
        """Only the rebuild stage's tools, with report_update; a suite turn never renames."""
        from . import nudge
        from .scenario_tools import SCENARIO_SERVER
        from .source_folder import saved_folder
        from .world.tools import WORLD_SERVER

        command = self._nudge or {}
        servers = dict(stage.spec.servers)
        world: dict[str, Any] | None = None
        if command.get("stage") == nudge.ENVIRONMENT:
            allowed = nudge.ENVIRONMENT_TOOLS
            if WORLD_SERVER in servers:
                world = {}
                servers[WORLD_SERVER] = nudge.track_world(
                    servers[WORLD_SERVER],
                    world,
                    self.source,
                    saved_folder(self.workspace),
                )
        else:
            allowed = nudge.SUITE_TOOLS
            servers[SCENARIO_SERVER] = nudge.guard_renames(
                servers[SCENARIO_SERVER], self.workspace
            )
        servers[nudge.NUDGE_SERVER] = nudge.nudge_server(
            self.workspace,
            command,
            source=self.source,
            catalogue=catalogue,
            kept=stage.kept,
            reported=self._nudge_reported,
            world=world,
            progress_factory=self._make_progress_bridge,
            report_guard=self._step_guard("_nudge_guard", "suite update check"),
        )
        stage.configure(
            nudge.filtered_spec(replace(stage.spec, servers=servers), allowed)
        )

    def _open_for_building(self, contract: Any) -> Stage:
        from .builder import open_for_building
        from .job import HarnessJob
        from .sources import resolve

        metadata = self.job.get("metadata") or {}
        name = str(metadata.get("agent_name") or self.job.get("name") or "agent")
        kind = str(metadata.get("source_kind") or "repo")
        try:
            job = HarnessJob.model_validate(self.job)
        except Exception:  # noqa: BLE001 - the evals offered are optional context
            job = None
        profile = self._provider_profile(job) if job is not None else None
        resolved_kind = agent_source_kind(job, profile) if job is not None else None
        if resolved_kind == "provider":
            source = resolve("provider", name=name, profile=profile or {}, scratch=str(self.source))
        elif resolved_kind == "cua_endpoint":
            source = resolve("cua_endpoint", name=name, job=job, scratch=str(self.source))
        else:
            source = resolve(
                kind if kind in {"repo", "spec"} else "repo",
                name=name,
                root=str(self.source),
                subfolder=(self.job.get("source") or {}).get("subfolder"),
            )
        return open_for_building(
            contract,
            out=self.workspace,
            source=source,
            job=job,
            platform=self._builder_platform_server(),
            ask=self._ask,
            hosted_prompt=self._hosted_prompt(),
            reviewed=self.reviewed,
        )

    def _provider_profile(self, job: Any) -> dict[str, Any] | None:
        """The provider's definition the build process fetched, shared with this one through its cache.

        The fetch needs the provider credential, which only the build process holds, so this
        waits briefly for its cache rather than opening without the agent's definition.
        """
        cache = self.source.parent / _PROVIDER_PROFILE
        for _ in range(60):
            try:
                profile = _load_provider_import_profile(job, None, cache)
                break
            except RuntimeError:
                time.sleep(1)
        else:
            raise RuntimeError("the provider's definition was not fetched by the build process")
        if profile is not None:
            if not cache.is_file():
                cache.write_text(json.dumps(profile, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.environ[PROVIDER_IMPORT_PROFILE_PATH_ENV] = str(cache)
        return profile

    def _what_exists(self) -> tuple[bool, bool]:
        """Whether the workspace has a contract, and a world: what the harness's tools follow."""
        from .world.snapshot import saved as world_saved

        return load_contract(self.workspace) is not None, bool(world_saved(self.workspace))

    def _guard(self, spec: SessionSpec) -> None:
        """Once the environment is published, consequential changes wait for the person's yes,
        whoever makes them: the builder or a sub-agent it briefed."""

        def guarded(servers: dict[str, Any]) -> dict[str, Any]:
            return {
                name: replace(server, tools=[self._confirmed(one) for one in server.tools])
                for name, server in servers.items()
            }

        spec.servers = guarded(spec.servers)
        spec.workers = {
            name: replace(worker, servers=guarded(worker.servers))
            for name, worker in spec.workers.items()
        }

    def _confirmed(self, spec: Any) -> Any:
        """A consequential tool that runs only once the person has said yes to this very call,
        or to every change made for the message being answered.

        A change to what a scenario tests, a removal, a replaced sub-goal, or a change to the world
        or contract does not run on the strength of the request alone: the person is asked to
        confirm the exact call, and only that answer runs it. A yes to every change runs the rest
        of that message's changes without asking, except a removal or a change to the world or
        contract; the next message asks again. Adding scenarios and surface edits do not ask.
        """
        if spec.name not in _NEEDS_CONFIRMATION:
            return spec
        handler = spec.handler

        async def guarded(args: dict[str, Any]) -> Any:
            if self._from_platform:
                if spec.name == "drop_actor":
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": "Not done: during the build and its check the environment keeps "
                                "the actors it lists. Give each a level in aim_for so some scenarios "
                                "include it; removing one is for the person to ask for in the chat.",
                            }
                        ],
                        "is_error": True,
                    }
                if spec.name in ("drop_scenarios", "drop_scenario") or (
                    spec.name in _SUBMITS and self._changes_situation(args)
                ):
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": "Not done: during the build and its check a scenario keeps the "
                                "situation it tests. Correct its answer key (solution, fixed values, "
                                "sub-goals, setup) for that same situation; if the agent fails it, that "
                                "is the agent's fault: report it in your summary.",
                            }
                        ],
                        "is_error": True,
                    }
                return await handler(args)
            if spec.name in _SUBMITS and not self._changes_meaning(args):
                return await handler(args)
            if spec.name == "add_sub_goal" and not self._replaces_sub_goal(args):
                return await handler(args)
            digest = _call_digest(spec.name, args)
            if self._plan_turn == self._turn_message_id and self._plan_left[digest] > 0:
                # This very call is part of the plan the person said yes to for this message: asked once, not again.
                self._plan_left[digest] -= 1
                return await handler(args)
            alone = spec.name in _ASKS_ALONE
            async with self._confirming:
                if alone or self._approved_all_in != self._turn_message_id:
                    answer = await self._ask(
                        spec.name,
                        {
                            "question": f"Confirm this change: {spec.name} "
                            + json.dumps(args, sort_keys=True, default=str, indent=1, ensure_ascii=False),
                            "options": [_CONFIRM, "No"] if alone else [_CONFIRM, _CONFIRM_ALL, "No"],
                            # Only an option confirms a change, so the person answers with one, never in their words.
                            "options_only": True,
                        },
                        None,
                    )
                    said = " ".join(
                        str(part.get("text") or "") for part in (answer.get("content") or [])
                    ).strip() if isinstance(answer, dict) else ""
                    if said == _CONFIRM_ALL and not alone:
                        self._approved_all_in = self._turn_message_id
                    elif said != _CONFIRM:
                        return {
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Not done: the person did not confirm this change "
                                    f"(they said: {said or 'nothing'}). Leave it undone and "
                                    "follow what they said.",
                                }
                            ],
                            "is_error": True,
                        }
            return await handler(args)

        return replace(spec, handler=guarded)

    async def _confirm_plan(self, changes: list[Any]) -> dict[str, Any]:
        """One question for a whole plan. Each change is a tool and the exact arguments it will be called with; the
        person reads each as this tool renders it from those arguments (`_call_line`), never the model's own summary,
        and answers once. On yes, only those exact calls run unasked, each once."""
        listed = [
            (str(one.get("tool") or "").strip(), one.get("arguments"))
            for one in changes
            if isinstance(one, dict)
        ]
        listed = [(tool, arguments) for tool, arguments in listed if tool and isinstance(arguments, dict)]
        if not listed or len(listed) != len(changes):
            return {"content": [{"type": "text", "text": "List each change as its tool and the exact arguments you "
                                 "will call it with."}], "is_error": True}
        yes = f"Yes, apply these {len(listed)} changes" if len(listed) > 1 else "Yes, apply this change"
        # A submission matching no kept case adds one, which the person sees said outright, not inferred.
        kept = getattr(getattr(self.conversation, "stage", None), "kept", None) or []
        added = [_adds_a_case(tool, arguments, kept) for tool, arguments in listed]
        async with self._confirming:
            answer = await self._ask(
                "confirm_plan",
                {
                    "question": (f"Apply these {len(listed)} changes?" if len(listed) > 1 else "Apply this change?")
                    + (
                        f" {sum(added)} of them {'adds a new scenario' if sum(added) == 1 else 'add new scenarios'}."
                        if any(added)
                        else ""
                    )
                    + "\n"
                    + "\n".join(
                        f"{at}. {'NEW SCENARIO: ' if new else ''}{_call_line(tool, arguments)}"
                        for at, ((tool, arguments), new) in enumerate(zip(listed, added), 1)
                    ),
                    "options": [yes, "No"],
                    "options_only": True,
                },
                None,
            )
        said = (
            " ".join(str(part.get("text") or "") for part in (answer.get("content") or [])).strip()
            if isinstance(answer, dict)
            else ""
        )
        if said != yes:
            return {
                "content": [{"type": "text", "text": f"The person did not approve the plan (they said: "
                             f"{said or 'nothing'}). Make none of these changes; follow what they said."}],
                "is_error": True,
            }
        self._plan_turn = self._turn_message_id
        self._plan_left = Counter(_call_digest(tool, arguments) for tool, arguments in listed)
        return {"content": [{"type": "text", "text": f"Approved: make the {len(listed)} listed calls now, each with "
                             "exactly the arguments listed; any other call is asked about on its own."}]}

    def _changes_situation(self, args: dict[str, Any]) -> bool:
        """Whether a submission changes what an existing scenario tests, not how it is graded."""
        return self._changes(
            args,
            (
                "instruction",
                "use_case",
                "branch",
                "tests",
                "coverage",
                "fixture",
                "actors",
            ),
            whole_persona=True,
        )

    def _replaces_sub_goal(self, args: dict[str, Any]) -> bool:
        return any(one.name == args.get("name") for one in load_catalogue(self.workspace).sub_goals)

    def _changes_meaning(self, args: dict[str, Any]) -> bool:
        """Whether a submission rewrites an existing scenario's test rather than its surface."""
        return self._changes(
            args,
            (
                "instruction",
                "use_case",
                "branch",
                "sub_goals",
                "solution",
                "actors",
            ),
        )

    def _changes(self, args: dict[str, Any], fields: tuple[str, ...], whole_persona: bool = False) -> bool:
        """Whether a submission changes any of these fields of an existing scenario, or who its person is.

        `whole_persona` compares the persona the submission would save, so a changed language or a
        dropped persona counts: a submission replaces the scenario rather than patching it.
        """
        from .scenario_tools import edited, load_scenarios

        scenario_key = str(args.get("scenario_key") or "")
        target = next(
            (
                one
                for one in load_scenarios(self.workspace)
                if scenario_key and one.scenario_key == scenario_key
            ),
            None,
        )
        name = str(args.get("name") or "") if target is None else target.name
        # What the submission names, a field it clears included.
        cleared = [str(path) for path in args.get("clear") or ()]
        named = set(args) | {path.split(".")[0] for path in cleared}
        sent = set(args.get("persona") or {}) | {
            path.split(".", 1)[1] for path in cleared if path.startswith("persona.")
        }
        if "persona" in cleared:
            sent |= {"name", "gender", "age_group"}
        change = args if target is None else edited(target, args)
        path = self.workspace / "scenarios" / name / "scenario.json"
        try:
            held = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        from .folder import clean_scenario_document
        from .scenario import Scenario

        # The saved file was cleaned when it was written, so the submission is cleaned the same
        # way before the two are compared; an unchanged scenario would otherwise read as changed.
        try:
            saved_now = Scenario.model_validate(held).model_dump()
            submitted = Scenario.model_validate(
                change if target is not None else {**held, **change}
            ).model_dump()
        except ValueError:
            saved_now, submitted = held, {**held, **change}
        saved_now, submitted = (
            clean_scenario_document(saved_now),
            clean_scenario_document(submitted),
        )
        if any(
            field in named and submitted.get(field) != saved_now.get(field)
            for field in fields
        ):
            return True
        persona = clean_scenario_document({"persona": change.get("persona") or {}})[
            "persona"
        ]
        before = clean_scenario_document({"persona": held.get("persona") or {}})[
            "persona"
        ]
        if whole_persona:
            from .scenario import Persona

            def saved(one: dict[str, Any]) -> dict[str, Any]:
                return (
                    Persona.model_validate(one).model_dump(exclude_defaults=True)
                    if one
                    else {}
                )

            try:
                return saved(persona) != saved(before)
            except (
                ValueError
            ):  # an unreadable persona is never a safe unattended change
                return True
        return any(
            field in sent and persona.get(field) != before.get(field)
            for field in ("name", "gender", "age_group")
        )

    def _builder_platform_server(self):
        def text(value: Any, *, error: bool = False) -> dict[str, Any]:
            body = value if isinstance(value, str) else json.dumps(value, indent=1, sort_keys=True)
            return {"content": [{"type": "text", "text": body}], "is_error": error}

        async def call(request: Awaitable[dict[str, Any]]) -> dict[str, Any]:
            try:
                return text(await request)
            except ConversationTransportError as exc:
                return text(str(exc), error=True)

        @tool(
            "find_scenarios",
            "Read the environment's scenarios exactly as the Scenarios tab shows them, with each "
            "one's tab number. Returns total_scenarios (the whole suite), matching (how many fit "
            "what you asked) and one page of rows. Narrow with any of: `numbers` (tab numbers, "
            'e.g. [12, 250, 499]), `ranges` (e.g. [{"from": 3, "to": 7}]), `names`, `search` (every word must match a '
            "scenario's name, situation, use case or branch), `filters` (field to a list of "
            'values, e.g. {"persona.accent": ["Indian"]}; fields: use_case, persona.name, '
            "persona.accent, persona.languages, persona.age_group, persona.gender, "
            "persona.location, persona.personality, persona.communication_style, "
            "background_noise, coverage.overlay, coverage.overlay_intensity, coverage.task, "
            "sub_goals, keywords; append _not to exclude). `full` returns every field. Pages "
            "hold up to 100 rows. `removed` reads instead the cases this environment had and no longer holds, "
            "each with its scenario_key, the saved suite_version it last existed in and its content, to restore "
            "one or copy it.",
            schema(
                {
                    "numbers": _NUMBERS,
                    "ranges": _RANGES,
                    "names": {"type": "array", "items": {"type": "string"}},
                    "search": str,
                    "filters": {"type": "object"},
                    "page": int,
                    "page_size": int,
                    "full": bool,
                    "removed": bool,
                },
                [],
            ),
        )
        async def find_scenarios(args: dict[str, Any]) -> dict[str, Any]:
            query = {key: value for key, value in args.items() if value not in (None, "", [], {})}
            if not query.get("removed"):

                async def hinted() -> Any:
                    answer = await self.client.scenarios(query)
                    removed: list[dict[str, Any]] = []
                    if query.get("names") or query.get("search"):
                        try:
                            removed = _removed_matching(await self.client.scenarios({"removed": True}), query)
                        except ConversationTransportError:
                            # The suite's own rows still answer; only the removed ones are not shown.
                            removed = []
                        from .scenario_tools import remember_removed

                        remember_removed(self.workspace, removed)
                    return _with_removed_hint(answer, query, removed)

                return await call(hinted())
            try:
                answer = await self.client.scenarios(query)
            except ConversationTransportError as exc:
                return text(str(exc), error=True)
            from .scenario_tools import remember_removed

            # Kept so a restore of one of them can say what it changed.
            remember_removed(self.workspace, (answer or {}).get("rows"))
            return text(answer)

        @tool(
            "save_changes",
            "Put every change made in this conversation under the environment's Unsaved changes: scenarios "
            "added, rewritten or dropped, sub-goals and contract corrections. Seals them so runs play them, and "
            "returns exactly what changed by tab number. Until this says applied, nothing you changed is there. "
            "Under Unsaved changes is not a saved version: the person keeps them as one with Validate, then Save. "
            "`force` reseals and publishes even when nothing changed here, to repair a sealed bundle or index out "
            "of step.",
            schema({"force": bool}, []),
        )
        async def save_changes(args: dict[str, Any]) -> dict[str, Any]:
            if self._control_only() and not self._side_chat():
                # While building, the bundle is the build's own (sealed by finish_build), not a published
                # environment a chat edit reseals: resealing it here fails on its schema and teaches nothing.
                return text(
                    "Nothing is saved by hand while the environment is being built: finish_build checks, seals "
                    "and saves it. Call finish_build when the build is complete."
                )
            if getattr(self, "_land_on_turn_complete", False):
                return text(
                    {
                        "applied": True,
                        "deferred_to_turn_end": True,
                        "message": "Kept in this workspace; the platform takes these scenarios when this turn finishes.",
                    }
                )
            result = await self._save_changes(force=bool(args.get("force")))
            return text(result, error=not result.get("applied"))

        @tool(
            "read_runs",
            "The environment's runs, newest first, or with `run_id` one run's calls: each "
            "scenario's number and name, pass or fail, every sub-goal with whether it held and "
            "why, turns, duration and how the call ended. `wait` with a `run_id` holds until "
            "that run has finished or a few minutes have passed; a run still going says so, and "
            "you wait on it again.",
            schema({"run_id": str, "limit": int, "wait": bool}, []),
        )
        async def read_runs(args: dict[str, Any]) -> dict[str, Any]:
            run_id, limit = str(args.get("run_id") or ""), int(args.get("limit") or 10)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _RUN_WAIT_SECONDS
            try:
                result = await self.client.runs(run_id, limit)
                while (
                    args.get("wait")
                    and run_id
                    and result.get("state") not in _RUN_FINISHED | {None}
                    and loop.time() < deadline
                    and not self.stopping.is_set()
                ):
                    await asyncio.sleep(min(_RUN_POLL_SECONDS, deadline - loop.time()))
                    result = await self.client.runs(run_id, limit)
            except ConversationTransportError as exc:
                return text(str(exc), error=True)
            return text(result)

        @tool(
            "run_scenarios",
            "Start a run of the numbered scenarios against the agent, each played `repeats` times "
            "(1 to 20). Every call costs time and money: confirm the numbers and repeats with the "
            "person first unless they said exactly what to run. Changes in this chat are put under Unsaved changes first.",
            schema({"numbers": _NUMBERS, "ranges": _RANGES, "repeats": int}, []),
        )
        async def run_scenarios(args: dict[str, Any]) -> dict[str, Any]:
            if not args.get("numbers") and not args.get("ranges"):
                return text({"started": False, "because": "name the scenarios by `numbers` or `ranges`"}, error=True)
            saved = await self._save_changes()
            if not saved.get("applied"):
                return text({"started": False, "because_not_saved": saved}, error=True)
            return await call(
                self.client.start_run(
                    [int(one) for one in args.get("numbers") or []],
                    list(args.get("ranges") or []),
                    max(1, int(args.get("repeats") or 1)),
                )
            )

        @tool(
            "remember",
            "Record something this conversation must not lose when it is summarised: a decision "
            "taken, a confirmation you are waiting for, an open question, or a fact the person "
            "told you. Kept notes come back at the start of every message. `resolve` takes the "
            "number of a note that no longer applies.",
            schema(
                {
                    "kind": {"type": "string", "enum": ["decision", "pending", "question", "fact"]},
                    "note": str,
                    "resolve": int,
                },
                [],
            ),
        )
        async def remember(args: dict[str, Any]) -> dict[str, Any]:
            ledger = self._ledger()
            notes = ledger.setdefault("notes", [])
            if args.get("resolve"):
                index = int(args["resolve"]) - 1
                if not 0 <= index < len(notes):
                    return text(f"there is no note {args['resolve']}", error=True)
                notes.pop(index)
            if str(args.get("note") or "").strip():
                # The model writes the note from what it has read, and the ledger goes to the platform.
                notes.append(
                    {
                        "kind": str(args.get("kind") or "fact"),
                        "note": redact_strings(str(args["note"]).strip()),
                    }
                )
                del notes[:-_LEDGER_NOTES]
            await self._keep_ledger(ledger)
            return text(self._ledger_note() or "no notes kept")

        @tool(
            "finish_build",
            "Say the build is finished. It checks what a finished environment must have (a "
            "contract, a world, the scenarios, every one proved against the world and its "
            "sub-goals) and lists what is still missing; only when nothing is does it hand the "
            "environment on to be validated against the running agent and sealed. `note` says "
            "anything the person should know. The build finishes with exactly the number of "
            "scenarios it was asked for.",
            schema({"note": str}, []),
        )
        @with_tool_timeout(
            "Finishing build",
            hint="Prove fewer scenarios with check_health, drop or fix the hanging one, or retry finish_build.",
        )
        async def finish_build(args: dict[str, Any]) -> dict[str, Any]:
            from .builder import suite_health
            from .scenario_tools import load_scenarios

            contract = load_contract(self.workspace)
            has_contract, has_world = self._what_exists()
            kept = load_scenarios(self.workspace) if has_world else []
            from .authoring_runtime_validation import supported_count

            # Fewer when the plan's cells hold fewer distinct cases than were asked for; yield.json says so.
            asked = supported_count(self.workspace, int(self.job.get("scenario_count") or 0))
            if not has_contract:
                missing = ["no contract is saved"]
            elif not has_world:
                missing = ["no world is saved"]
            elif not kept:
                missing = ["no scenarios are saved"]
            else:
                missing = await run_blocking_with_progress(
                    suite_health,
                    contract,
                    self.workspace,
                    kept,
                    prove_all=True,
                    sealed=False,
                    max_duration_seconds=suite_budget_seconds(len(kept)),
                    bridge=self._make_progress_bridge(event_type="finish_build_progress"),
                    keepalive_message="checking suite health",
                )
            if not missing and len(kept) < asked:
                missing = [
                    f"{len(kept)} of the {asked} scenarios the build asked for are saved; "
                    "write and prove the rest"
                ]
            if not missing and asked and len(kept) > asked:
                missing = [
                    f"{len(kept)} scenarios are saved but the build asked for {asked}; drop the "
                    "extra ones, keeping the spread, then finish"
                ]
            if not missing and self.reviewed is not None:
                try:
                    await run_blocking_with_progress(
                        self.reviewed.check_complete,
                        kept,
                        self.workspace,
                        max_duration_seconds=300.0,
                        bridge=self._make_progress_bridge(),
                        keepalive_message="checking reviewed sources",
                    )
                except ReleaseError as exc:
                    missing = [str(exc)]
            if missing:
                return text(await self._refuse_finish(missing), error=True)
            # Record the source model if it is still missing; runtime validation seals the v2 bundle.
            try:
                await run_blocking_with_progress(
                    self._after_saved,
                    max_duration_seconds=600.0,
                    bridge=self._make_progress_bridge(),
                    keepalive_message="sealing environment",
                    guard=self._step_guard("_after_saved_guard", "environment seal"),
                )
            except StepAbandonedError as exc:
                await self._fail_on_seal_timeout(exc, code="step_abandoned")
                return tool_error_result(str(exc))
            proofs = load_proofs(self.workspace)
            keys = [proof_key(one) for one in kept]
            counts = proof_counts(proofs, keys)
            (self.workspace / _BUILD_FINISHED).write_text(
                json.dumps(
                    {
                        "scenarios": len(kept),
                        "asked": asked,
                        # Packed with the workspace, so it is cleaned where it is written.
                        "note": redact_strings(str(args.get("note") or "")),
                        "proofs": counts,
                    }
                ),
                encoding="utf-8",
            )
            if self.reviewed is not None:
                return text(f"Finished: {len(kept)} grounded scenarios. They are ready to be sealed.")
            return text(
                f"Finished: {len(kept)} scenarios (the build asked for {asked}): "
                + _proof_summary(proofs, keys, counts)
                + " It is now being "
                "validated against the running agent and sealed; the environment opens when that "
                "is done, and this conversation carries on there."
            )

        @tool(
            "confirm_plan",
            "Ask the person once to approve every change you are about to make for their message: list each one as "
            "the `tool` and the exact `arguments` you will call it with. The person sees each call as written and "
            "answers Yes or No for the whole plan. On Yes, each listed call runs once without asking again during "
            "this message; a call with any other arguments, or one you did not list, is asked about on its own. "
            "Never ask in your own words whether to go ahead.",
            schema(
                {
                    "changes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"tool": {"type": "string"}, "arguments": {"type": "object"}},
                            "required": ["tool", "arguments"],
                        },
                    }
                },
                ["changes"],
            ),
        )
        async def confirm_plan(args: dict[str, Any]) -> dict[str, Any]:
            return await self._confirm_plan(args.get("changes") or [])

        @tool(
            "submit_synthesis_spec",
            "Validate a synthetic modality environment specification (SynthSpec) for "
            "ocr_document, speech_asr, multimodal_vqa, or procedural_sim, render up to 3 "
            "lightweight preview samples into synthesis-preview/, and write synthesis.json "
            "atomically. Rejects ElevenLabs TTS and invalid fields with clear error feedback. "
            "Use this instead of building a SQLite chat world for synthetic modalities.",
            schema(
                {
                    "modality": {
                        "type": "string",
                        "enum": [
                            "ocr_document",
                            "speech_asr",
                            "multimodal_vqa",
                            "procedural_sim",
                        ],
                    },
                    "domain": str,
                    "count": int,
                    "seed": int,
                    "splits": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 3,
                        "maxItems": 3,
                    },
                    "languages": {"type": "array", "items": {"type": "string"}},
                    "difficulty": {
                        "type": "string",
                        "enum": ["easy", "medium", "hard", "mixed"],
                    },
                    "perturb_profile": str,
                    "field_schema": {"type": "object"},
                    "tts_backend": {
                        "type": "string",
                        "enum": [
                            "auto",
                            "vertex",
                            "gemini",
                            "cartesia",
                        ],
                    },
                    "allow_training_with_cloud_tts": bool,
                    "extra": {"type": "object"},
                },
                ["modality", "domain"],
            ),
        )
        async def submit_synthesis_spec(args: dict[str, Any]) -> dict[str, Any]:
            return await asyncio.to_thread(handle_submit_synthesis_spec, args, self.workspace)

        tools = [
            find_scenarios,
            save_changes,
            read_runs,
            remember,
            confirm_plan,
            submit_synthesis_spec,
        ]
        if self.reviewed is None or not self._control_only():
            tools.insert(3, run_scenarios)
        if self._control_only():
            tools.append(finish_build)
        return tool_server(name="platform", version="0.1.0", tools=tools)

    async def _refuse_finish(self, missing: list[str]) -> str:
        """finish_build's refusal. The same refusal over an unchanged environment is counted, and at
        _FINISH_REFUSALS_BEFORE_STOP the build ends with what is missing as its blocker instead of being
        re-proved again: the refusal is never waived, only stopped from repeating."""
        listed = "\n- ".join(missing[:60])
        seen = (await asyncio.to_thread(self._environment_fingerprint), tuple(missing[:60]))
        self._finish_refusals = self._finish_refusals + 1 if seen == self._finish_refused else 1
        self._finish_refused = seen
        if self._finish_refusals < _FINISH_REFUSALS_BEFORE_STOP:
            return "Not finished:\n- " + listed
        try:
            stage = HarnessStage(str(getattr(self.conversation, "stage_name", "")))
        except ValueError:
            stage = HarnessStage.GENERATING_SCENARIOS
        message = (
            f"The build stopped: finish_build refused it {self._finish_refusals} times in a row for the same "
            "reasons with nothing changed in between. Still missing: " + "; ".join(missing[:5])
            + ("; and more" if len(missing) > 5 else "")
        )
        write_failure_file(
            HarnessFailure(
                domain=FailureDomain.ENVIRONMENT,
                stage=stage,
                code="build_finish_blocked",
                message=message[:2000],
            ),
            self.workspace,
        )
        print(f"build_finish_blocked refusals={self._finish_refusals} missing={missing[:60]!r}", file=sys.stderr, flush=True)
        return (
            "Not finished, and the build has now stopped: this is the same refusal as the last "
            f"{self._finish_refusals - 1} times, with nothing changed in between. Do not call finish_build again. "
            "Tell the person, in one short message, what is still missing:\n- " + listed
        )

    def _note_health(self, problems: str) -> None:
        self._last_health = problems

    def _ledger(self) -> dict[str, Any]:
        try:
            body = json.loads((self.workspace / _LEDGER).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = {}
        return body if isinstance(body, dict) else {}

    def _suite_here(self) -> list[Any] | None:
        """The suite this conversation holds: its session's list, else the scenarios on disk; None before there is a
        suite at all. Read from disk too, so every kind of conversation (the builder, the coordinator, a builder still
        opening) closes with the same line."""
        kept = getattr(getattr(self.conversation, "stage", None), "kept", None)
        if kept is not None:
            return kept
        if not (self.workspace / "scenarios").is_dir():
            return None
        from .scenario_tools import load_scenarios

        try:
            return load_scenarios(self.workspace)
        except Exception:  # noqa: BLE001 - a suite that cannot be read is not counted, never guessed
            return None

    def _review_line(self) -> str:
        """The texts a rule or tool change listed for review that still read as they did then: never left to the
        model's account of what it reviewed."""
        from .amend import cases_citing_rules_gone, review_still_open

        try:
            kept = self._suite_here() or []
            still = review_still_open(self.workspace, kept)
            contract = load_contract(self.workspace)
            gone = cases_citing_rules_gone(self.workspace, kept, contract) if contract else []
        except Exception:  # noqa: BLE001 - a review file that cannot be read never costs the reply
            return ""
        names = {one.scenario_key: one.name for one in kept}
        lines = []
        if still:
            lines.append(
                "Still to review against the rule that changed (neither edited nor kept since): "
                + "; ".join(f"{names.get(key, key)}: {', '.join(fields)}" for key, fields in list(still.items())[:20])
                + ("; and more" if len(still) > 20 else "")
                + "."
            )
        if gone:
            # A rule dropped while cases still cite it: each shows its source as not in this environment until fixed.
            lines.append(
                f"Still to review: {len(gone)} case(s) cite a rule the agent no longer has: "
                + ", ".join(names.get(key, key) for key in gone[:20])
                + ("; and more" if len(gone) > 20 else "")
                + ". Link the rule that replaced it (add_rule with replaces naming the old rule), or rewrite each case's "
                "rule source."
            )
        return "\n".join(lines)

    async def _overview(self) -> dict[str, Any]:
        """The platform's overview of the environment, or {} when it does not answer."""
        try:
            overview = await self.client.overview()
        except Exception:  # noqa: BLE001 - what is not read is said as unknown, never guessed
            return {}
        return overview if isinstance(overview, dict) else {}

    async def _tab_status_counts(self) -> dict[str, Any]:
        """The Scenarios tab's counts from the overview, or {} when it sends none."""
        counts = (await self._overview()).get("lifecycle_counts")
        return counts if isinstance(counts, dict) else {}

    async def _tab_status(self, names: list[str]) -> dict[str, Any]:
        """The Scenarios tab's own states: the overview's `lifecycle_counts` and the rows of `names` (the first page
        when none are named), each with its `lifecycle`. {} for whatever the platform does not answer."""
        counts = await self._tab_status_counts()
        found: dict[str, Any] = {"counts": counts} if counts else {}
        try:
            query: dict[str, Any] = {"page_size": 100, **({"names": names} if names else {})}
            answer = await self.client.scenarios(query)
            found["rows"] = list((answer or {}).get("rows") or []) if isinstance(answer, dict) else []
        except Exception:  # noqa: BLE001 - no rows is said as none, never guessed
            pass
        return found

    async def _removed_with_key(self, key: str) -> list[dict[str, Any]]:
        """The removed cases with this exact key, as find_scenarios(removed: true) reads them."""
        answer = await self.client.scenarios({"removed": True})
        rows = answer.get("removed") if isinstance(answer, dict) else None
        return [row for row in rows or [] if isinstance(row, dict) and row.get("scenario_key") == key]

    def _closing_status(self, overview: Mapping[str, Any] | None = None) -> str:
        """The code-written status line for the end of this reply, or "" before the environment has a suite. With the
        platform's `overview`, the counts and whether the page holds Unsaved changes are its own."""
        if getattr(self, "_land_on_turn_complete", False):
            # Variations written in this turn land privately with the platform at turn_completed,
            # never under the environment's Unsaved changes; omit the environment status line.
            return ""
        kept = self._suite_here()
        if kept is None:
            return ""
        overview = overview or {}
        counts = overview.get("lifecycle_counts") if isinstance(overview.get("lifecycle_counts"), Mapping) else None
        state = self._saved_state()
        drafts = overview.get("drafts")
        if state in ("published", "none") and isinstance(drafts, Mapping):
            state = "pending" if any(drafts.values()) else "clear"
        unapplied = int(self._published().get("unapplied") or 0) if state in ("published", "pending") else 0
        return _status_line(self.workspace, kept, state, unapplied, counts)

    def _turn_status_note(self) -> str:
        if getattr(self, "_land_on_turn_complete", False):
            return ""
        try:
            kept = self._suite_here()
            if not kept:
                return ""
            return _status_note(self.workspace, kept, self._saved_state())
        except Exception:  # noqa: BLE001 - the note is read from files; one that cannot be read never costs the turn
            return ""

    def _ledger_note(self) -> str:
        """The conversation's kept references, put at the head of every message so a summary
        of the history can never lose them."""
        ledger = self._ledger()
        touched = ledger.get("touched") or {}
        notes = ledger.get("notes") or []
        if not touched and not notes:
            return ""
        parts = [f"environment {self.client.capabilities.job_id}"]
        if touched:
            shown = sorted(touched.items(), key=lambda pair: int(pair[0]))[-40:]
            parts.append(
                "scenarios changed so far: "
                + ", ".join(f"#{number} {name} ({what})" for number, (name, what) in shown)
            )
        parts.extend(
            f"{index}. {one.get('kind')}: {one.get('note')}" for index, one in enumerate(notes, 1)
        )
        return "[Kept from earlier in this conversation: " + "; ".join(parts) + "]\n\n"

    async def _record_touched(self, result: dict[str, Any]) -> None:
        ledger = self._ledger()
        touched = ledger.setdefault("touched", {})
        for what in ("added", "removed", "changed"):
            for row in result.get(what) or []:
                if row.get("number") is not None:
                    touched[str(row["number"])] = [row.get("name"), what]
        await self._keep_ledger(ledger)

    async def _keep_ledger(self, ledger: dict[str, Any]) -> None:
        """Write the ledger locally and to the platform, so a fresh workspace still has it."""
        self._write_dotfile(_LEDGER, ledger)
        key = {**self._provider_sessions_key(), "project_key": "futureagi-ledger"}
        try:
            await self.client.append_session(
                key, [{"type": "ledger", "uuid": str(uuid.uuid4()), "ledger": ledger}]
            )
        except ConversationTransportError:
            pass

    def _environment_fingerprint(self) -> str:
        digest = hashlib.sha256()
        for part in _PUBLISHED_PARTS:
            root = self.workspace / part
            paths = sorted(root.rglob("*")) if root.is_dir() else [root]
            for path in paths:
                if path.is_file() and "__pycache__" not in path.parts:
                    digest.update(path.relative_to(self.workspace).as_posix().encode())
                    digest.update(path.read_bytes())
        return digest.hexdigest()

    def _published(self) -> dict[str, Any]:
        """The marker of what was last saved: its `fingerprint` and how many scenarios it left `unapplied`; {} when
        there is none or it cannot be read."""
        try:
            body = json.loads((self.workspace / _PUBLISHED).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    def _published_fingerprint(self) -> str:
        """The fingerprint last saved, or "" when that is not known: never taken to be what is here now."""
        return str(self._published().get("fingerprint") or "")

    def _mint_published(self) -> None:
        """At a fresh open from the environment (no turn of this conversation has run here yet), what the sandbox
        opened is what the environment holds. A working copy carried on from earlier turns with no marker stays
        unknown: it may hold changes that were never saved."""
        if not self._published_fingerprint() and not (self.workspace / _JOURNAL).is_file():
            self._write_dotfile(_PUBLISHED, {"fingerprint": self._environment_fingerprint()})

    def _saved_state(self) -> str:
        """`building`, `unknown`, `unsaved` (changed here, not under Unsaved changes), `published` (this chat's
        changes are under Unsaved changes) or `none` (nothing changed in this chat)."""
        if self._control_only():
            return "building"
        published = self._published()
        if not published.get("fingerprint"):
            return "unknown"
        if self._environment_fingerprint() != published["fingerprint"]:
            return "unsaved"
        # A marker written by a publish carries `unapplied`, an older one too; one minted at the start does not.
        return "published" if published.get("published") or "unapplied" in published else "none"

    def _write_dotfile(self, name: str, body: dict[str, Any]) -> None:
        path = self.workspace / name
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")
        temporary.replace(path)

    async def _save_changes(self, *, force: bool = False) -> dict[str, Any]:
        """Seal and publish the workspace now, and return what the platform says changed."""
        fingerprint = self._environment_fingerprint()
        if fingerprint == self._published_fingerprint() and not force:
            return {"applied": True, "unchanged": True, "message": "nothing changed here since the last save_changes"}
        failed: list[dict[str, str]] = []
        if self._composing():
            refused = await self._seal_composition()
            if refused is not None:
                return refused
        else:
            from .pre_run import refresh_stale

            # A scenario a run could not load is left out of the seal (it keeps its last sealed
            # version) and named to the platform, so one broken case never blocks the rest.
            try:
                # A pre-run session written from an actor record that has since changed is written again before sealing.
                await refresh_stale(self.workspace)
                try:
                    problems = await run_blocking_with_progress(
                        bundle_author_v2.scenario_seal_problems,
                        self.workspace,
                        max_duration_seconds=300.0,
                        bridge=self._make_progress_bridge(),
                        keepalive_message="checking scenarios",
                    )
                except Exception as exc:  # noqa: BLE001 - an unreadable tree is the reseal's to report
                    print(f"scenario seal problems not read: {type(exc).__name__}", file=sys.stderr, flush=True)
                    problems = {}
                if problems:
                    await run_blocking_with_progress(
                        bundle_author_v2.reseal_scenarios,
                        self.workspace,
                        skip=set(problems),
                        max_duration_seconds=600.0,
                        bridge=self._make_progress_bridge(),
                        keepalive_message="resealing scenarios",
                        guard=self._step_guard("_reseal_guard", "scenario reseal"),
                    )
                else:
                    await run_blocking_with_progress(
                        bundle_author_v2.reseal_scenarios,
                        self.workspace,
                        max_duration_seconds=600.0,
                        bridge=self._make_progress_bridge(),
                        keepalive_message="resealing scenarios",
                        guard=self._step_guard("_reseal_guard", "scenario reseal"),
                    )
            except StepAbandonedError as exc:
                await self._fail_on_seal_timeout(exc, code="step_abandoned")
                return {"applied": False, "code": "step_abandoned", "message": str(exc)}
            except Exception as exc:  # noqa: BLE001 - reported to the model, never swallowed
                traceback.print_exc()
                return {
                    "applied": False,
                    "code": "reseal_failed",
                    "message": f"the edited scenarios could not be sealed for runs: {exc}"[:600],
                }
            failed = [{"scenario_key": key, "reason": reason} for key, reason in sorted(problems.items())]
        result: dict[str, Any] = {}
        for _attempt in range(3):
            try:
                async with self._checkpoint_lock:
                    self._consolidate_ending_shards()
                    stored = await self.client.checkpoint(self.workspace)
                    digest = str(stored.get("digest") or "")
                    result = (
                        await self.client.publish(digest, failed_scenarios=failed)
                        if failed
                        else await self.client.publish(digest)
                    )
            except ConversationTransportError as exc:
                return {"applied": False, "code": "publish_unreachable", "message": str(exc)}
            if result.get("code") != "conversation_checkpoint_not_latest":
                break
        if result.get("code") == "conversation_checkpoint_stale":
            # The environment moved on underneath this copy; a fresh one comes after this turn.
            self._restart_after_turn = True
            result["message"] = (
                "The environment was changed outside this chat after this working copy was "
                "loaded, so these changes were not saved. The chat reloads the current "
                "environment after this reply; the change has to be made again on it."
            )
        if result.get("applied") and failed:
            result["failed"] = failed
        if result.get("applied"):
            if self._composing():
                from .composition_edit import accept_change

                await asyncio.to_thread(accept_change, self.composition)
            await self._record_touched(result)
            if result.get("revision"):
                self._write_dotfile(_AUTHORING_BASIS, {"authoring_revision": result["revision"]})
            # Saved, but a scenario left unapplied is not in the environment: the marker says how many.
            self._write_dotfile(
                _PUBLISHED,
                {"fingerprint": self._environment_fingerprint(), "unapplied": len(failed), "published": True},
            )
        return result

    async def _publish_if_changed(self) -> tuple[str, bool]:
        """A line for the reply when the turn left changes the model did not save itself,
        and whether they could not be sealed for runs."""
        if self._designing():
            # A design is checkpointed, never published: finish_design seals it.
            await self._checkpoint()
            return "", False
        if self._control_only():
            # While building, the build's own sealing publishes; there is nothing to save yet.
            return "", False
        if getattr(self, "_land_on_turn_complete", False):
            # The platform lands this turn's checkpoint at turn_completed; publishing here would
            # run a redundant reseal and collide with a 409 right before the final checkpoint.
            return "", False
        if self._environment_fingerprint() == self._published_fingerprint():
            return "", False
        result = await self._save_changes()
        if not result.get("applied"):
            if result.get("code") == "reseal_failed":
                # Not a fault of one case: the change stays in this chat's working copy as a draft.
                return (
                    "These changes stay in this chat's working copy and are NOT under Unsaved changes: "
                    f"{result.get('message') or 'they could not be sealed for runs'}."
                ), True
            return (
                "These changes are NOT under Unsaved changes: "
                f"{result.get('message') or result.get('code') or 'unknown reason'}."
            ), False

        def named(rows: list[dict[str, Any]]) -> str:
            return ", ".join(f"#{one.get('number')} {one.get('name')}" for one in rows)

        parts = [
            f"{label} {named(result.get(key) or [])}"
            for label, key in (("added", "added"), ("removed", "removed"), ("changed", "changed"))
            if result.get(key)
        ]
        failed = result.get("failed") or []
        except_line = (
            f" Except {len(failed)} scenarios that could not be applied: "
            + "; ".join(f"{one['scenario_key']}: {one['reason']}" for one in failed)
            + "."
            if failed
            else ""
        )
        return (
            "Put under Unsaved changes: "
            + ("; ".join(parts) or "no scenario changed")
            + f". With them the suite has {result.get('scenario_count')} scenarios."
            + except_line
            + " Validate, then Save to keep them as a new version."
        ), False

    async def _selection_note(self, payload: dict[str, Any]) -> str:
        ids = [str(one) for one in payload.get("scenario_ids") or [] if str(one)]
        if not ids or not isinstance(self.conversation, BuilderConversation):
            return ""
        try:
            found = await self.client.scenarios({"ids": ids, "page_size": 100})
        except ConversationTransportError:
            return f"[{len(ids)} scenarios are selected on the Scenarios tab; they could not be read]\n\n"
        rows = ", ".join(f"#{row.get('number')} {row.get('name')}" for row in found.get("rows") or [])
        more = len(ids) - len(found.get("rows") or [])
        return (
            f"[Selected on the Scenarios tab ({len(ids)}): {rows}"
            + (f", and {more} more" if more > 0 else "")
            + "]\n\n"
        )

    def _control_only(self) -> bool:
        capabilities = self.client.turn_context.get("capabilities") or {}
        return bool(capabilities.get("control_only"))

    def _typed_input_requests_enabled(self) -> bool:
        job = getattr(self, "job", None)
        metadata = job.get("metadata") if isinstance(job, dict) else None
        raw = metadata.get("input_requests") if isinstance(metadata, dict) else None
        return (
            isinstance(raw, dict)
            and type(raw.get("version")) is int
            and raw.get("version") == 1
        )

    def _build_is_over(self) -> bool:
        """A control-only build conversation has nothing left to build: it was refused, or its job ended."""
        if not self._control_only():
            return False
        # Not "completed": the post-build check is a platform command on a completed job.
        status = self.client.turn_context.get("status") or {}
        return status.get("state") in {"failed", "canceled"} or (self.workspace / FAILURE_FILE).is_file()

    def _side_chat(self) -> bool:
        capabilities = self.client.turn_context.get("capabilities") or {}
        return self._control_only() and capabilities.get("builder_session") is False

    def _coordinator(self) -> CoordinatorConversation:
        # Without the builder session, the build sandbox keeps the side chat it has on dev.
        identity = self.client.capabilities.identity
        spec = SessionSpec(
            system_prompt=(
                "You are the foreground harness coordinator. The authoring stages run as "
                "background workers in this same sandbox. Answer the user immediately from "
                "run status and observable progress; do not reconstruct or execute Understand, "
                "Build, Scenarios, or Run yourself. Use get_run_status for progress. Supported "
                "authoring changes can be queued through request_adjustment for the worker to "
                "apply at a safe boundary. AskUserQuestion is available only when the worker "
                "reports a genuine missing requirement; never invent a question."
                + _HOSTED_CHAT_CAPABILITIES
            ),
            servers={"platform-control": self._control_server()},
            builtins=("Read", "Glob", "Grep", ASK_TOOL),
            max_turns=12,
            ask=self._ask,
            conversation=ConversationSession(
                app_name=identity.app_name,
                user_id=identity.user_id,
                session_id=f"{identity.app_name}-{self.client.capabilities.conversation_id}-coordinator",
                transcript_store=self.transcript_store,
                event_store=self.event_store,
                resume_session_id=self._provider_sessions().get(
                    f"{self.backend_name}:reception"
                ),
                config_dir=str(self.workspace / ".claude-coordinator"),
                turn_context=dict(self.client.turn_context),
            ),
        )
        configured = apply_chat_policy(spec, stage="reception", policy=self.policy)
        return CoordinatorConversation(Stage(configured, name="coordinator"))

    def _control_server(self):
        @tool(
            "get_run_status",
            "Read the current authoring or simulation run status.",
            schema({}, []),
        )
        async def get_run_status(_args: dict[str, Any]) -> dict[str, Any]:
            status = await self.client.run_status()
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(status, sort_keys=True),
                    }
                ]
            }

        @tool(
            "request_adjustment",
            "Queue a supported authoring change to environment fixtures, scenarios, or the "
            "contract's interpretation of existing agent behavior. This does not change the "
            "target phone number, saved connection settings, target agent prompt, source code, "
            "or provider configuration. Refuse those requests directly without this tool. "
            "Answer questions directly. A pending response means queued, not applied.",
            schema({"instruction": str}, ["instruction"]),
        )
        async def request_adjustment(args: dict[str, Any]) -> dict[str, Any]:
            instruction = str(args.get("instruction") or "").strip()
            if not instruction:
                return {
                    "content": [{"type": "text", "text": "instruction is required"}],
                    "is_error": True,
                }
            result = await self.client.adjust(redact_strings(instruction))
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result, sort_keys=True),
                    }
                ]
            }

        return tool_server(
            name="platform-control",
            version="0.1.0",
            tools=[get_run_status, request_adjustment],
        )

    async def _pump_authoring_activity(self) -> None:
        """Forward the active harness's safe observable events through this same lease."""
        path = self.workspace / "harness-events.jsonl"
        try:
            offset = len(path.read_text(encoding="utf-8").splitlines())
        except OSError:
            offset = 0
        while not self.stopping.is_set():
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            while offset < len(lines):
                line = lines[offset]
                offset += 1
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    offset -= 1
                    break
                if not isinstance(event, dict):
                    continue
                payload = event.get("payload") or {}
                if not isinstance(payload, dict):
                    payload = {"value": payload}
                try:
                    await self.client.emit(
                        "authoring_activity",
                        stage=str(payload.get("stage") or "authoring"),
                        payload={
                            "event_type": event.get("type") or event.get("event_type"),
                            "event": payload,
                        },
                    )
                except ConversationLeaseEnded:
                    # Nothing more can be sent on this lease; the conversation loop ends on it too.
                    return
                except ConversationTransportError:
                    offset -= 1
                    break
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=0.5)
            except (TimeoutError, asyncio.TimeoutError):
                continue

    async def run(self) -> None:
        with source_isolation_scope():
            await self._run_loop()

    async def _run_loop(self) -> None:
        await self._restore_provider_sessions()
        if self._control_only():
            await self._restore_coordinator_state()
        activity_task = asyncio.create_task(self._pump_authoring_activity())
        poll_backoff = _CommandPollBackoff()
        try:
            await self._replay_pending_continuation()
            while not self.stopping.is_set():
                commands = await self.client.commands()
                pending = [
                    command
                    for command in commands
                    if int(command["sequence"]) > self.client.command_watermark
                ]
                if not pending:
                    if await self._carry_on():
                        poll_backoff.reset()
                        continue
                    try:
                        await asyncio.wait_for(
                            self.stopping.wait(), timeout=poll_backoff.next_delay()
                        )
                    except (TimeoutError, asyncio.TimeoutError):
                        continue
                    break
                poll_backoff.reset()
                await self._handle(pending[0])
        except ConversationLeaseEnded as ended:
            self._leave_build_with_lost_lease(ended)
            raise
        finally:
            self.stopping.set()
            activity_task.cancel()
            with suppress(asyncio.CancelledError):
                await activity_task
            await self.conversation.close()
            # Its databases live on the scratch cluster, so it closes first.
            if self._view_proof is not None:
                self._view_proof.close()
            self._design_cluster.close()

    def _write_build_failure(
        self,
        domain: FailureDomain,
        code: str,
        message: str,
        *,
        retryable: bool = False,
    ) -> HarnessStage:
        try:
            stage = HarnessStage(str(getattr(self.conversation, "stage_name", "")))
        except ValueError:
            stage = HarnessStage.GENERATING_ENVIRONMENT
        write_failure_file(
            HarnessFailure(
                domain=domain,
                stage=stage,
                code=code,
                message=message,
                retryable=retryable,
            ),
            self.workspace,
        )
        return stage

    def _leave_build_with_lost_lease(self, ended: ConversationLeaseEnded) -> None:
        """A build whose lease the platform says has expired can never report again: no one in the sandbox
        can renew it. Its failure is written where the waiting build reads it, so the build exits now
        (conversation_lease_lost) instead of waiting out its whole deadline. A bearer the platform calls
        invalid was replaced by a newer start, which owns the build, so this process only stops."""
        if (
            not self._control_only()
            or self._side_chat()
            or (self.workspace / _BUILD_FINISHED).is_file()
            or "expired" not in str(ended)
        ):
            return
        self._write_build_failure(
            FailureDomain.PLATFORM_SYNC,
            "conversation_lease_lost",
            "The build's conversation lease expired, so it could no longer report to the platform",
        )

    def _read_pending_continuation(self) -> str | None:
        workspace = getattr(self, "workspace", None)
        if workspace is None:
            return None
        path = workspace / _PENDING_CONTINUATION
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        message_id = data.get("message_id")
        return message_id if isinstance(message_id, str) and message_id else None

    def _clear_pending_continuation(self) -> bool:
        workspace = getattr(self, "workspace", None)
        if workspace is None:
            return False
        path = workspace / _PENDING_CONTINUATION
        if not path.is_file():
            return False
        path.unlink(missing_ok=True)
        return True

    async def _replay_pending_continuation(self) -> bool:
        """Replay a stored ending from an automatic continuation whose completion event was lost."""
        message_id = self._read_pending_continuation()
        if not message_id:
            return False
        journal = self._read_journal()
        state = str(journal.get(message_id) or "")
        ending = self._read_turn_endings().get(message_id)
        if state in {"completed", "ended"} or ending is not None:
            await self._handle(
                {
                    "sequence": self.client.command_watermark,
                    "message_id": message_id,
                    "kind": "continue",
                    "payload": {"content": ""},
                }
            )
            self._clear_pending_continuation()
            await self._checkpoint()
            return True
        if self._clear_pending_continuation() and getattr(
            self, "_pending_continuation_checkpointed", False
        ):
            await self._checkpoint()
        return False

    async def _run_continuation(self, said: str) -> None:
        message_id = str(uuid.uuid4())
        self._write_dotfile(_PENDING_CONTINUATION, {"message_id": message_id})
        await self._handle(
            {
                "sequence": self.client.command_watermark,
                "message_id": message_id,
                "kind": "continue",
                "payload": {"content": said},
            }
        )
        if self._clear_pending_continuation() and getattr(
            self, "_pending_continuation_checkpointed", False
        ):
            await self._checkpoint()

    async def _carry_on(self) -> bool:
        """While the environment is being built, keep the harness at it until it calls
        finish_build: when it has saved something that opens more tools, it is reopened with
        them and resumes; otherwise it is told the build is not finished. Waits on the person
        while a question is open, backs off on failed turns, and stops with a build failure
        if turns keep failing or three turns make no progress."""
        if await self._replay_pending_continuation():
            return True
        if self._build_is_over():
            return False
        if self._adapting():
            if self.workbench is not None and (
                self.workbench.done or getattr(self.workbench, "recovery", None) is not None
            ):
                return False
            # A resumed process has not opened a stage/workbench yet. Consult the
            # persisted result and blocker before purchasing an automatic turn.
            from .adaptation.hosted import ADAPTATION_DIRECTORY
            from .adaptation.workbench import RESULT, STATE

            output = self.workspace / ADAPTATION_DIRECTORY
            if (output / RESULT).is_file():
                return False
            try:
                state = json.loads((output / STATE).read_text(encoding="utf-8"))
            except FileNotFoundError:
                state = {}
            except (OSError, ValueError):
                return False  # Unreadable recovery state cannot authorize a paid retry.
            if not isinstance(state, dict) or state.get("recovery") is not None:
                return False
        if (
            not (self._control_only() or self._designing())
            or self._side_chat()
            or (self.workspace / _BUILD_FINISHED).is_file()
        ):
            return False
        if self._designing():
            return await self._carry_on_designing()
        if (self.workspace / _PENDING_QUESTION).is_file():
            return False
        if (
            self._failed_turns > len(_FAILED_TURN_BACKOFF_SECONDS)
            or self._partial_turns > _PARTIAL_TURN_LIMIT
        ):
            last_error = getattr(self, "_last_failure_error", "")
            detail = f" (last error: {last_error})" if last_error else ""
            message = f"Build turns kept failing{detail}, so the build could not go on"
            stage = self._write_build_failure(
                FailureDomain.INFRASTRUCTURE,
                "model_unavailable",
                message,
                retryable=True,
            )
            await self.client.emit(
                "assistant_message",
                message_id=str(uuid.uuid4()),
                stage=getattr(self.conversation, "stage_name", stage.value),
                payload={"text": message, "error": "model_unavailable"},
            )
            return False
        if time.monotonic() < self._retry_at:
            # Returning False lets run() keep polling every 0.5s so a user message is still answered immediately.
            return False
        exists = self._what_exists()
        progress = (
            (self.workbench.fingerprint() if self.workbench is not None else "")
            if self._adapting()
            else (exists, len(list((self.workspace / "scenarios").glob("*/scenario.json"))))
        )
        if progress != self._last_progress:
            self._last_progress, self._idle_turns = progress, 0
        elif self._idle_turns >= 3:
            message = "The build made no progress in three turns, so it stopped"
            stage = self._write_build_failure(
                FailureDomain.ARTIFACT,
                "build_stalled",
                message,
                retryable=False,
            )
            await self.client.emit(
                "assistant_message",
                message_id=str(uuid.uuid4()),
                stage=getattr(self.conversation, "stage_name", stage.value),
                payload={"text": message, "error": "build_stalled"},
            )
            return False
        if not (self._failed_turns or self._partial_turns):
            self._idle_turns += 1
        if self._adapting():
            missing = self.workbench.unfinished() if self.workbench is not None else []
            said = (
                "[The adaptation is not finished"
                + (":\n- " + "\n- ".join(missing) if missing else "")
                + "\nCarry on, and call finish_adaptation, or stop_adaptation with the reason.]"
            )
        else:
            if exists[0] and not exists[1] and self._environment_refused():
                # Written for the build, which stops on it; nothing more is built here.
                return False
            try:
                await run_blocking_with_progress(
                    self._after_saved,
                    max_duration_seconds=600.0,
                    bridge=self._make_progress_bridge(),
                    keepalive_message="sealing environment",
                    guard=self._step_guard("_after_saved_guard", "environment seal"),
                )
            except (TimeoutError, StepInFlightError, StepAbandonedError) as exc:
                code = "step_abandoned" if isinstance(exc, StepAbandonedError) else "environment_seal_timeout"
                await self._fail_on_seal_timeout(exc, code=code)
                return False
            except Exception as exc:  # noqa: BLE001 - after_contract failure must not crash the carry-on loop
                from .seed_contract import print_trace

                print(
                    f"source model not written after saved state; class: {type(exc).__name__}",
                    file=sys.stderr,
                    flush=True,
                )
                print_trace(exc)
            if self._opened_with is not None and exists != self._opened_with:
                await self.conversation.close()
                said = "[What you saved opened the next part of the build: your tools now cover it. Carry on.]"
            else:
                from .authoring_runtime_validation import supported_count

                asked = supported_count(self.workspace, int(self.job.get("scenario_count") or 0))
                said = (
                    f"[The build is not finished: the test environment for this agent, with {asked} "
                    "scenarios. Carry on, and call finish_build when it is.]"
                    if asked
                    else "[The build is not finished. Carry on, and call finish_build when it is.]"
                )
        await self._run_continuation(said)
        return True

    async def _fail_on_seal_timeout(
        self,
        exc: TimeoutError | StepInFlightError | StepAbandonedError,
        *,
        code: str = "environment_seal_timeout",
    ) -> None:
        """Record a clear failure file and chat message when a timed-out or abandoned step ends the build."""
        try:
            stage = HarnessStage(str(getattr(self.conversation, "stage_name", "")))
        except ValueError:
            stage = HarnessStage.GENERATING_ENVIRONMENT
        message = (
            str(exc)
            if isinstance(exc, StepAbandonedError)
            else f"Sealing the environment timed out ({exc}). Retry the build."
        )
        write_retryable_timeout_failure(
            self.workspace,
            code=code,
            message=message,
            stage=stage,
        )
        await self.client.emit(
            "assistant_message",
            message_id=str(uuid.uuid4()),
            stage=getattr(self.conversation, "stage_name", stage.value),
            payload={"text": message, "error": code},
        )

    async def _stop_design_failed(self, code: str, message: str) -> None:
        """Write the terminal failed result for a hosted design and notify chat so the
        control process exits cleanly instead of looping or timing out."""
        tools = getattr(self, "design_tools", None)
        if tools is not None:
            fail_fn = getattr(tools, "fail_design", None)
            if callable(fail_fn):
                fail_fn(code, message)
            else:
                tools.done = True
                self._write_design_failure_files(code, message)
        else:
            self._write_design_failure_files(code, message)
        client = getattr(self, "client", None)
        if client is not None and hasattr(client, "checkpoint"):
            with suppress(Exception):
                await self._checkpoint()
        if client is not None and hasattr(client, "emit"):
            with suppress(Exception):
                await client.emit(
                    "assistant_message",
                    message_id=str(uuid.uuid4()),
                    stage=getattr(getattr(self, "conversation", None), "stage_name", "builder"),
                    payload={"text": message, "error": code},
                )

    def _write_design_failure_files(self, code: str, message: str) -> None:
        from pydantic import ValidationError

        from .design.hosted import OUTPUT, design_job
        from .design.hosted import failed as write_design_failed

        try:
            attempt_id = design_job(self.job).attempt_id
        except (ValidationError, AttributeError, TypeError):
            attempt_id = None
        write_design_failed(
            self.workspace / OUTPUT,
            self.workspace,
            code,
            message,
            attempt_id=attempt_id,
        )

    async def _carry_on_designing(self) -> bool:
        """Keep a design at it until finish_design or stop_design: open it again when it saved
        what opens the scenario tools or changed the contract its writers read, and ask again a
        question it parked on, which a resumed design starts with."""
        from .design.session import unfinished
        from .design.workspace import load_design

        if (self.workspace / _PENDING_QUESTION).is_file():
            if self._asking:
                return False
            said = await self._resume_question()
            if not said:
                return False
        else:
            tools = self.design_tools
            if tools is None:
                # Not opened yet: the first message opens it.
                return False
            if tools.done:
                return False
            failed_turns = getattr(self, "_failed_turns", 0)
            partial_turns = getattr(self, "_partial_turns", 0)
            if (
                failed_turns > len(_FAILED_TURN_BACKOFF_SECONDS)
                or partial_turns > _PARTIAL_TURN_LIMIT
            ):
                last_error = getattr(self, "_last_failure_error", "")
                detail = f" (last error: {last_error})" if last_error else ""
                message = (
                    f"Design turns kept failing{detail}, so the design could not go on"
                )
                code = (
                    last_error
                    if last_error
                    in {"spend_limit_exceeded", "build_stalled", "build_turn_limit"}
                    else "model_unavailable"
                )
                await self._stop_design_failed(code, message)
                return False
            if time.monotonic() < getattr(self, "_retry_at", 0.0):
                return False
            stage = load_design(self.workspace).stage
            scenario_count = len(
                list((self.workspace / "scenarios").glob("*/scenario.json"))
            )
            requested_count = int(self.job.get("scenario_count") or 0)
            progress = (stage, scenario_count)
            changed = progress != self._last_progress or tools.reopen
            if changed:
                self._last_progress, self._idle_turns = progress, 0
            at_count = requested_count and scenario_count >= requested_count
            if stage == "suite" and ((at_count and changed) or self._idle_turns >= 3):
                result = await tools.finish_design({})
                if tools.done:
                    return True
                if self._idle_turns >= 3:
                    reason = (
                        str((result or {}).get("content", [{}])[0].get("text") or "").strip()
                        if isinstance(result, dict)
                        else ""
                    )
                    message = (
                        f"The design made no progress in three turns and could not seal: {reason}"
                        if reason
                        else "The design made no progress in three turns and could not seal."
                    )[:600]
                    await self._stop_design_failed("design_stalled", message)
                    return False
                # A customized template can already contain the requested count
                # while its new source cases still need to be written.
                said = result["content"][0]["text"]
            elif self._idle_turns >= 3:
                await self._stop_design_failed(
                    "design_stalled",
                    "The design made no progress in three turns, so it stopped.",
                )
                return False
            else:
                said = unfinished(stage)
            if not (failed_turns or partial_turns):
                self._idle_turns += 1
            if tools.reopen:
                await self.conversation.close()
                said += " You were reopened with the tools for the current stage. Carry on."
        await self._run_continuation(said)
        return True

    async def _resume_question(self) -> str:
        """The question a design parked on, asked again under a fresh message id; what to tell
        the session about the answer, or nothing when it parks again."""
        from .design.edits import DesignEditError
        from .design.tools import (
            PARKED,
            approved_with_changes,
            edits_not_applied,
            settle_proposal,
        )
        from .design.workspace import load_design

        pending = json.loads((self.workspace / _PENDING_QUESTION).read_text(encoding="utf-8"))
        answer = await self._ask(
            "resume",
            {
                "question": pending.get("question"),
                "options": pending.get("options") or [],
                **self._proposal_shown(),
            },
            None,
        )
        said = _answer_text(answer)
        if said == PARKED or (self.workspace / _PENDING_QUESTION).is_file():
            return ""
        edits = _sent_edits(answer)
        design = load_design(self.workspace)
        asked = design.pending_proposal
        try:
            approved = settle_proposal(self.workspace, said, edits)
        except DesignEditError as exc:
            return (
                f"[Resumed from the checkpoint. You had asked:\n{pending.get('question')}\n"
                + edits_not_applied(exc)
                + "]"
            )
        approved_line = "\nThe design is approved: build it." if approved else ""
        built = load_design(self.workspace).proposal
        if approved and asked and built and edits and edits.get("edits"):
            approved_line = "\n" + approved_with_changes(
                design.name, asked, built, edits
            )
        return (
            f"[Resumed from the checkpoint. You had asked:\n{pending.get('question')}\n"
            f"The person answered: {said}" + approved_line + "]"
        )

    def _after_saved(self) -> None:
        """Record the source model after a contract is saved, if it has not been written yet.
        Hosted builds seal their environment bundle during runtime validation (V2), never via
        the legacy v1 session export."""
        from .cli import after_contract
        from .job import HarnessJob

        has_contract, _has_world = self._what_exists()
        try:
            job = HarnessJob.model_validate(self.job)
        except Exception:  # noqa: BLE001 - only a generic-harness job needs it
            job = None
        if has_contract and not (self.workspace / "generic-harness" / "source-model.json").is_file():
            after_contract(self.workspace, self.source, job)

    def _environment_refused(self) -> bool:
        """Refuse a saved contract whose agent needs an environment the job doesn't give, before
        its world is built. True once refused: the failure is written for the build."""
        from .browser_environment import refuse_saved_contract

        # Only the metadata is read, never the whole job: a job this process can't validate must
        # not pass for one with nothing to check.
        metadata = self.job.get("metadata") if isinstance(self.job, dict) else None
        return refuse_saved_contract(self.workspace, metadata if isinstance(metadata, dict) else {}) is not None

    def _take_seed(self) -> None:
        """Use the reading the platform handed this build, at the first opening only, and leave
        what was decided for the platform."""
        from .seed_contract import SEED_RESULT, write_result

        with _SEED_LOCK:
            if self._seed_taken:
                # Decided at this process's first opening; a record that couldn't be written is
                # tried again, but nothing is decided twice.
                if self._seed_outcome is not None and not os.path.lexists(self.workspace / SEED_RESULT):
                    write_result(self.workspace, *self._seed_outcome)
                return
            self._seed_outcome = self._decide_seed()
            self._seed_taken = True
            if self._seed_outcome is not None:
                write_result(self.workspace, *self._seed_outcome)

    def _decide_seed(self) -> tuple[str, list[str]] | None:
        """What the first opening does with the seed, or None when there is nothing to say."""
        from .seed_contract import (
            SEED_ACCEPTED,
            SEED_INSTALLED,
            SEED_RESULT,
            holds_seed,
            print_trace,
            seed_beside,
        )

        seed = seed_beside(self.workspace)
        # The platform placed no seed: nothing to decide, and nothing to say.
        if not os.path.lexists(seed):
            return None
        # Decided by an earlier process that could say so: once the file exists, nothing installs.
        if os.path.lexists(self.workspace / SEED_RESULT):
            return None
        outcome: tuple[str, list[str]]
        contract = self.workspace / "contract.json"
        if contract.exists() and ((self.workspace / SEED_INSTALLED).is_file() or holds_seed(contract, seed)):
            # Installed by an earlier process that stopped before it could say so. The record
            # outlasts a contract edit; before it is written no stage has opened, so the bytes
            # are still the seed's, which no reading makes, as only the paid one is recorded.
            outcome = ("used", [])
        elif (
            contract.exists()
            or (self.workspace / FAILURE_FILE).exists()
            or self._what_exists()[1]
            or self._build_is_over()
        ):
            # Not a fresh seeded build: the build command refused, the workspace was restored,
            # or a reading of the builder's own has saved.
            return None
        else:
            # The controller and conversation start independently. A missing mark can mean
            # validation has not run yet; it must not consume this build's approved design.
            self._wait_for_seed_acceptance()
            outcome = self._use_seed(seed)
        try:
            # Consumed whatever the outcome, so nothing but this opening ever acts on it.
            (self.workspace / SEED_ACCEPTED).unlink(missing_ok=True)
        except OSError as exc:
            print_trace(exc)
        return outcome

    def _wait_for_seed_acceptance(self) -> None:
        from .seed_contract import SEED_ACCEPTED, write_result

        deadline = time.monotonic() + _SEED_ACCEPTANCE_TIMEOUT_SECONDS
        waiting = False
        while True:
            # A refusal/cancellation wins even if a controller left its acceptance mark.
            if (self.workspace / FAILURE_FILE).exists() or self._build_is_over():
                raise RuntimeError("The build stopped before the approved design could be used.")
            if (self.workspace / SEED_ACCEPTED).is_file():
                return
            if not waiting:
                print("seed contract: waiting for controller acceptance", file=sys.stderr, flush=True)
                waiting = True
            if time.monotonic() >= deadline:
                message = "The build controller did not accept the approved design in time. Retry the build."
                write_result(self.workspace, "acceptance_timeout")
                write_failure_file(
                    HarnessFailure(
                        domain=FailureDomain.PLATFORM_SYNC,
                        stage=HarnessStage.UNDERSTANDING_AGENT,
                        code="seed_acceptance_timeout",
                        message=message,
                        retryable=True,
                    ),
                    self.workspace,
                )
                raise RuntimeError(message)
            time.sleep(_SEED_ACCEPTANCE_POLL_SECONDS)

    def _use_seed(self, seed: Path) -> tuple[str, list[str]]:
        from pydantic import ValidationError

        from .job import HarnessJob
        from .seed_contract import print_trace, use_seed

        try:
            job = HarnessJob.model_validate(self.job)
        except ValidationError:
            # Only the class: its text repeats values from the job.
            print("seed contract: error; class: ValidationError", file=sys.stderr, flush=True)
            return "error", []
        except Exception as exc:  # noqa: BLE001 - a job the builder can't read reads the agent itself
            print(f"seed contract: error; class: {type(exc).__name__}", file=sys.stderr, flush=True)
            print_trace(exc)
            return "error", []
        try:
            profile = _load_provider_import_profile(
                job, None, self.source.parent / _PROVIDER_PROFILE
            )
        except (RuntimeError, OSError, ValueError) as exc:
            print(
                f"seed contract: profile unavailable; class: {type(exc).__name__}",
                file=sys.stderr,
                flush=True,
            )
            print_trace(exc)
            profile = None
        return use_seed(seed, job, self.source, self.workspace, profile)

    async def _handle(self, command: dict[str, Any]) -> None:
        if str(command["kind"]) != "nudge":
            await self._handle_command(command)
            return
        # A rebuild turn ends this sandbox: the platform starts chat again once it lands.
        await self.conversation.close()
        self._nudge = dict(command.get("payload") or {})
        try:
            await self._handle_command(command)
        finally:
            self.stopping.set()

    def _turn_usage(self) -> dict[str, Any]:
        from . import spend
        from .nudge import usage_delta

        current = usage_delta(self._turn_spent, spend.snapshot())
        return {"usage": _merge_usage(self._turn_prior_usage, current)}

    def _read_turn_spend(self) -> dict[str, dict[str, Any]]:
        path = self.workspace / _TURN_SPEND
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        valid: dict[str, dict[str, Any]] = {}
        for k, v in data.items():
            if not isinstance(k, str) or not _is_valid_turn_spend_entry(v):
                logger.warning("ignoring malformed turn spend entry for %r", k)
                continue
            valid[k] = v
        return valid

    def _record_turn_spend(self) -> None:
        msg_id = getattr(self, "_turn_message_id", None)
        if not msg_id:
            return
        if self._read_journal().get(msg_id) not in {"started", "retried"}:
            return
        usage = self._turn_usage().get("usage")
        if not isinstance(usage, dict):
            return
        spend_map = self._read_turn_spend()
        spend_map[msg_id] = usage
        self._write_dotfile(_TURN_SPEND, spend_map)

    def _clear_turn_spend(self, message_id: str) -> bool:
        spend_map = self._read_turn_spend()
        if message_id not in spend_map:
            return False
        del spend_map[message_id]
        if spend_map:
            self._write_dotfile(_TURN_SPEND, spend_map)
        else:
            (self.workspace / _TURN_SPEND).unlink(missing_ok=True)
        return True

    def _end_turn(self, message_id: str, outcome: str, **detail: Any) -> dict[str, Any]:
        """The turn's ending, usage included, kept before its final checkpoint: if its
        delivery fails, the restart replays this same ending."""
        ending = {"command_message_id": message_id, "outcome": outcome, **self._turn_usage(), **detail}
        self._clear_turn_spend(message_id)
        endings = self._read_turn_endings()
        if self._control_only():
            # A command id is an opaque wire value, not a workspace path.
            digest = hashlib.sha256(message_id.encode()).hexdigest()
            name = f"{_ENDING_PREFIX}{digest}.json"
            predecessors = []
            previous = endings.get(message_id)
            if previous is not None:
                path = self.workspace / name
                if path in self._loose_ending_paths:
                    loose, lineage = self._read_ending_shard(path)
                    if loose.get(message_id) == previous and lineage:
                        predecessors.extend(lineage)
                version = self._ending_version(previous)
                if version not in predecessors:
                    predecessors.append(version)
            self._write_dotfile(
                name,
                {
                    "version": 1,
                    "predecessors": predecessors,
                    "endings": {message_id: ending},
                },
            )
            self._loose_ending_paths.add(self.workspace / name)
            self._pending_endings[message_id] = ending
        else:
            # A stale shard must not shadow this update on the next restart.
            self._consolidate_ending_shards()
            self._write_dotfile(_TURN_ENDINGS, {**endings, message_id: ending})
        endings[message_id] = ending
        return ending

    def _turn_ending(self, message_id: str, **bare: Any) -> dict[str, Any]:
        """The ending a turn kept, or a bare one for a turn that ended before endings were
        kept."""
        return self._read_turn_endings().get(message_id) or {
            "command_message_id": message_id,
            **bare,
        }

    def _read_turn_endings(self) -> dict[str, dict[str, Any]]:
        if self._endings is None:
            endings, _ = self._load_turn_endings({})
            if self._control_only():
                self._pending_endings.update(endings)
            self._endings = endings
        return self._endings

    @staticmethod
    def _ending_version(ending: dict[str, Any]) -> str:
        encoded = json.dumps(ending, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    def _read_ending_shard(
        self, path: Path
    ) -> tuple[dict[str, dict[str, Any]], list[str] | None]:
        body = self._read_ending_file(path)
        if isinstance(body, dict) and body.get("version") == 1:
            lineage = body.get("predecessors")
            return self._valid_endings(body.get("endings")), lineage if isinstance(
                lineage, list
            ) else []
        return self._valid_endings(body), None

    def _load_turn_endings(
        self,
        remote: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], list[Path]]:
        endings = self._valid_endings(
            self._read_ending_file(self.workspace / _TURN_ENDINGS)
        )
        endings.update(remote)
        superseded = []
        for path in self.workspace.glob(f"{_ENDING_PREFIX}*.json"):
            loose, lineage = self._read_ending_shard(path)
            if loose:
                self._loose_ending_paths.add(path)
            legacy_conflict = False
            for key, value in loose.items():
                previous = endings.get(key)
                if previous is None or value == previous:
                    endings[key] = value
                elif lineage is None:
                    if key in remote:
                        legacy_conflict = True
                    else:
                        endings[key] = value  # legacy workspace: aggregate, then shards
                elif self._ending_version(previous) in lineage:
                    endings[key] = value
            if legacy_conflict:
                # Old shards have no compare condition. Resolve the conflict on disk
                # before installing the aggregate: cleanup can be interrupted.
                self._write_dotfile(path.name, {key: endings[key] for key in loose})
            if all(key in remote and endings[key] == remote[key] for key in loose):
                superseded.append(path)
        return endings, superseded

    def _consolidate_ending_shards(self) -> None:
        shards = list(self.workspace.glob(f"{_ENDING_PREFIX}*.json"))
        if shards:
            # Install the complete history atomically before removing any shard.
            self._write_dotfile(_TURN_ENDINGS, self._read_turn_endings())
            for path in shards:
                path.unlink(missing_ok=True)
            self._loose_ending_paths.clear()

    def _read_ending_file(self, path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    def _valid_endings(self, body: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(body, dict):
            return {}
        endings: dict[str, dict[str, Any]] = {}
        for key, value in body.items():
            key = str(key)
            if (
                isinstance(value, dict)
                and value.get("command_message_id") == key
                and value.get("outcome") in _ENDING_OUTCOMES
                and isinstance(value.get("usage", {}), dict)
            ):
                endings[key] = value
            elif key not in self._skipped_endings:
                self._skipped_endings.add(key)
                print(f"hosted conversation skipped a malformed turn ending: {key}", flush=True)
        return endings

    def _nudge_note(self) -> str:
        if self._nudge is None:
            return ""
        from .nudge import SUITE

        keys = [str(one) for one in self._nudge.get("user_draft_keys") or []]
        if self._nudge.get("stage") != SUITE:
            return _NUDGE_NOTE + _ENVIRONMENT_NUDGE_NOTE
        restored = self._restore_note()
        if not keys:
            return (
                _NUDGE_NOTE
                + "\n\nNo scenario is being edited by the person now: no list of edits in "
                "an earlier message applies any more, so repair every scenario this update "
                "breaks."
                + restored
            )
        return (
            _NUDGE_NOTE
            + "\n\nScenarios the person is still editing (keep what they wrote; only carry "
            "over a renamed tool or argument): " + ", ".join(keys)
            + restored
        )

    def _restore_note(self) -> str:
        """The line on dropped scenarios this suite rebuild restores, or ""."""
        try:
            return restore_note(
                self.workspace,
                load_contract(self.workspace),
                load_catalogue(self.workspace).names(),
            )
        except (OSError, ValueError):
            return ""

    async def _report_again_if_written(self) -> None:
        """A write after the last report_update runs the gate again over what lands."""
        if self._nudge is None or not self._nudge_dirty or not self._nudge_reported:
            return
        from .nudge import NUDGE_RESULT, report_update

        notes = self._nudge_reported["notes"] + (
            " (changed after this report; checks re-run at the end of the turn)"
        )
        suite_count = len(list((self.workspace / "scenarios").glob("*/scenario.json")))
        try:
            await run_blocking_with_progress(
                report_update,
                self.workspace,
                nudge=self._nudge,
                max_duration_seconds=suite_budget_seconds(suite_count),
                bridge=self._make_progress_bridge(),
                keepalive_message="checking updated suite",
                guard=self._step_guard("_nudge_guard", "suite update check"),
                **{**self._nudge_reported, "changed": True, "notes": notes},
            )
        except StepAbandonedError as exc:
            (self.workspace / NUDGE_RESULT).unlink(missing_ok=True)
            await self._fail_on_seal_timeout(exc, code="step_abandoned")
        except Exception:  # noqa: BLE001 - no result fails the rebuild as unreported
            traceback.print_exc()
            (self.workspace / NUDGE_RESULT).unlink(missing_ok=True)

    def _journal_unsuccessful(self, journal: dict[str, str], message_id: str) -> None:
        """A failed or cut-off rebuild turn keeps no result; its replay lands none."""
        if self._nudge is not None:
            from .nudge import NUDGE_RESULT

            (self.workspace / NUDGE_RESULT).unlink(missing_ok=True)
        journal[message_id] = "completed" if self._nudge is None else "ended"
        self._write_journal(journal)

    async def _handle_command(self, command: dict[str, Any]) -> None:
        sequence = int(command["sequence"])
        message_id = str(command["message_id"])
        kind = str(command["kind"])
        payload = command.get("payload") or {}
        if kind in {"user_response", "approval"}:
            await self.client.emit(
                "turn_completed",
                stage=self.conversation.stage_name,
                payload={
                    "command_message_id": message_id,
                    "ignored": "no matching suspended question",
                },
                acknowledge_through=sequence,
            )
            return
        if kind in {"interrupt", "cancel_operation"}:
            await self.client.emit(
                "turn_interrupted",
                stage=self.conversation.stage_name,
                payload={"command_message_id": message_id, "kind": kind},
                acknowledge_through=sequence,
            )
            return
        # The build and its check are sent by the platform; nobody is there to answer during them.
        self._from_platform = bool(payload.get("from_platform"))
        self._land_on_turn_complete = bool(payload.get("land_on_turn_complete"))
        if self._land_on_turn_complete:
            # Variations live only in this turn's checkpoint until the platform lands them; exit
            # once the turn ends so a follow-up turn starts from a fresh workspace instead of
            # seeing unpublished files on disk.
            self._restart_after_turn = True
            # If a warm sandbox already holds an interactive builder stage, close it so this
            # deferred-landing turn opens cleanly with sealed=False and check_opening_health=False.
            if (
                isinstance(self.conversation, BuilderConversation)
                and self.conversation.stage is not None
            ):
                await self.conversation.close()
        try:
            await self._run_command(
                sequence=sequence, message_id=message_id, payload=payload
            )
        finally:
            self._land_on_turn_complete = False
            if getattr(self, "_restart_after_turn", False):
                self.stopping.set()

    async def _run_command(
        self, *, sequence: int, message_id: str, payload: dict[str, Any]
    ) -> None:
        journal = self._read_journal()
        state = str(journal.get(message_id) or "")
        repair_marker = False
        if state not in {"completed", "ended"}:
            # Older writers could stop after persisting the ending but before its
            # journal write. Redelivery tells us whether a failed turn was a rebuild.
            ending = self._read_turn_endings().get(message_id)
            if ending is not None:
                if ending["outcome"] == "success":
                    journal[message_id] = "completed"
                    self._write_journal(journal)
                else:
                    self._journal_unsuccessful(journal, message_id)
                state = journal[message_id]
                repair_marker = True
        if state in {"completed", "ended"}:
            if state == "completed":
                stored_ending = self._turn_ending(message_id)
                replay_text = stored_ending.get("final_text")
                replay_msg_id = stored_ending.get("assistant_message_id")
                if isinstance(replay_text, str) and replay_text:
                    await self.client.emit(
                        "assistant_message",
                        message_id=str(replay_msg_id) if replay_msg_id else None,
                        stage=self.conversation.stage_name,
                        payload={"text": replay_text},
                    )
                    cleaned_ending = {
                        k: v
                        for k, v in stored_ending.items()
                        if k not in {"final_text", "assistant_message_id"}
                    }
                    endings = self._read_turn_endings()
                    endings[message_id] = cleaned_ending
                    self._write_dotfile(_TURN_ENDINGS, endings)
                    stored_ending = cleaned_ending
                replay = {
                    **{
                        k: v
                        for k, v in stored_ending.items()
                        if k not in {"final_text", "assistant_message_id"}
                    },
                    "replayed": True,
                }
            else:
                replay = {
                    k: v
                    for k, v in self._turn_ending(message_id, outcome="failed").items()
                    if k not in {"final_text", "assistant_message_id"}
                }
            if state == "completed" and (
                self._nudge is not None
                or getattr(self, "_land_on_turn_complete", False)
            ):
                # The turn's final workspace, holding its result, is what lands.
                await self.client.emit(
                    "checkpoint_committed",
                    stage=self.conversation.stage_name,
                    payload=await self._checkpoint(),
                )
            elif repair_marker or message_id in self._pending_endings:
                # Store the recovered pair before acknowledging, without promoting a rebuild.
                await self._checkpoint()
            await self.client.emit(
                "turn_completed",
                stage=self.conversation.stage_name,
                payload=replay,
                acknowledge_through=sequence,
            )
            return
        # A restart can redeliver the build command to a fresh sandbox after its job has ended.
        if self._from_platform and self._build_is_over():
            cleared_spend = self._clear_turn_spend(message_id)
            await self.client.emit(
                "turn_completed",
                stage=self.conversation.stage_name,
                payload={
                    "command_message_id": message_id,
                    "ignored": "the build is over",
                },
                acknowledge_through=sequence,
            )
            self._journal_unsuccessful(journal, message_id)
            if cleared_spend:
                await self._checkpoint()
            return
        if state == "started":
            # The turn is never resumed: the session database a new sandbox holds is the cleaned
            # copy, and a resumed call would run with its masked arguments. Answer once more; the
            # cut-off attempt may already have changed things.
            journal[message_id] = "retried"
            self._write_journal(journal)
            await self._checkpoint()
        if state == "retried":
            from . import spend

            self._turn_message_id = message_id
            self._turn_prior_usage = self._read_turn_spend().get(message_id)
            self._turn_spent = spend.snapshot()
            ending = self._end_turn(message_id, "interrupted", interrupted=True)
            await self.client.emit(
                "turn_interrupted",
                stage=self.conversation.stage_name,
                payload={
                    "command_message_id": message_id,
                    "reason": "previous sandbox stopped before the turn committed",
                },
            )
            self._journal_unsuccessful(journal, message_id)
            await self._checkpoint()
            await self.client.emit(
                "turn_completed",
                stage=self.conversation.stage_name,
                payload=ending,
                acknowledge_through=sequence,
            )
            return
        elif state != "started":
            journal[message_id] = "started"
            self._write_journal(journal)
            await self._checkpoint()
        if self._nudge is not None:
            from .nudge import NUDGE_RESULT

            # A resumed turn lost its last report too, so it must report again.
            (self.workspace / NUDGE_RESULT).unlink(missing_ok=True)
        retry_note = (
            "[Your earlier attempt at this message was cut off when the sandbox restarted. "
            "Tools it called may already have taken effect: check before repeating a change.]\n\n"
            if state == "started"
            else ""
        )
        invocation_id = f"turn-{uuid.uuid4().hex}"
        assistant_message_id = str(uuid.uuid4())
        self._turn_acknowledged_through = sequence
        self._tool_names.clear()
        self._turn_message_id = message_id
        from . import spend

        self._turn_prior_usage = (
            self._read_turn_spend().get(message_id) if state == "started" else None
        )
        self._turn_spent = spend.snapshot()
        await self.client.emit(
            "turn_started",
            stage=self.conversation.stage_name,
            invocation_id=None,
            payload={"command_message_id": message_id, "resumed": False},
        )
        emitted_text: list[str] = []
        turn_failures: list[str] = []
        self._terminal_turn_failure = ""
        finished_before = self._build_finished_stamp()
        progress_before = await asyncio.to_thread(self._progress_mark)
        queue: asyncio.Queue[Event | None] = asyncio.Queue()

        def receive(event: Event) -> None:
            queue.put_nowait(event)

        pump = asyncio.create_task(
            self._pump_events(
                queue,
                assistant_message_id=assistant_message_id,
                fallback_invocation_id=invocation_id,
                emitted_text=emitted_text,
                turn_failures=turn_failures,
            )
        )
        try:
            if self.conversation.stage is not None:
                context = self.conversation.stage.spec.conversation
                if context is not None:
                    context.turn_context = {
                        **self.client.turn_context,
                        "stage": self.conversation.stage_name,
                        "command_message_id": message_id,
                    }
            from .amend import begin_turn

            begin_turn(self.workspace)
            turn = self.conversation.say(
                str(payload.get("content") or "")
                if str(payload.get("content") or "").lstrip().startswith("/")
                else retry_note
                + self._ledger_note()
                + self._turn_status_note()
                + await self._selection_note(payload)
                + str(payload.get("content") or "")
                + self._nudge_note(),
                receive,
            )
            with progress_bridge_factory_scope(self._make_progress_bridge):
                interrupted_by = await self._turn_until_interrupted(
                    turn,
                    command_sequence=sequence,
                )
        except StepAbandonedError:
            await queue.put(None)
            await pump
            ending = self._end_turn(message_id, "failed")
            self._journal_unsuccessful(journal, message_id)
            await self._checkpoint()
            await self.client.emit(
                "turn_completed",
                stage=self.conversation.stage_name,
                invocation_id=invocation_id,
                payload=ending,
                acknowledge_through=sequence,
            )
            return
        except Exception as exc:  # noqa: BLE001 - turn boundary reports provider/tool failures.
            from .session import StageStalled

            traceback.print_exc()
            await queue.put(None)
            await pump
            progress_after = await asyncio.to_thread(self._progress_mark)
            await self._fail_turn(
                journal,
                message_id,
                assistant_message_id,
                invocation_id,
                (
                    _redact(str(exc))
                    if isinstance(exc, StageStalled)
                    else f"I couldn't complete that turn: {_turn_exception_reason(exc)}"
                ),
                (
                    "spend_limit_exceeded"
                    if _is_spend_limit_error(
                        getattr(exc, "status_code", None),
                        str(exc),
                        from_model_call=False,
                    )
                    else "build_stalled"
                    if isinstance(exc, StageStalled)
                    else type(exc).__name__
                ),
                progressed=(
                    progress_before is not None
                    and progress_after is not None
                    and progress_after != progress_before
                ),
            )
            return

        await queue.put(None)
        await pump
        if interrupted_by is not None:
            ending = self._end_turn(message_id, "interrupted")
            self._journal_unsuccessful(journal, message_id)
            if emitted_text:
                await self.client.emit(
                    "assistant_message",
                    message_id=assistant_message_id,
                    stage=self.conversation.stage_name,
                    invocation_id=invocation_id,
                    payload={
                        "text": _redact("".join(emitted_text).strip()),
                        "interrupted": True,
                    },
                )
            await self.client.emit(
                "turn_interrupted",
                stage=self.conversation.stage_name,
                invocation_id=invocation_id,
                payload={
                    "command_message_id": message_id,
                    **(
                        {"interrupt_message_id": str(interrupted_by["message_id"])}
                        if str(interrupted_by["kind"]) == "interrupt"
                        else {}
                    ),
                },
            )
            checkpoint = await self._checkpoint()
            await self.client.emit(
                "checkpoint_committed",
                stage=self.conversation.stage_name,
                invocation_id=invocation_id,
                payload=checkpoint,
            )
            await self.client.emit(
                "turn_completed",
                stage=self.conversation.stage_name,
                invocation_id=invocation_id,
                payload=ending,
                acknowledge_through=self._turn_acknowledged_through,
            )
            return
        if turn_failures:
            detail = turn_failures[-1] or "the model turn failed"
            # Cleaned whole, stripped as the reply is, before the cut: a cut first could end a URL right
            # after a password, and leading whitespace would stop a lone URL being read as one.
            progress_after = await asyncio.to_thread(self._progress_mark)
            await self._fail_turn(
                journal,
                message_id,
                assistant_message_id,
                invocation_id,
                f"I couldn't complete that turn: {_redact(detail.strip())[:400]}",
                self._terminal_turn_failure or "stage_failed",
                progressed=(
                    progress_before is not None
                    and progress_after is not None
                    and progress_after != progress_before
                ),
            )
            return
        # The model's text is cleaned alone, as the stream cleaned it, and only then are the notes
        # added: added first, they would change how it is read (a reply that is one URL broken by
        # a line break is cleaned whole).
        final_text = _redact("".join(emitted_text).strip())
        # Changes no run could replay (a contract or seed fault, not one case) are kept: the turn
        # completes and its checkpoint is promoted as the chat's draft, unsaved to the environment.
        saved, _unsealed = await self._publish_if_changed()
        if saved:
            final_text = f"{final_text}\n\n{_redact(saved)}".strip()
        if (
            self._last_health
            and not self._last_health.startswith("Healthy")
            and not self._control_only()
            and not getattr(self, "_land_on_turn_complete", False)
        ):
            problems = [line for line in self._last_health.splitlines() if line.strip()]
            final_text = (
                f"{final_text}\n\nStill open from the last health check ({len(problems)}): "
                + _redact("; ".join(problems[:3]))
                + ("; and more" if len(problems) > 3 else "")
            ).strip()
        self._last_health = ""
        if (
            not getattr(self, "_land_on_turn_complete", False)
            and (open_review := self._review_line())
        ):
            final_text = f"{final_text}\n\n{open_review}".strip()
        await self._report_again_if_written()
        overview = await self._overview()
        if not isinstance(overview.get("lifecycle_counts"), dict):
            # One source of counts: the tab's when the platform sends them, else the finished build's.
            final_text = self._close_with_proof_counts(final_text, finished_before)
        # Every reply ends with it, one that was only tool calls included: the person always sees the real state.
        try:
            truth = self._closing_status(overview)
        except Exception:  # noqa: BLE001 - the line is read from files; one that cannot be read never costs the reply
            truth = ""
        if truth:
            final_text = f"{final_text}\n\n{truth}".strip()
        ending_detail: dict[str, Any] = {}
        if final_text:
            ending_detail["assistant_message_id"] = assistant_message_id
            ending_detail["final_text"] = final_text
        ending = self._end_turn(message_id, "success", **ending_detail)
        self._failed_turns = self._partial_turns = 0
        self._last_failure_error = ""
        journal[message_id] = "completed"
        self._write_journal(journal)
        if final_text:
            await self.client.emit(
                "assistant_message",
                message_id=assistant_message_id,
                stage=self.conversation.stage_name,
                invocation_id=invocation_id,
                payload={"text": final_text},
            )
            ending = self._end_turn(message_id, "success")
        checkpoint = await self._checkpoint()
        await self.client.emit(
            "checkpoint_committed",
            stage=self.conversation.stage_name,
            invocation_id=invocation_id,
            payload=checkpoint,
        )
        turn_payload = {
            k: v
            for k, v in ending.items()
            if k not in {"final_text", "assistant_message_id"}
        }
        await self.client.emit(
            "turn_completed",
            stage=self.conversation.stage_name,
            invocation_id=invocation_id,
            payload=turn_payload,
            acknowledge_through=self._turn_acknowledged_through,
        )

    def _progress_mark(self) -> tuple[str, str | None] | None:
        """Build artifacts and workbench state, or None if a file moved mid-read."""
        try:
            digest = hashlib.sha256(self._environment_fingerprint().encode())
            # In-progress checks and bindings are work even before save_world succeeds.
            for name in ("build-draft.json", "manifest.json", "world.py"):
                path = self.workspace / name
                if path.is_file():
                    digest.update(name.encode())
                    digest.update(path.read_bytes())
            env_fp = digest.hexdigest()
            workbench = getattr(self, "workbench", None)
            wb_fp = workbench.fingerprint() if self._adapting() and workbench is not None else None
            return (env_fp, wb_fp)
        except OSError:
            return None

    def _build_finished_stamp(self) -> int | None:
        """When the build-finished file was last written, or None when there is none."""
        try:
            return (self.workspace / _BUILD_FINISHED).stat().st_mtime_ns
        except OSError:
            return None

    def _close_with_proof_counts(self, text: str, finished_before: int | None) -> str:
        """Append code-written proof counts when this turn finished the build, so the reply cannot overclaim."""
        stamp = self._build_finished_stamp()
        if stamp is None or stamp == finished_before:
            return text
        try:
            counts = json.loads(
                (self.workspace / _BUILD_FINISHED).read_text(encoding="utf-8")
            ).get("proofs")
        except (OSError, ValueError, AttributeError):
            return text
        return _with_proof_counts(text, counts) if isinstance(counts, dict) else text

    async def _fail_turn(
        self,
        journal: dict[str, str],
        message_id: str,
        assistant_message_id: str,
        invocation_id: str,
        text: str,
        error: str,
        *,
        progressed: bool = False,
    ) -> None:
        """Say why and end the turn failed: its checkpoint is not promoted.

        ``text`` is sent as given, so each caller cleans the model's or the provider's part of it
        before composing it."""
        waits = _FAILED_TURN_BACKOFF_SECONDS
        self._last_failure_error = error
        if (
            error in {"build_stalled", "build_turn_limit", "spend_limit_exceeded"}
            and self._control_only()
            and not self._side_chat()
        ):
            text = f"{text.rstrip()} The build stopped and will not retry automatically."
            domain = (
                FailureDomain.INFRASTRUCTURE
                if error == "spend_limit_exceeded"
                else FailureDomain.ARTIFACT
            )
            self._write_build_failure(domain, error, text, retryable=False)
        if progressed:
            self._partial_turns += 1
            self._retry_at = time.monotonic() + waits[0]
        else:
            self._failed_turns += 1
            self._retry_at = time.monotonic() + waits[min(self._failed_turns, len(waits)) - 1]
        # A failed design on a terminal limit (spend cap, loop stall, turn limit) must write
        # its terminal result before checkpointing so it exits cleanly instead of looping.
        if (
            self._designing()
            and error in {"spend_limit_exceeded", "build_stalled", "build_turn_limit"}
        ):
            tools = getattr(self, "design_tools", None)
            if tools is not None:
                fail_fn = getattr(tools, "fail_design", None)
                if callable(fail_fn):
                    fail_fn(error, text)
                else:
                    tools.done = True
                    self._write_design_failure_files(error, text)
            else:
                self._write_design_failure_files(error, text)
        # A failed adaptation must not buy another model turn or proof silently.
        # Keep the terminal result before checkpointing so reopening cannot retry it.
        if self._adapting() and self.workbench is not None and not self.workbench.done:
            from .adaptation.errors import turn_failure_code

            self.workbench.fail(turn_failure_code(error, text), text)
        ending = self._end_turn(message_id, "failed", error=error, message=text)
        self._journal_unsuccessful(journal, message_id)
        await self.client.emit(
            "assistant_message",
            message_id=assistant_message_id,
            stage=self.conversation.stage_name,
            invocation_id=invocation_id,
            payload={"text": text, "error": error},
        )
        await self._checkpoint()
        await self.client.emit(
            "turn_completed",
            stage=self.conversation.stage_name,
            invocation_id=invocation_id,
            payload=ending,
            acknowledge_through=self._turn_acknowledged_through,
        )

    async def _turn_until_interrupted(
        self,
        turn: Awaitable[None],
        *,
        command_sequence: int,
    ) -> dict[str, Any] | None:
        turn = asyncio.create_task(turn)
        poll_backoff = _CommandPollBackoff()
        while True:
            done, _pending = await asyncio.wait(
                {turn}, timeout=poll_backoff.next_delay()
            )
            if done:
                await turn
                return None
            try:
                pending = [
                    command
                    for command in await self.client.commands()
                    if int(command["sequence"]) > command_sequence
                ]
            except ConversationLeaseEnded:
                # The platform has ended this conversation: no answer or event can reach it, so
                # the turn stops here rather than polling a lease that is never accepted again.
                turn.cancel()
                with suppress(asyncio.CancelledError):
                    await turn
                raise
            except ConversationTransportError:
                continue
            if not pending:
                continue
            poll_backoff.reset()
            said = str(pending[0]["kind"]) not in _NOT_MESSAGES
            # While building, the person speaking stops the turn so they are answered now;
            # the build carries on after. Afterwards a new message waits for the turn to end.
            # When typed input_requests are enabled on a build turn, a stray user message
            # does not interrupt the build turn; only an explicit interrupt command does.
            if str(pending[0]["kind"]) != "interrupt" and not (
                said
                and self._control_only()
                and not self._typed_input_requests_enabled()
            ):
                continue
            interrupt = pending[0]
            interrupt_response = getattr(self.conversation, "interrupt_response", None)
            gracefully_interrupted = (
                bool(await interrupt_response())
                if interrupt_response is not None
                else False
            )
            if gracefully_interrupted:
                try:
                    await asyncio.wait_for(turn, timeout=30)
                except (TimeoutError, asyncio.TimeoutError):
                    await self.conversation.close()
            else:
                turn.cancel()
                with suppress(asyncio.CancelledError):
                    await turn
                await self.conversation.close()
            if not said:
                self._turn_acknowledged_through = max(
                    self._turn_acknowledged_through, int(interrupt["sequence"])
                )
            return interrupt

    async def _pump_events(
        self,
        queue: asyncio.Queue[Event | None],
        *,
        assistant_message_id: str,
        fallback_invocation_id: str,
        emitted_text: list[str],
        turn_failures: list[str],
    ) -> None:
        visible_stage = self.conversation.stage_name
        deltas = _DeltaCleaner()
        coalescer = _DeltaCoalescer(
            max_wait_seconds=getattr(
                self, "_delta_flush_window_seconds", _DELTA_FLUSH_WINDOW_SECONDS
            ),
            max_bytes=getattr(self, "_delta_flush_max_bytes", _DELTA_FLUSH_MAX_BYTES),
        )
        delta_stage, delta_invocation_id = visible_stage, fallback_invocation_id

        def _delta_spec(item: tuple[str, str, str, str, bool]) -> dict[str, Any]:
            msg_id, d_stage, d_inv, d_text, d_partial = item
            return {
                "kind": "assistant_delta",
                "message_id": msg_id,
                "stage": d_stage,
                "invocation_id": d_inv,
                "payload": {"text": d_text, "partial": d_partial},
            }

        def _take_pending_delta_specs() -> list[dict[str, Any]]:
            flushed = coalescer.flush()
            return [_delta_spec(flushed)] if flushed is not None else []

        async def _emit_events(batch: list[dict[str, Any]]) -> None:
            if not batch:
                return
            emit_batch = getattr(self.client, "emit_batch", None)
            if len(batch) > 1 and callable(emit_batch):
                await emit_batch(batch)
                return
            for spec in batch:
                await self.client.emit(
                    str(spec["kind"]),
                    payload=spec.get("payload"),
                    message_id=spec.get("message_id"),
                    stage=str(spec.get("stage") or ""),
                    invocation_id=spec.get("invocation_id"),
                    function_call_id=spec.get("function_call_id"),
                )

        async def _flush_pending_deltas() -> None:
            pending = _take_pending_delta_specs()
            if pending:
                await _emit_events(pending)

        while True:
            timeout = coalescer.time_until_flush()
            if timeout is not None:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=timeout)
                except (TimeoutError, asyncio.TimeoutError):
                    try:
                        await _flush_pending_deltas()
                    except ConversationLeaseEnded:
                        pass
                    except Exception:  # noqa: BLE001 - a lost delta flush must not end the turn.
                        traceback.print_exc()
                    continue
            else:
                event = await queue.get()
            try:
                if event is None:
                    # The message ends here, before its assistant_message: what is held goes out.
                    final_batch: list[dict[str, Any]] = []
                    rest = deltas.flush()
                    if rest:
                        final_batch.extend(
                            _delta_spec(item)
                            for item in coalescer.append(
                                rest,
                                message_id=assistant_message_id,
                                stage=delta_stage,
                                invocation_id=delta_invocation_id,
                                partial=True,
                            )
                        )
                    final_batch.extend(_take_pending_delta_specs())
                    if final_batch:
                        try:
                            await _emit_events(final_batch)
                        except ConversationLeaseEnded:
                            pass  # The client has said so once; nothing more can reach the platform.
                        except Exception:  # noqa: BLE001 - the pump still ends.
                            traceback.print_exc()
                    return
                if event.kind == DONE:
                    await _flush_pending_deltas()
                    if event.detail.get("outcome") == "failed":
                        reason = event.detail.get("stop_reason")
                        err_text = str(event.detail.get("error") or "stage failed")
                        if _is_spend_limit_error(
                            event.detail.get("api_error_status"), err_text
                        ):
                            self._terminal_turn_failure = "spend_limit_exceeded"
                        elif reason in {"read_loop", "validation_loop"}:
                            self._terminal_turn_failure = "build_stalled"
                        elif reason in {"max_turns", "error_max_turns", "call_budget_spent"}:
                            self._terminal_turn_failure = "build_turn_limit"
                        turn_failures.append(err_text)
                stage = str(event.detail.get("stage") or self.conversation.stage_name)
                invocation_id = str(
                    event.detail.get("invocation_id") or fallback_invocation_id
                )
                if event.detail.get("invocation_id"):
                    self.client.turn_context["active_invocation_id"] = invocation_id
                if stage != visible_stage:
                    stage_batch = _take_pending_delta_specs()
                    stage_batch.append(
                        {
                            "kind": "stage_changed",
                            "stage": stage,
                            "invocation_id": invocation_id,
                            "payload": {"from": visible_stage, "to": stage},
                        }
                    )
                    await _emit_events(stage_batch)
                    visible_stage = stage
                if event.kind == TEXT and event.text:
                    emitted_text.append(event.text)
                    shown = deltas.feed(event.text)
                    delta_stage, delta_invocation_id = stage, invocation_id
                    if shown:
                        ready_deltas = [
                            _delta_spec(item)
                            for item in coalescer.append(
                                shown,
                                message_id=assistant_message_id,
                                stage=stage,
                                invocation_id=invocation_id,
                                partial=bool(event.detail.get("partial")),
                            )
                        ]
                        if ready_deltas:
                            await _emit_events(ready_deltas)
                elif event.kind == TOOL:
                    call_id = str(event.detail.get("call_id") or "")
                    offered = self._offered_tools()
                    if offered is not None and event.tool.rsplit("__", 1)[-1] not in offered:
                        # The provider refuses it and the model carries on; the person has nothing to act on.
                        self._unoffered_calls.add(call_id)
                        print(f"builder_called_unoffered_tool tool={event.tool!r}", file=sys.stderr)
                        continue
                    tool_batch = _take_pending_delta_specs()
                    tool = event.tool.rsplit("__", 1)[-1]
                    self._tool_names[call_id] = tool
                    if self._nudge is not None:
                        from .nudge import READ_ONLY_TOOLS

                        if tool == "report_update":
                            self._nudge_dirty = False
                        elif tool not in READ_ONLY_TOOLS:
                            self._nudge_dirty = True
                    tool_batch.append(
                        {
                            "kind": "tool_started",
                            "stage": stage,
                            "invocation_id": invocation_id,
                            "function_call_id": call_id or None,
                            "payload": {"tool": tool, "label": event.detail.get("label")},
                        }
                    )
                    await _emit_events(tool_batch)
                    if (
                        tool in _WRITING_TOOLS
                        or not isinstance(self.conversation, BuilderConversation)
                    ) and not (
                        getattr(self, "_land_on_turn_complete", False)
                        and tool == "submit_scenario"
                    ):
                        checkpoint = await self._checkpoint(force=False)
                        if checkpoint is not None:
                            await self.client.emit(
                                "checkpoint_committed",
                                stage=stage,
                                invocation_id=invocation_id,
                                payload=checkpoint,
                            )
                elif event.kind == RESULT:
                    call_id = str(event.detail.get("call_id") or "")
                    if call_id in self._unoffered_calls:
                        self._unoffered_calls.discard(call_id)
                        print(f"builder_unoffered_tool_result text={_redact(event.text)!r}", file=sys.stderr)
                        continue
                    result_batch = _take_pending_delta_specs()
                    tool = self._tool_names.get(call_id, "")
                    if tool == "check_health":
                        self._last_health = str(event.text or "")
                    failed = bool(event.detail.get("is_error"))
                    result_batch.append(
                        {
                            "kind": "tool_result",
                            "stage": stage,
                            "invocation_id": invocation_id,
                            "function_call_id": call_id or None,
                            "payload": {
                                "tool": tool,
                                "text": _redact(_result_for_the_person(tool, str(event.text or ""))),
                                "is_error": failed,
                            },
                        }
                    )
                    await _emit_events(result_batch)
                elif event.kind == ARTIFACT:
                    artifact_batch = _take_pending_delta_specs()
                    artifact_batch.append(
                        {
                            "kind": "tool_result",
                            "stage": stage,
                            "invocation_id": invocation_id,
                            # Taken from the tool's own words, so it could be a URL.
                            "payload": {"artifact": _redact(event.detail.get("path"))},
                        }
                    )
                    await _emit_events(artifact_batch)
            except ConversationLeaseEnded:
                # Refused locally once the lease has ended; the client has already said so once,
                # so each event still queued is dropped quietly rather than with a traceback.
                pass
            except Exception:  # noqa: BLE001 - a lost event or scratch checkpoint must not end the turn.
                # What the turn says and whether it failed are recorded before any call here.
                traceback.print_exc()
            finally:
                queue.task_done()

    async def _run_platform_simulation(self, _args: dict[str, Any]) -> dict[str, Any]:
        async with self._checkpoint_lock:
            self._consolidate_ending_shards()
            status = await self.client.rerun(self.workspace)
        return {
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"Hosted run {status['state']} at {status['stage']}; "
                        "its durable results are available through read_results."
                    ),
                }
            ]
        }

    async def _read_platform_results(self, _args: dict[str, Any]) -> dict[str, Any]:
        status = await self.client.run_status()
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(status, sort_keys=True),
                }
            ]
        }

    def _offered_tools(self) -> set[str] | None:
        """Every tool the open session or its workers may call, by its own name (without its server); None when
        unknown."""
        spec = getattr(getattr(self.conversation, "stage", None), "spec", None)
        if spec is None:
            return None
        try:
            return {one.rsplit("__", 1)[-1] for one in (*spec.granted_anywhere(), DELEGATE_TOOL)}
        except Exception:  # noqa: BLE001 - unknown means every card is shown, as before
            return None

    def _ask_reply(self, text: str, *, is_error: bool | None, from_the_cli: bool) -> Any:
        """A reply to a question in the form its caller takes.

        When the Claude CLI asks with its own question tool, this is its permission callback,
        which must return a permission result: a deny carries the words back to the model. The
        kit's own confirmations and other backends take a tool result."""
        if from_the_cli and self.backend_name == "claude":
            from claude_agent_sdk.types import PermissionResultDeny

            return PermissionResultDeny(message=text)
        reply: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if is_error is not None:
            reply["is_error"] = is_error
        return reply

    def _build_interactive_input_enabled(self) -> bool:
        return os.environ.get("ALK_BUILD_INTERACTIVE_INPUT", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }

    async def _ask(
        self, tool_name: str, payload: dict[str, Any], _context: Any
    ) -> Any:
        asked = [one for one in payload.get("questions") or [] if isinstance(one, dict)]
        # A design asks the person even when the platform started its turn: its approval blocks.
        # Build-time interactive questions are opt-in via ALK_BUILD_INTERACTIVE_INPUT.
        if (
            self._from_platform
            and not self._designing()
            and not self._build_interactive_input_enabled()
        ):
            return self._ask_reply(
                "Nobody answers during the build or its check. Decide it yourself from "
                "the agent and the contract, and say what you decided in your summary.",
                is_error=None,
                from_the_cli=bool(asked),
            )
        question = str(
            payload.get("question")
            or "\n".join(str(one.get("question") or "") for one in asked if one.get("question"))
            or "What information should I use?"
        )
        options = [
            (
                f"{option.get('label')}: {option.get('description')}"
                if option.get("description")
                else str(option.get("label"))
            )
            if isinstance(option, dict)
            else str(option)
            for option in (payload.get("options") or (asked[0].get("options") if asked else None) or [])
        ]
        from .input_needed import asks_for_credential

        if (
            self._from_platform
            and not self._designing()
            and asks_for_credential("\n".join([question, *options]))
        ):
            return self._ask_reply(
                _CREDENTIAL_QUESTION_REFUSAL,
                is_error=None,
                from_the_cli=bool(asked),
            )
        pending_path = self.workspace / _PENDING_QUESTION
        try:
            pending = json.loads(pending_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pending = {}
        # A restored question was cleaned on its way to the platform, so both sides are cleaned
        # before they are compared; otherwise a same-attempt recovery would ask the same question
        # twice. When resuming a parked question after continue_customization (tool_name == "resume"
        # or marked parked), always mint a fresh message_id because the platform closed the prior
        # question message when the parked turn ended.
        if (
            tool_name != "resume"
            and not pending.get("parked")
            and redact_strings(pending.get("question")) == redact_strings(question)
            and redact_strings(pending.get("options")) == redact_strings(options)
            and pending.get("message_id")
        ):
            message_id = str(pending["message_id"])
        else:
            message_id = str(uuid.uuid4())
            pending = {
                "message_id": message_id,
                "question": question,
                "options": options,
            }
            temporary = pending_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(pending, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            temporary.replace(pending_path)
        await self._checkpoint()
        # The model wrote the question and its options. The workspace file keeps them as asked;
        # what leaves the sandbox is cleaned: the event below, the workspace checkpoint's copy of
        # the file, and, in control-only mode, the coordinator_state _checkpoint sends instead.
        shown_question, *shown_options = _redact([question, *options])
        await self.client.emit(
            "question_requested",
            message_id=message_id,
            stage=self.conversation.stage_name,
            payload={
                "prompt": shown_question,
                "options": shown_options,
                **(
                    {"design_proposal": _redact(payload["design_proposal"])}
                    if tool_name in _PROPOSAL_ASKED and "design_proposal" in payload
                    else {}
                ),
                **(
                    {"design_edits": payload["design_edits"]}
                    if tool_name in _PROPOSAL_ASKED and isinstance(payload.get("design_edits"), dict)
                    else {}
                ),
                **({"options_only": True} if payload.get("options_only") else {}),
                # Only code's own approval question carries data; a model's question never does.
                **(
                    {"data": payload["data"]}
                    if tool_name == "finish_adaptation" and isinstance(payload.get("data"), dict)
                    else {}
                ),
            },
        )
        self._asking = True
        try:
            # Code reads the answer to its own question: only the model's is told how it was given.
            framed_by = {} if tool_name in _CODE_ASKED else payload
            return await self._await_reply(
                message_id,
                asked,
                framed_by,
                question=shown_question,
                options=shown_options,
            )
        finally:
            self._asking = False

    async def _await_reply(
        self,
        message_id: str,
        asked: list[dict[str, Any]],
        payload: dict[str, Any],
        *,
        question: str = "",
        options: Sequence[str] = (),
    ) -> Any:
        pending_path = self.workspace / _PENDING_QUESTION
        # A design or interactive build waits a set window for the person, then parks rather
        # than idling the sandbox.
        if self._designing():
            deadline: float | None = time.monotonic() + float(
                os.environ.get("ALK_DESIGN_QUESTION_WINDOW_SECONDS") or 900
            )
        elif self._from_platform and self._build_interactive_input_enabled():
            deadline = time.monotonic() + float(
                os.environ.get("ALK_BUILD_QUESTION_WINDOW_SECONDS") or 300
            )
        else:
            deadline = None
        poll_backoff = _CommandPollBackoff()
        with asking_a_person():
            while not self.stopping.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    if self._designing():
                        return await self._park_design(asked)
                    return await self._park_build(question, options, asked)
                commands = await self.client.commands()
                for command in commands:
                    command_payload = command.get("payload") or {}
                    if str(command_payload.get("reply_to") or "") != message_id:
                        continue
                    answer = str(command_payload.get("content") or "").strip()
                    try:
                        pending_path.unlink()
                    except FileNotFoundError:
                        pass
                    await self._checkpoint()
                    answer_sequence = int(command["sequence"])
                    answered = _framed_answer(answer, command_payload, payload, asked)
                    if not any(
                        self._turn_acknowledged_through
                        < int(queued["sequence"])
                        < answer_sequence
                        for queued in commands
                    ):
                        self._turn_acknowledged_through = max(
                            self._turn_acknowledged_through, answer_sequence
                        )
                    # The turn carries on after the answer (a design builds for an hour), so the
                    # platform settles the question now rather than at turn_completed.
                    refused = self._edits_refused(
                        answered, command_payload.get("design_edits")
                    )
                    try:
                        await self.client.emit(
                            "question_answered",
                            message_id=message_id,
                            stage=self.conversation.stage_name,
                            payload={
                                "reply_message_id": str(command["message_id"]),
                                **(
                                    {"design_edits_refused": refused} if refused else {}
                                ),
                            },
                        )
                    except ConversationTransportError as exc:
                        # A platform without this event refuses it; turn_completed settles the
                        # question there.
                        if exc.status != 400:
                            raise
                    if asked and self.backend_name == "claude":
                        # The CLI's own question tool takes its answers as an allowed, rewritten input.
                        from claude_agent_sdk.types import PermissionResultAllow

                        return PermissionResultAllow(
                            updated_input={
                                "questions": asked,
                                "answers": {
                                    str(one.get("question") or ""): answered for one in asked
                                },
                            }
                        )
                    reply = self._ask_reply(answered, is_error=not bool(answer), from_the_cli=False)
                    if isinstance(command_payload.get("design_edits"), dict):
                        reply["design_edits"] = command_payload["design_edits"]
                    return reply
                remaining = (
                    max(0.0, deadline - time.monotonic())
                    if deadline is not None
                    else None
                )
                delay = poll_backoff.next_delay(remaining=remaining)
                if delay > 0:
                    await asyncio.sleep(delay)
        return self._ask_reply(
            "The conversation was stopped.", is_error=True, from_the_cli=bool(asked)
        )

    async def _park_build(
        self, question: str, options: Sequence[str], asked: list[dict[str, Any]]
    ) -> Any:
        """Checkpoint an interactive build waiting on an answer, write the input request the
        platform parks it on, then finish the build's turn."""
        from .input_needed import (
            BuildInputRequest,
            MissingInputField,
            MissingInputOption,
            asks_for_credential,
            checkpoint_resume_point,
            write_input_needed,
        )

        if asks_for_credential("\n".join([question, *options])):
            return self._ask_reply(
                _CREDENTIAL_QUESTION_REFUSAL,
                is_error=True,
                from_the_cli=bool(asked),
            )
        _mark_pending_question_parked(self.workspace)
        await self._checkpoint()
        resume_stage, failed_stage = checkpoint_resume_point(self.workspace)
        field_options = [
            MissingInputOption(label=str(opt), value=str(opt))
            for opt in options
            if str(opt).strip()
        ]
        prompt_text = (question or "Provide additional information to continue the build.").strip()
        request = BuildInputRequest(
            reason_code="build_clarification_needed",
            failed_stage=failed_stage,
            resume_stage=resume_stage,
            summary=prompt_text,
            fields=[
                MissingInputField(
                    key="clarification",
                    kind="choice" if field_options else "text",
                    label=prompt_text,
                    description="Your answer will be used to resume the build from where it paused.",
                    required=True,
                    sensitive=False,
                    options=field_options,
                )
            ],
        )
        write_input_needed(request, self.workspace)
        (self.workspace / _BUILD_FINISHED).write_text(
            json.dumps({"status": "waiting", "reason_code": request.reason_code}),
            encoding="utf-8",
        )
        if asked and self.backend_name == "claude":
            from claude_agent_sdk.types import PermissionResultDeny

            return PermissionResultDeny(message=_BUILD_PARKED, interrupt=True)
        return {"content": [{"type": "text", "text": _BUILD_PARKED}], "is_error": True}

    async def _park_design(self, asked: list[dict[str, Any]]) -> Any:
        """Checkpoint the design with its open question, then finish the job as waiting: the
        platform keeps the checkpoint, and continuing the design starts from it."""
        from .design.hosted import OUTPUT, design_job
        from .design.tools import FINISHED_MARKER, PARKED, RESULT

        _mark_pending_question_parked(self.workspace)
        await self._checkpoint()
        attempt_id = design_job(self.job).attempt_id
        output = self.workspace / OUTPUT
        output.mkdir(parents=True, exist_ok=True)
        (output / RESULT).write_text(
            json.dumps(
                {
                    "status": "failed",
                    "attempt_id": attempt_id,
                    "failure": {
                        "code": "design_waiting",
                        "message": "the design is waiting for an answer; continue it to resume",
                    },
                }
            ),
            encoding="utf-8",
        )
        (self.workspace / FINISHED_MARKER).write_text(
            json.dumps({"status": "failed", "attempt_id": attempt_id}), encoding="utf-8"
        )
        if asked and self.backend_name == "claude":
            from claude_agent_sdk.types import PermissionResultDeny

            return PermissionResultDeny(message=PARKED)
        return {"content": [{"type": "text", "text": PARKED}], "is_error": True}

    def _provider_sessions_key(self) -> dict[str, str]:
        return {
            "project_key": "futureagi-provider-sessions",
            "session_id": self.client.capabilities.conversation_id,
            "subpath": "",
        }

    async def _restore_provider_sessions(self) -> None:
        """Bring back the model sessions when a fresh workspace arrived without them."""
        if (self.workspace / _PROVIDER_SESSIONS).is_file():
            return
        try:
            body = await self.client.load_session(self._provider_sessions_key())
        except ConversationTransportError:
            return
        entries = body.get("entries") or []
        sessions = entries[-1].get("sessions") if entries and isinstance(entries[-1], dict) else None
        if isinstance(sessions, dict) and sessions:
            self._write_dotfile(_PROVIDER_SESSIONS, sessions)
        if (self.workspace / _LEDGER).is_file():
            return
        try:
            kept = await self.client.load_session(
                {**self._provider_sessions_key(), "project_key": "futureagi-ledger"}
            )
        except ConversationTransportError:
            return
        entries = kept.get("entries") or []
        ledger = entries[-1].get("ledger") if entries and isinstance(entries[-1], dict) else None
        if isinstance(ledger, dict):
            self._write_dotfile(_LEDGER, ledger)

    async def _checkpoint(self, *, force: bool = True) -> dict[str, Any] | None:
        if not force and self._last_tool_checkpoint_at is not None:
            if (
                time.monotonic() - self._last_tool_checkpoint_at
                < self._tool_checkpoint_debounce_seconds
            ):
                return None
        if self._record_provider_session():
            try:
                await self.client.append_session(
                    self._provider_sessions_key(),
                    [
                        {
                            "type": "provider_sessions",
                            "uuid": str(uuid.uuid4()),
                            "sessions": self._provider_sessions(),
                        }
                    ],
                )
            except ConversationTransportError:
                pass
        if self._control_only():
            async with self._checkpoint_lock:
                self._record_turn_spend()
                files: dict[str, Any] = {}
                current_journal = self._read_journal()
                journal_delta: dict[str, str | None] = {
                    key: value
                    for key, value in current_journal.items()
                    if self._checkpointed_journal.get(key) != value
                }
                for key in self._checkpointed_journal:
                    if key not in current_journal:
                        journal_delta[key] = None
                if journal_delta:
                    files[_JOURNAL] = journal_delta
                pending_path = self.workspace / _PENDING_QUESTION
                if pending_path.is_file():
                    pending_data = json.loads(pending_path.read_text(encoding="utf-8"))
                    if isinstance(pending_data, dict):
                        pending_data = cleaned_pending_question(pending_data)
                    files[_PENDING_QUESTION] = pending_data
                self._read_turn_endings()  # initialize once for a pre-existing workspace
                new_endings = self._pending_endings.copy()
                if new_endings:
                    files[_TURN_ENDINGS] = new_endings
                turn_spend = self._read_turn_spend()
                if turn_spend:
                    files[_TURN_SPEND] = turn_spend
                pending_continuation = self._read_pending_continuation()
                if pending_continuation:
                    files[_PENDING_CONTINUATION] = {"message_id": pending_continuation}
                await self.client.append_session(
                    self._coordinator_state_key(),
                    [
                        {
                            "type": "coordinator_state",
                            "uuid": str(uuid.uuid4()),
                            "files": files,
                        }
                    ],
                )
                self._checkpointed_journal = dict(current_journal)
                self._pending_continuation_checkpointed = bool(pending_continuation)
                for key, ending in new_endings.items():
                    if self._pending_endings.get(key) is ending:
                        del self._pending_endings[key]
                self._compact_turn_endings()
                self._last_tool_checkpoint_at = None if force else time.monotonic()
                return {"control_only": True, "stored": True}
        async with self._checkpoint_lock:
            if not force and self._last_tool_checkpoint_at is not None:
                if (
                    time.monotonic() - self._last_tool_checkpoint_at
                    < self._tool_checkpoint_debounce_seconds
                ):
                    return None
            self._record_turn_spend()
            self._consolidate_ending_shards()
            previous_digest = getattr(self.client, "_last_checkpoint_digest", None)
            pending_continuation = self._read_pending_continuation()
            if not force and isinstance(self.client, ConversationClient):
                result = await self.client.checkpoint(
                    self.workspace, skip_if_unchanged=True
                )
            else:
                result = await self.client.checkpoint(self.workspace)
            self._pending_continuation_checkpointed = bool(pending_continuation)
            # Only per-tool checkpoints advance the tool debounce timer; turn-boundary
            # checkpoints (force=True) reset it so the next turn's first write persists.
            self._last_tool_checkpoint_at = None if force else time.monotonic()
            current_digest = getattr(self.client, "_last_checkpoint_digest", None)
            if (
                not force
                and previous_digest is not None
                and current_digest == previous_digest
            ):
                return None
            return result

    def _compact_turn_endings(self) -> None:
        # A concurrent ending may have been recorded while the append was in flight.
        # Keep its loose file until the coordinator acknowledges it.
        if self._pending_endings:
            return
        endings = self._read_turn_endings()
        # Pay for rewriting the snapshot only after a proportional batch of new files.
        if len(self._loose_ending_paths) < max(32, len(endings) // 8):
            return
        self._write_dotfile(_TURN_ENDINGS, endings)
        for path in self._loose_ending_paths:
            path.unlink(missing_ok=True)
        self._loose_ending_paths.clear()

    def _coordinator_state_key(self) -> dict[str, str]:
        return {
            "project_key": "futureagi-coordinator-state",
            "session_id": self.client.capabilities.conversation_id,
            "subpath": "",
        }

    async def _restore_coordinator_state(self) -> None:
        body = await self.client.load_session(self._coordinator_state_key())
        entries = body.get("entries") or []
        if not entries:
            return
        # Each entry holds only the endings added since the one before it.
        endings: dict[str, Any] = {}
        journal_state: dict[str, str] = {}
        has_journal = False
        for entry in entries:
            entry_files = entry.get("files") or {}
            added = entry_files.get(_TURN_ENDINGS)
            if isinstance(added, dict):
                endings.update(added)
            for journal_patch in (entry_files.get(_JOURNAL), entry.get("journal_delta")):
                if isinstance(journal_patch, dict):
                    for key, value in journal_patch.items():
                        if value is None:
                            journal_state.pop(str(key), None)
                        else:
                            journal_state[str(key)] = str(value)
                    has_journal = True
        files = dict(entries[-1]["files"])
        if has_journal:
            files[_JOURNAL] = dict(journal_state)
        # A missing ending or a proven local replacement can bring its marker along.
        remote = self._valid_endings(endings)
        reconciled, superseded = self._load_turn_endings(remote)
        local_only = {
            key: value for key, value in reconciled.items() if value != remote.get(key)
        }
        if local_only:
            journal = self._read_journal()
            terminal = {
                key: journal[key]
                for key in local_only
                if journal.get(key) in {"completed", "ended"}
            }
            if terminal:
                files[_JOURNAL] = {**files.get(_JOURNAL, {}), **terminal}
        for name in (_JOURNAL, _PENDING_QUESTION, _TURN_SPEND, _PENDING_CONTINUATION):
            path = self.workspace / name
            if name in files:
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(files[name]), encoding="utf-8")
                temporary.replace(path)
            else:
                path.unlink(missing_ok=True)
        path = self.workspace / _TURN_ENDINGS
        # Install the reconciled snapshot before discarding superseded local shards.
        self._checkpointed_journal = dict(journal_state)
        self._pending_continuation_checkpointed = _PENDING_CONTINUATION in files
        self._endings = reconciled
        self._pending_endings = local_only
        if self._endings:
            self._write_dotfile(_TURN_ENDINGS, self._endings)
        else:
            path.unlink(missing_ok=True)
        for shard in superseded:
            shard.unlink(missing_ok=True)
            self._loose_ending_paths.discard(shard)
        self.conversation = self._conversation()

    def _provider_sessions(self) -> dict[str, str]:
        path = self.workspace / _PROVIDER_SESSIONS
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {
            str(key): str(value)
            for key, value in body.items()
            if isinstance(value, str) and value
        }

    def _record_provider_session(self) -> bool:
        stage = self.conversation.stage
        if stage is None or not stage.session_id:
            return False
        sessions = self._provider_sessions()
        key = f"{self.backend_name}:{self.conversation.stage_name}"
        if sessions.get(key) == stage.session_id:
            return False
        sessions[key] = stage.session_id
        path = self.workspace / _PROVIDER_SESSIONS
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(sessions, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)
        return True

    def _read_journal(self) -> dict[str, str]:
        path = self.workspace / _JOURNAL
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(key): str(value) for key, value in body.items()}

    def _write_journal(self, body: dict[str, str]) -> None:
        path = self.workspace / _JOURNAL
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(body, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)


logger = logging.getLogger(__name__)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one hosted ALK conversation")
    parser.add_argument("--job", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--capabilities", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--reviewed-snapshot", type=Path)
    return parser


async def _run(args: argparse.Namespace) -> None:
    capabilities = load_conversation_capabilities(args.capabilities)
    policy = load_chat_policy(args.policy)
    job = json.loads(args.job.read_text(encoding="utf-8"))
    runtime = HostedChatRuntime(
        client=ConversationClient(capabilities),
        policy=policy,
        workspace=args.workspace,
        source=args.source,
        job=job,
        reviewed_snapshot=getattr(args, "reviewed_snapshot", None),
        job_path=args.job,
    )
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                loop.add_signal_handler(signum, runtime.stopping.set)
            except NotImplementedError:
                pass
    await runtime.run()


def main(argv: list[str] | None = None) -> int:
    try:
        establish_isolation()
    except IsolationUnavailable as exc:
        print(f"IsolationUnavailable: {exc}", file=sys.stderr, flush=True)
        return 2
    try:
        disable_dumpable()
    except OSError as exc:
        logger.warning("prctl(PR_SET_DUMPABLE, 0) failed: %s", exc)
    args = _parser().parse_args(argv)
    from .grounding import publish_source_root

    # A `file:` source may cite the agent's own source: every proof this process runs reads it from here.
    publish_source_root(args.source)
    try:
        asyncio.run(_run(args))
    except (ConversationTransportError, ReleaseError, ValueError, OSError) as exc:
        print(f"hosted conversation stopped: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
