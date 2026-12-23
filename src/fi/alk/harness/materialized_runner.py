"""Hosted execution and deterministic grading for sealed materialized synthetic suites.

Drives ``ocr_document``, ``speech_asr``, ``multimodal_vqa``, and ``procedural_sim``
scenarios inside the trusted hosted controller without booting PostgreSQL or an MCP
world-tool subprocess:

- ``ocr_document`` & ``multimodal_vqa``: attaches each scenario's rendered image as a
  base64 ``image_url`` data URI content part in the OpenAI-compatible chat request
  (translated by AgentCC to Gemini ``inlineData``).
- ``speech_asr``: attaches each scenario's WAV/audio file as an ``input_audio`` content
  part (translated by AgentCC to Gemini ``inlineData``).
- ``procedural_sim``:
  - ``card_arithmetic.v1``: single-turn math reasoning graded via exact rational solver
    verification (``evaluate_card_decision``).
  - ``wordle_exact.v1``: multi-turn interactive tool loop (``guess``, ``get_state``)
    backed by an in-controller oracle that NEVER exposes ``target_word``.
  - ``portsim_berth.v1`` / ``airops_recovery.v1``: multi-turn interactive discrete-event
    tool loop backed by ``PortSimWorld`` / ``AirOpsWorld`` exposing only agent-visible
    observations and grading via ``score_for_rules`` / ``airops_reward``.

Security invariant (INV-2):
- ``private/ground_truth/<key>.json`` is ONLY read inside this trusted controller module.
- Raw ground truth values are NEVER passed to the agent under test and NEVER emitted in
  transcripts, tool outputs, sub-goal reasons, evaluation reasons, or receipt reasons.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .call_runner import (
    ArtifactUploader,
    CallRunnerContext,
    _clean_call_execution_id,
    _upload_tool_trace,
)
from .chat_call_runner import _duration_ms, _record_text_usage
from .corpora.verdict import (
    PredictionRecord,
    asr_verifier,
    document_fields_verifier,
    document_fields_with_damage_verifier,
    latex_ocr_verifier,
    layout_detection_verifier,
    mcq_vqa_verifier,
    multilingual_ocr_verifier,
    numeric_answer_verifier,
    ocr_cer_verifier,
    resolve_verifier,
)
from .hosted_agent import AgentSpec
from .hosted_scheduler import (
    CallAborted,
    CallSummary,
    Evaluation,
    ReceiptFailure,
    ResultReceipt,
    Scenario,
    SubGoalResult,
)
from .job import FailureDomain, HarnessStage
from .outbound import ArtifactKind, format_rfc3339_millis
from .releases import HOSTED_AGENT
from .run.conversation import Exchange, Transcript
from .terminal_verdict import Decision, Status
from .usage import simulator_funding
from .world.runtime import Call

logger = logging.getLogger(__name__)

MATERIALIZATION_CONFIG_FILENAME = "materialization_config.json"
PRIVATE_GROUND_TRUTH_REL = "private/ground_truth"

_AUDIO_FORMAT_BY_MIME: dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/aac": "aac",
}

_MAX_WORDLE_TOOL_ROUNDS = 12
_MAX_DISCRETE_EVENT_TOOL_ROUNDS = 30
_PASS_SCORE_THRESHOLD_DISCRETE = 0.5
_DEFAULT_CLIENT_TIMEOUT_S = 120.0
_DEFAULT_CLIENT_MAX_RETRIES = 2
_DEFAULT_SCENARIO_TIMEOUT_S = 300.0
_VERIFIER_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_CARD_LABEL_PREFIX_RE = re.compile(
    r"^\s*(?:(?:\*\*|__|\*|_)\s*)?"
    r"(?:the\s+)?"
    r"(?:(?:final|exact|my)\s+)?"
    r"(?:answer|solution|expression|result|final)"
    r"\s*(?::\s*(?:\*\*|__|\*|_)|(?:\*\*|__|\*|_)?\s*[:=\-])\s*",
    flags=re.IGNORECASE,
)


def _default_openai_client() -> Any:
    """Build a bounded AsyncOpenAI client routed through Agent Command Center."""
    from openai import AsyncOpenAI  # noqa: PLC0415

    from fi.agentcc import gateway  # noqa: PLC0415

    configured = gateway()
    if configured is None:
        raise CallAborted(
            "hosted_agent_model_unavailable: AGENTCC_API_KEY is not set",
            code="hosted_agent_model_unavailable",
        )
    return AsyncOpenAI(
        base_url=configured.openai_base_url,
        api_key=configured.api_key,
        timeout=_DEFAULT_CLIENT_TIMEOUT_S,
        max_retries=_DEFAULT_CLIENT_MAX_RETRIES,
    )


async def _close_client(client: Any) -> None:
    """Close an async/sync OpenAI client cleanly without masking prior exceptions."""
    close_fn = getattr(client, "close", None) or getattr(client, "aclose", None)
    if not callable(close_fn):
        return
    try:
        maybe_coro = close_fn()
        if inspect.isawaitable(maybe_coro):
            await maybe_coro
    except Exception:  # noqa: BLE001
        logger.debug("materialized runner client close failed", exc_info=True)


def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Parse tool-call arguments strictly into a JSON object (dict)."""
    if raw_args is None or raw_args == "":
        return {}, None
    if isinstance(raw_args, Mapping):
        return dict(raw_args), None
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except ValueError:
            return None, "arguments must be valid JSON"
        if not isinstance(parsed, dict):
            return None, "arguments must be a JSON object"
        return parsed, None
    return None, "arguments must be a JSON object"


def is_materialized_bundle(bundle_dir: Path) -> bool:
    """Return ``True`` iff ``bundle_dir`` is a composed materialized synthetic suite bundle."""
    root = Path(bundle_dir)
    if (root / MATERIALIZATION_CONFIG_FILENAME).is_file():
        return True
    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        try:
            body = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if isinstance(body, Mapping) and isinstance(body.get("metadata"), Mapping):
            return body["metadata"].get("materialized_suite") is True
    return False


@dataclass(frozen=True)
class MaterializedGrade:
    """Normalized deterministic verdict returned by ``grade_materialized_response``."""

    verifier_id: str
    graded: bool
    passed: bool
    score: float
    reason: str
    details: dict[str, Any] = field(default_factory=dict)
    failure_code: str | None = None
    failure_detail: str | None = None


def _audio_format_for(media_mime: str, media_path: str) -> str:
    cleaned = (media_mime or "").strip().lower()
    if cleaned in _AUDIO_FORMAT_BY_MIME:
        return _AUDIO_FORMAT_BY_MIME[cleaned]
    ext = Path(media_path).suffix.lower().lstrip(".")
    if ext in {"wav", "mp3", "flac", "ogg", "webm", "aac"}:
        return ext
    return "wav"


def _load_scenario_doc(bundle_dir: Path, source_key: str) -> dict[str, Any]:
    path = bundle_dir / "scenarios" / source_key / "scenario.json"
    if not path.is_file():
        raise FileNotFoundError(f"scenario.json missing for {source_key!r}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"scenario.json for {source_key!r} must be a JSON object")
    return raw


def _load_private_ground_truth(bundle_dir: Path, source_key: str) -> dict[str, Any]:
    path = bundle_dir / PRIVATE_GROUND_TRUTH_REL / f"{source_key}.json"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(
            f"private sealed ground truth missing for {source_key!r}"
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(
            f"private ground truth for {source_key!r} must be a JSON object"
        )
    return raw


def _scenario_prompt(scenario_doc: Mapping[str, Any]) -> str:
    for key in ("instruction", "prompt", "brief", "description"):
        val = scenario_doc.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "Complete the task accurately and concisely."


def _build_multimodal_user_content(
    bundle_dir: Path,
    scenario_doc: Mapping[str, Any],
    prompt: str,
) -> tuple[str | list[dict[str, Any]], str]:
    """Return ``(openai_user_content, transcript_user_text)`` for a materialized scenario."""
    media_kind = str(scenario_doc.get("media_kind") or "").strip().lower()
    media_path = str(scenario_doc.get("media_path") or "").strip()
    media_mime = str(scenario_doc.get("media_mime") or "").strip().lower()

    if media_kind in ("image", "audio") and media_path:
        rel = Path(media_path)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"unsafe media_path: {media_path!r}")
        full_path = bundle_dir / rel
        if full_path.is_symlink() or not full_path.is_file():
            raise FileNotFoundError(f"scenario media file missing: {media_path!r}")
        raw_bytes = full_path.read_bytes()
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        if media_kind == "image":
            mime = media_mime or "image/png"
            content: list[dict[str, Any]] = [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                },
            ]
            label = f"[Attached image: {rel.name} ({mime}, {len(raw_bytes)} bytes)]\n\n{prompt}"
            return content, label
        audio_fmt = _audio_format_for(media_mime, media_path)
        mime = media_mime or f"audio/{audio_fmt}"
        content = [
            {"type": "text", "text": prompt},
            {
                "type": "input_audio",
                "input_audio": {"data": b64, "format": audio_fmt},
            },
        ]
        label = f"[Attached audio: {rel.name} ({mime}, {len(raw_bytes)} bytes)]\n\n{prompt}"
        return content, label

    return prompt, prompt


def _message_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if content is None and isinstance(message, Mapping):
        content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text":
                text = str(item.get("text") or "").strip()
                if text:
                    parts.append(text)
            elif hasattr(item, "text") and getattr(item, "text"):
                parts.append(str(getattr(item, "text")).strip())
        return "\n".join(parts).strip()
    return ""


def _usage_tokens(response: Any) -> int:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    prompt_tokens = getattr(usage, "prompt_tokens", None) or 0
    completion_tokens = getattr(usage, "completion_tokens", None) or 0
    return int(prompt_tokens) + int(completion_tokens)


def _format_decision_reason(
    verifier_id: str, decision: Decision, score: float
) -> str:
    """Format a concise, INV-2-safe reason string (NEVER includes raw ground truth)."""
    details = (
        (decision.provenance or {}).get("details")
        if isinstance(decision.provenance, Mapping)
        else None
    )
    if not isinstance(details, Mapping):
        details = {}

    if verifier_id in ("document_fields.v1", "document_fields_with_damage.v1"):
        matched = details.get("matched_fields")
        total = details.get("total_fields")
        if details.get("parsed_ok") is False:
            why = details.get("reason") or "invalid_json"
            return f"{verifier_id}: could not parse JSON response ({why}); score={score:.3f}"
        extra = ""
        hallucinated = details.get("hallucinated_occluded_fields")
        if isinstance(hallucinated, Sequence) and hallucinated:
            extra = f"; hallucinated occluded fields: {', '.join(str(k) for k in hallucinated)}"
        return f"{verifier_id}: matched {matched}/{total} fields (score={score:.3f}){extra}"

    if verifier_id in ("asr_error_rate.v1", "fleurs_asr.v1", "ocr_cer.v1", "multilingual_ocr.v1"):
        err = details.get("error_rate")
        unit = str(details.get("error_unit") or "err").upper()
        if isinstance(err, (int, float)):
            return f"{verifier_id}: {unit}={float(err):.3f} (score={score:.3f})"

    if verifier_id == "numeric_answer.v1":
        if details.get("parsed_ok") is False:
            return f"{verifier_id}: unparseable numeric answer ({details.get('reason') or 'invalid'}); score={score:.3f}"
        bucket = details.get("error_magnitude") or ("exact" if decision.status is Status.PASSED else "mismatch")
        return f"{verifier_id}: {bucket} (score={score:.3f})"

    status_label = "passed" if decision.status is Status.PASSED else "failed"
    return f"{verifier_id}: {status_label} (score={score:.3f})"


def _decision_score(decision: Decision) -> float:
    """Extract the verifier's continuous score [0.0, 1.0], falling back to binary pass/fail."""
    if decision.score is not None:
        return max(0.0, min(1.0, round(float(decision.score), 6)))
    return 1.0 if decision.status is Status.PASSED else 0.0


def _grade_from_decision(verifier_id: str, decision: Decision) -> MaterializedGrade:
    if not decision.graded or decision.status is Status.ERRORED:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=decision.failure_detail or f"{verifier_id}: verifier errored",
            failure_code=decision.failure_code or "verifier_failed",
            failure_detail=decision.failure_detail or "deterministic verifier failed",
        )
    passed = decision.status is Status.PASSED
    score = _decision_score(decision)
    details = (
        dict((decision.provenance or {}).get("details") or {})
        if isinstance(decision.provenance, Mapping)
        else {}
    )
    return MaterializedGrade(
        verifier_id=verifier_id,
        graded=True,
        passed=passed,
        score=score,
        reason=_format_decision_reason(verifier_id, decision, score),
        details=details,
    )


def _normalize_latex_arithmetic(expr: str) -> str:
    """Convert common LaTeX/Unicode arithmetic notation into plain +,-,*,/,(,) syntax."""
    s = str(expr or "").strip()
    if not s:
        return ""
    s = s.replace("\\left", "").replace("\\right", "")
    for _ in range(4):
        updated = re.sub(
            r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}",
            r"((\1)/(\2))",
            s,
        )
        if updated == s:
            break
        s = updated
    s = re.sub(r"\\times\b|\\cdot\b|\\ast\b", "*", s)
    s = re.sub(r"\\div\b", "/", s)
    s = s.replace("×", "*").replace("÷", "/").replace("−", "-").replace("–", "-")
    if "=" in s:
        parts = [p.strip() for p in s.split("=") if p.strip()]
        if len(parts) >= 2:
            op_parts = [p for p in parts if re.search(r"[+\-*/()]", p)]
            s = op_parts[0] if op_parts else parts[0]
    return s.strip().strip(".,;:")


def _looks_like_card_expr(candidate: str) -> bool:
    if not candidate or "**" in candidate:
        return False
    return bool(
        re.search(r"\d", candidate)
        and re.search(r"[+\-*/]", candidate)
        and re.fullmatch(r"[\d\s+\-*/().]+", candidate)
    )


def _strip_card_candidate_wrappers(candidate: str) -> str:
    """Remove leading Markdown list/label prefixes and outer emphasis wrappers."""
    s = str(candidate or "").strip()
    if not s:
        return ""
    s = re.sub(r"^\s*(?:[-*•>]\s+)+", "", s)
    for _ in range(2):
        updated = _CARD_LABEL_PREFIX_RE.sub("", s).strip()
        if updated == s:
            break
        s = updated
    for delim in ("**", "__", "`"):
        if len(s) > 2 * len(delim) and s.startswith(delim) and s.endswith(delim):
            inner = s[len(delim) : -len(delim)].strip()
            if delim not in inner:
                s = inner
    return s


def _extract_card_expression(answer: str) -> str:
    """Extract a clean arithmetic expression from prose/Markdown/LaTeX LLM responses.

    Inside each priority tier, matches are checked in reverse order so final answers
    win over earlier scratchpad work.
    """
    raw = str(answer or "").strip()
    if not raw:
        return ""

    candidates: list[str] = []
    tier_patterns: tuple[tuple[str, int], ...] = (
        (r"<answer>\s*(.*?)\s*</answer>", re.IGNORECASE | re.DOTALL),
        (r"\\boxed\s*\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", 0),
        (r"\$\$(.*?)\$\$", re.DOTALL),
        (r"\\\[(.*?)\\\]", re.DOTALL),
        (r"(?<!\$)\$(?!\$)([^$\n]+)(?<!\$)\$(?!\$)", 0),
        (r"```(?:[a-zA-Z0-9_-]*)\n(.*?)```", re.DOTALL),
        (r"`([^`\n]+)`", 0),
        (r"\*\*((?:(?!\*\*)[^\n])+?)\*\*", 0),
    )
    for pat, flags in tier_patterns:
        matches = list(re.finditer(pat, raw, flags=flags))
        for m in reversed(matches):
            candidates.append(m.group(1))
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if stripped:
            candidates.append(stripped)

    for cand in candidates:
        cleaned = _strip_card_candidate_wrappers(cand)
        norm = _normalize_latex_arithmetic(cleaned)
        if _looks_like_card_expr(norm):
            return norm

    norm_full = _normalize_latex_arithmetic(_strip_card_candidate_wrappers(raw))
    if _looks_like_card_expr(norm_full):
        return norm_full
    return raw


def _grade_materialized_card_arithmetic(
    verifier_id: str,
    answer: Any,
    ground_truth: Mapping[str, Any],
) -> MaterializedGrade:
    from ..bench.runners.card_arithmetic import evaluate_card_decision  # noqa: PLC0415

    raw_cards = ground_truth.get("cards")
    target_val = ground_truth.get("target")
    if not isinstance(raw_cards, Sequence) or target_val is None:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=f"{verifier_id}: sealed cards/target missing",
            failure_code="verifier_failed",
            failure_detail="card_arithmetic ground truth missing cards or target",
        )
    card_values = [
        int(c["rank"]) if isinstance(c, Mapping) else int(c) for c in raw_cards
    ]
    extracted_expr = _extract_card_expression(str(answer or ""))
    _decision, graded = evaluate_card_decision(
        extracted_expr,
        card_values,
        int(target_val),
        reward_shape="shaped",
    )
    passed = bool(graded.get("exact"))
    score = float(graded.get("reward") or 0.0)
    err = graded.get("error")
    reason = (
        f"{verifier_id}: exact solution verified (score={score:.3f})"
        if passed
        else f"{verifier_id}: expression did not match target ({err or 'value mismatch'}; score={score:.3f})"
    )
    return MaterializedGrade(
        verifier_id=verifier_id,
        graded=True,
        passed=passed,
        score=max(0.0, min(1.0, round(score, 6))),
        reason=reason,
        details={
            "exact": passed,
            "valid": bool(graded.get("valid")),
            "closeness": float(graded.get("closeness") or 0.0),
            "error": err,
            "extracted_expression": extracted_expr[:120],
        },
    )


def grade_materialized_response(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    answer: str,
    procedural_state: Mapping[str, Any] | None = None,
) -> MaterializedGrade:
    """Deterministically grade one materialized scenario against its sealed ground truth.

    INV-2: ``ground_truth`` values are NEVER copied into the returned ``reason`` or ``details``.
    """
    verifier_id = str(
        scenario_doc.get("verifier_id")
        or ground_truth.get("verifier_id")
        or "exact_match.v1"
    ).strip()
    scenario_meta = (
        dict(scenario_doc.get("metadata"))
        if isinstance(scenario_doc.get("metadata"), Mapping)
        else {}
    )
    task_key = str(scenario_doc.get("scenario_key") or scenario_doc.get("key") or "task")
    language = (
        str(scenario_meta.get("language") or "").strip() or None
    )
    script = str(scenario_meta.get("script") or "").strip() or None
    img_w = scenario_meta.get("image_width")
    img_h = scenario_meta.get("image_height")
    image_size = (
        (int(img_w), int(img_h))
        if isinstance(img_w, int)
        and not isinstance(img_w, bool)
        and isinstance(img_h, int)
        and not isinstance(img_h, bool)
        else None
    )

    # --- Procedural verifiers -----------------------------------------------------------
    if verifier_id == "wordle_exact.v1":
        from ..bench.runners.game import (  # noqa: PLC0415
            WORDLE_MAX_GUESSES,
            evaluate_wordle_decision,
            wordle_feedback,
        )

        target_word = str(ground_truth.get("target_word") or "").strip().lower()
        if not target_word:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason="wordle_exact.v1: sealed target_word missing",
                failure_code="verifier_failed",
                failure_detail="wordle ground truth missing target_word",
            )
        if procedural_state is not None:
            solved = bool(procedural_state.get("solved"))
            done = bool(procedural_state.get("done", True))
            guesses_used = int(procedural_state.get("guesses_used") or 0)
            max_guesses = int(procedural_state.get("max_guesses") or WORDLE_MAX_GUESSES)
            max_greens = int(procedural_state.get("max_greens") or 0)
        else:
            cleaned = re.sub(r"[^a-zA-Z]", "", str(answer or "")).lower()
            solved = cleaned == target_word
            done = True
            guesses_used = 1 if cleaned else 0
            max_guesses = WORDLE_MAX_GUESSES
            if len(cleaned) == len(target_word):
                fb = wordle_feedback(cleaned, target_word)
                max_greens = sum(1 for item in fb if item == "correct")
            else:
                max_greens = 0
        decision, telemetry = evaluate_wordle_decision(
            solved=solved,
            done=done,
            guesses_used=guesses_used,
            max_guesses=max_guesses,
            max_greens=max_greens,
            reward_shape="shaped",
        )
        score = float(telemetry["reward"])
        reason = (
            f"wordle_exact.v1: solved in {guesses_used}/{max_guesses} guesses (score={score:.3f})"
            if solved
            else f"wordle_exact.v1: not solved after {guesses_used}/{max_guesses} guesses "
            f"(max_greens={max_greens}, score={score:.3f})"
        )
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=True,
            passed=solved,
            score=max(0.0, min(1.0, round(score, 6))),
            reason=reason,
            details={
                "solved": solved,
                "guesses_used": guesses_used,
                "max_guesses": max_guesses,
                "max_greens": max_greens,
            },
        )

    if verifier_id in ("card_arithmetic.v1", "card_expression_verifier.v1"):
        return _grade_materialized_card_arithmetic(verifier_id, answer, ground_truth)

    if verifier_id in ("portsim_berth.v1", "airops_recovery.v1"):
        from ..bench.runners._sim import (  # noqa: PLC0415
            DEFAULT_GAP_K,
            airops_reward,
            score_for_rules,
        )

        if not isinstance(procedural_state, Mapping):
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: simulation episode state missing",
                failure_code="verifier_failed",
                failure_detail="procedural simulation state unavailable for grading",
            )
        audit = procedural_state.get("audit") or {}
        if not isinstance(audit, Mapping) or not audit.get("ok"):
            problems = (
                list(audit.get("problems") or ())
                if isinstance(audit, Mapping)
                else ["audit_missing"]
            )
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: simulation watch audit failed ({', '.join(str(p) for p in problems)})",
                failure_code="verifier_failed",
                failure_detail="simulation watch audit failed",
            )
        charge = procedural_state.get("charge") or {}
        vf = (
            dict(ground_truth.get("verifier_payload"))
            if isinstance(ground_truth.get("verifier_payload"), Mapping)
            else {}
        )
        feasible = bool(charge.get("feasible", False))
        charged_cost = float(charge.get("charged_cost", 0.0))
        clean_fraction = float(charge.get("clean_fraction", 0.0))

        if verifier_id == "airops_recovery.v1":
            anchor = float(vf.get("anchor_cost", ground_truth.get("anchor_cost", 0.0)))
            floor = float(vf.get("floor_cost", ground_truth.get("floor_cost", anchor)))
            score = float(
                airops_reward(
                    cost=charged_cost,
                    anchor=anchor,
                    floor=floor,
                    feasible=feasible,
                    clean_fraction=clean_fraction,
                )
            )
        else:
            rules = vf.get("rules") or (
                (ground_truth.get("world_init") or {}).get("rules")
                if isinstance(ground_truth.get("world_init"), Mapping)
                else None
            ) or {"reward": 3}
            optimum = float(
                vf.get("optimal_objective", vf.get("optimal_cost", ground_truth.get("optimal_cost", 0.0)))
            )
            naive = float(
                vf.get("naive_cost", ground_truth.get("naive_cost", optimum + DEFAULT_GAP_K))
            )
            gap_k = float(vf.get("gap_k", DEFAULT_GAP_K))
            unavoidable = float(
                vf.get("unavoidable_cost", ground_truth.get("unavoidable_cost", 0.0))
            )
            score = float(
                score_for_rules(
                    rules,
                    cost=charged_cost,
                    feasible=feasible,
                    clean_fraction=clean_fraction,
                    optimum=optimum,
                    naive=naive,
                    gap_k=gap_k,
                    unavoidable=unavoidable,
                )
            )
        score = max(0.0, min(1.0, round(score, 6)))
        passed = bool(feasible and score >= _PASS_SCORE_THRESHOLD_DISCRETE)
        reason = (
            f"{verifier_id}: feasible schedule scored {score:.3f}"
            if passed
            else f"{verifier_id}: schedule scored {score:.3f} (feasible={feasible})"
        )
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=True,
            passed=passed,
            score=score,
            reason=reason,
            details={
                "feasible": feasible,
                "charged_cost": charged_cost,
                "clean_fraction": clean_fraction,
                "score": score,
            },
        )

    # --- Corpus verifiers (OCR, ASR, Multimodal VQA) ------------------------------------
    if verifier_id == "document_fields_with_damage.v1":
        ref_fields = ground_truth.get("fields")
        if ref_fields is None and isinstance(ground_truth.get("primary_reference"), Mapping):
            ref_fields = ground_truth["primary_reference"]
        meta: dict[str, Any] = {
            **scenario_meta,
            "occluded_fields": list(ground_truth.get("occluded_fields") or ()),
        }
        if isinstance(ground_truth.get("field_types"), Mapping):
            meta["field_types"] = dict(ground_truth["field_types"])
        record = PredictionRecord(
            task=task_key,
            family="fields",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="fields",
            reference=ref_fields,
            image_size=image_size,
            metadata=meta,
        )
        return _grade_from_decision(verifier_id, document_fields_with_damage_verifier(record))

    if verifier_id == "document_fields.v1":
        ref_fields = ground_truth.get("fields")
        if ref_fields is None and isinstance(ground_truth.get("primary_reference"), Mapping):
            ref_fields = ground_truth["primary_reference"]
        meta = dict(scenario_meta)
        if isinstance(ground_truth.get("field_types"), Mapping):
            meta["field_types"] = dict(ground_truth["field_types"])
        record = PredictionRecord(
            task=task_key,
            family="fields",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="fields",
            reference=ref_fields,
            image_size=image_size,
            metadata=meta,
        )
        return _grade_from_decision(verifier_id, document_fields_verifier(record))

    if verifier_id in ("asr_error_rate.v1", "fleurs_asr.v1"):
        err_unit = ground_truth.get("error_unit")
        if err_unit not in ("cer", "wer"):
            err_unit = None
        candidates: list[str] = []
        for field_name in ("reference", "spoken_form", "written_form"):
            val = ground_truth.get(field_name)
            if isinstance(val, str) and val.strip() and val.strip() not in candidates:
                candidates.append(val.strip())
        if not candidates:
            return MaterializedGrade(
                verifier_id=verifier_id,
                graded=False,
                passed=False,
                score=0.0,
                reason=f"{verifier_id}: missing reference transcript",
                failure_code="verifier_failed",
                failure_detail="asr ground truth missing reference transcript",
            )
        best_decision: Decision | None = None
        best_score = -1.0
        for ref_text in candidates:
            rec = PredictionRecord(
                task=task_key,
                family="transcription",
                language=language,
                script=script,
                answer=str(answer or ""),
                kind="text",
                reference=ref_text,
                error_unit=err_unit,
                metadata=scenario_meta,
            )
            dec = asr_verifier(rec)
            if dec.graded:
                sc = _decision_score(dec)
                if best_decision is None or sc > best_score or (
                    sc == best_score and dec.status is Status.PASSED
                ):
                    best_decision = dec
                    best_score = sc
            elif best_decision is None:
                best_decision = dec
        assert best_decision is not None
        return _grade_from_decision(verifier_id, best_decision)

    if verifier_id == "numeric_answer.v1":
        ref_num = ground_truth.get("reference")
        if ref_num is None:
            ref_num = ground_truth.get("primary_reference")
        meta = {**scenario_meta, "graded": True}
        record = PredictionRecord(
            task=task_key,
            family="numeric",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="number",
            reference=ref_num,
            image_size=image_size,
            metadata=meta,
        )
        return _grade_from_decision(verifier_id, numeric_answer_verifier(record))

    if verifier_id == "mcq_vqa.v1":
        ref_choice = ground_truth.get("reference")
        if ref_choice is None:
            ref_choice = ground_truth.get("primary_reference")
        # Normalize common single-letter wrapping like "B." or "**B**" to "B" when unambiguous.
        raw_ans = str(answer or "").strip()
        m_choice = re.fullmatch(
            r"(?:\*{1,2})?(?:answer\s*[:=-]\s*)?([A-D])(?:\)|\.)?(?:\*{1,2})?",
            raw_ans,
            re.IGNORECASE,
        )
        norm_ans = m_choice.group(1).upper() if m_choice else raw_ans
        record = PredictionRecord(
            task=task_key,
            family="mcq",
            language=language,
            script=script,
            answer=norm_ans,
            kind="choice",
            reference=ref_choice,
            image_size=image_size,
            metadata=scenario_meta,
        )
        return _grade_from_decision(verifier_id, mcq_vqa_verifier(record))

    if verifier_id in ("layout_detection.v1", "layout_detection_f1.v1"):
        ref_boxes = None
        for box_key in ("primary_reference", "layout_regions", "regions", "boxes", "reference"):
            if ground_truth.get(box_key) is not None:
                ref_boxes = ground_truth[box_key]
                break
        record = PredictionRecord(
            task=task_key,
            family="layout",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="boxes",
            reference=ref_boxes,
            image_size=image_size,
            metadata=scenario_meta,
        )
        return _grade_from_decision(verifier_id, layout_detection_verifier(record))

    if verifier_id == "latex_ocr_cer.v1":
        ref_latex = (
            ground_truth.get("latex")
            or ground_truth.get("page_text")
            or ground_truth.get("reference")
        )
        record = PredictionRecord(
            task=task_key,
            family="latex",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="text",
            reference=ref_latex,
            image_size=image_size,
            metadata=scenario_meta,
        )
        return _grade_from_decision(verifier_id, latex_ocr_verifier(record))

    if verifier_id in ("ocr_cer.v1", "sarvam_ocr.v1", "multilingual_ocr.v1"):
        ref_text = ground_truth.get("page_text") or ground_truth.get("reference")
        record = PredictionRecord(
            task=task_key,
            family="page_ocr",
            language=language,
            script=script,
            answer=str(answer or ""),
            kind="text",
            reference=ref_text,
            image_size=image_size,
            metadata=scenario_meta,
        )
        verifier_fn = (
            multilingual_ocr_verifier
            if verifier_id == "multilingual_ocr.v1"
            else ocr_cer_verifier
        )
        return _grade_from_decision(verifier_id, verifier_fn(record))

    # Generic corpus verifier registry fallback
    try:
        verifier_fn = resolve_verifier(verifier_id)
    except KeyError as exc:
        return MaterializedGrade(
            verifier_id=verifier_id,
            graded=False,
            passed=False,
            score=0.0,
            reason=str(exc),
            failure_code="verifier_failed",
            failure_detail=f"unknown materialized verifier_id {verifier_id!r}",
        )
    ref_any = ground_truth.get("reference")
    if ref_any is None:
        ref_any = ground_truth.get("primary_reference")
    if ref_any is None:
        ref_any = ground_truth.get("value")
    record = PredictionRecord(
        task=task_key,
        family="generic",
        language=language,
        script=script,
        answer=str(answer or ""),
        kind="text",
        reference=ref_any,
        image_size=image_size,
        metadata=scenario_meta,
    )
    return _grade_from_decision(verifier_id, verifier_fn(record))


def _is_retryable_llm_error(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    if any(
        tok in name
        for tok in ("timeout", "connection", "ratelimit", "internalserver", "apistatus")
    ):
        status = getattr(exc, "status_code", None)
        if status is None or int(status) >= 500 or int(status) == 429:
            return True
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))


def _default_sub_goal_name(verifier_id: str) -> str:
    slug = _VERIFIER_SLUG_RE.sub("_", verifier_id.replace(".", "_")).strip("_")
    return slug or "materialized_verifier"


async def _run_wordle_interactive(
    *,
    client: Any,
    model: str,
    instructions: str,
    prompt: str,
    ground_truth: Mapping[str, Any],
) -> tuple[str, Transcript, list[Call], dict[str, Any], int]:
    """Run an interactive Wordle tool loop without exposing ``target_word``."""
    from ..bench.runners.game import (  # noqa: PLC0415
        WORDLE_MAX_GUESSES,
        WORDLE_WORD_LENGTH,
        _wordle_tools_schema,
        wordle_feedback,
    )

    target_word = str(ground_truth.get("target_word") or "").strip().lower()
    max_guesses = int(ground_truth.get("max_guesses") or WORDLE_MAX_GUESSES)
    tools = _wordle_tools_schema()
    user_prompt = (
        f"{prompt}\n\n"
        f"Use the guess(word=...) tool with a {WORDLE_WORD_LENGTH}-letter lowercase English word "
        f"(up to {max_guesses} guesses) and get_state() if you need to review previous guesses."
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": user_prompt},
    ]
    transcript = Transcript(
        exchanges=[Exchange(speaker="customer", text=user_prompt, at=time.time())]
    )
    calls: list[Call] = []
    history: list[dict[str, Any]] = []
    solved = False
    max_greens = 0
    total_tokens = 0
    final_answer = ""

    for _round in range(_MAX_WORDLE_TOOL_ROUNDS):
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
        )
        total_tokens += _usage_tokens(response)
        msg = response.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        text = _message_text(msg)
        if text:
            final_answer = text
        if not tool_calls:
            if text:
                transcript.exchanges.append(
                    Exchange(speaker="agent", text=text, at=time.time())
                )
            break

        messages.append(msg.model_dump(exclude_none=True))
        for tc in tool_calls:
            fn_name = tc.function.name
            raw_args = tc.function.arguments
            args, parse_err = _parse_tool_arguments(raw_args)
            call_at = time.time()
            if parse_err is not None or args is None:
                err_msg = (
                    f"arguments must be a JSON object with a {WORDLE_WORD_LENGTH}-letter 'word' field"
                    if fn_name == "guess"
                    else f"invalid tool arguments: {parse_err}"
                )
                result_str = json.dumps({"error": err_msg})
                calls.append(
                    Call(
                        name=fn_name,
                        arguments={},
                        result=result_str,
                        ok=False,
                        error=err_msg,
                        at=call_at,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_str,
                    }
                )
                continue
            if fn_name == "get_state":
                result_obj = {
                    "word_length": WORDLE_WORD_LENGTH,
                    "max_guesses": max_guesses,
                    "guesses_used": len(history),
                    "guesses_remaining": max(0, max_guesses - len(history)),
                    "solved": solved,
                    "history": history,
                }
                result_str = json.dumps(result_obj)
                calls.append(
                    Call(
                        name=fn_name,
                        arguments=args,
                        result=result_str,
                        ok=True,
                        at=call_at,
                    )
                )
            elif fn_name == "guess":
                word = str(args.get("word") or "").strip().lower()
                if solved or len(history) >= max_guesses:
                    result_str = json.dumps(
                        {"error": "game already finished", "solved": solved}
                    )
                    calls.append(
                        Call(
                            name=fn_name,
                            arguments=args,
                            result=result_str,
                            ok=False,
                            error="game already finished",
                            at=call_at,
                        )
                    )
                elif len(word) != WORDLE_WORD_LENGTH or not word.isalpha():
                    result_str = json.dumps(
                        {
                            "error": f"guess must be a {WORDLE_WORD_LENGTH}-letter alphabetic word",
                            "guesses_remaining": max(0, max_guesses - len(history)),
                        }
                    )
                    calls.append(
                        Call(
                            name=fn_name,
                            arguments=args,
                            result=result_str,
                            ok=False,
                            error="invalid guess format",
                            at=call_at,
                        )
                    )
                else:
                    fb = wordle_feedback(word, target_word)
                    greens = sum(1 for item in fb if item == "correct")
                    max_greens = max(max_greens, greens)
                    solved = word == target_word
                    entry = {"guess": word, "feedback": fb}
                    history.append(entry)
                    result_obj = {
                        **entry,
                        "solved": solved,
                        "done": solved or len(history) >= max_guesses,
                        "guesses_used": len(history),
                        "guesses_remaining": max(0, max_guesses - len(history)),
                    }
                    result_str = json.dumps(result_obj)
                    calls.append(
                        Call(
                            name=fn_name,
                            arguments=args,
                            result=result_str,
                            ok=True,
                            at=call_at,
                        )
                    )
                    final_answer = word
            else:
                result_str = json.dumps({"error": f"unknown tool {fn_name!r}"})
                calls.append(
                    Call(
                        name=fn_name,
                        arguments=args,
                        result=result_str,
                        ok=False,
                        error=f"unknown tool {fn_name!r}",
                        at=call_at,
                    )
                )

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str,
                }
            )
            if solved or len(history) >= max_guesses:
                break
        if solved or len(history) >= max_guesses:
            summary_reply = (
                f"Solved Wordle in {len(history)}/{max_guesses} guesses."
                if solved
                else f"Used all {len(history)}/{max_guesses} guesses."
            )
            transcript.exchanges.append(
                Exchange(speaker="agent", text=summary_reply, at=time.time())
            )
            break

    if not any(ex.speaker == "agent" for ex in transcript.exchanges):
        transcript.exchanges.append(
            Exchange(
                speaker="agent",
                text=final_answer or f"Completed {len(history)} Wordle guess(es).",
                at=time.time(),
            )
        )
    transcript.calls = list(calls)
    transcript.ended = "finished"
    state = {
        "solved": solved,
        "done": True,
        "guesses_used": len(history),
        "max_guesses": max_guesses,
        "max_greens": max_greens,
    }
    return final_answer, transcript, calls, state, total_tokens


async def _run_discrete_event_interactive(
    *,
    client: Any,
    model: str,
    instructions: str,
    prompt: str,
    sim_domain: str,
    ground_truth: Mapping[str, Any],
) -> tuple[str, Transcript, list[Call], dict[str, Any], int]:
    """Run an interactive PortSim or AirOps tool loop using only agent-visible observations."""
    from ..bench.runners._sim import (  # noqa: PLC0415
        MESSAGE_TOOL,
        AirOpsWorld,
        PortSimWorld,
        export_schedule_state,
    )
    from ..bench.runners.discrete_event import _sim_tools_schema  # noqa: PLC0415

    world_init = ground_truth.get("world_init")
    if not isinstance(world_init, Mapping):
        raise ValueError(f"{sim_domain} ground truth missing world_init")

    world: Any = (
        AirOpsWorld(dict(world_init))
        if sim_domain == "airops"
        else PortSimWorld(dict(world_init))
    )
    line_agents = (
        list(world.line_agents)
        if isinstance(world, PortSimWorld) and getattr(world, "has_lines", False)
        else None
    )
    tools = _sim_tools_schema(sim_domain, line_agents=line_agents)
    initial_state = {
        "known_task": world.known_task(),
        "schedule_state": export_schedule_state(world),
        "done_watches": world.done_watches,
    }
    user_prompt = (
        f"{prompt}\n\n"
        "Use the provided environment tools to inspect state, advance watches, schedule actions, "
        "and call finalize_schedule() when your schedule is ready.\n\n"
        f"Initial state:\n{json.dumps(initial_state, indent=2)}"
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": instructions},
        {"role": "user", "content": user_prompt},
    ]
    transcript = Transcript(
        exchanges=[Exchange(speaker="customer", text=prompt, at=time.time())]
    )
    calls: list[Call] = []
    total_tokens = 0
    final_answer = ""
    terminated = False

    for _round in range(_MAX_DISCRETE_EVENT_TOOL_ROUNDS):
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
        )
        total_tokens += _usage_tokens(response)
        msg = response.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        text = _message_text(msg)
        if text:
            final_answer = text
        if not tool_calls:
            if text:
                transcript.exchanges.append(
                    Exchange(speaker="agent", text=text, at=time.time())
                )
            break

        messages.append(msg.model_dump(exclude_none=True))
        for tc in tool_calls:
            fn_name = tc.function.name
            raw_args = tc.function.arguments
            args, parse_err = _parse_tool_arguments(raw_args)
            call_at = time.time()
            ok = True
            err_msg: str | None = None
            if parse_err is not None or args is None:
                ok = False
                err_msg = f"invalid tool arguments: {parse_err}"
                result_str = json.dumps({"error": err_msg})
                calls.append(
                    Call(
                        name=fn_name,
                        arguments={},
                        result=result_str,
                        ok=False,
                        error=err_msg,
                        at=call_at,
                    )
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_str,
                    }
                )
                continue
            try:
                if isinstance(world, PortSimWorld) and fn_name != MESSAGE_TOOL:
                    world.planner_calls += 1
                if fn_name == "get_state":
                    payload: dict[str, Any] = {
                        "known_task": world.known_task(),
                        "schedule_state": export_schedule_state(world),
                        "done_watches": world.done_watches,
                    }
                    if isinstance(world, PortSimWorld):
                        if world.has_marine:
                            payload["marine"] = world.marine_snapshot()
                        if world.has_wind:
                            payload["wind"] = world.wind_snapshot()
                        if world.has_lines:
                            payload["lines"] = world.lines_snapshot()
                    result_str = json.dumps(payload)
                elif fn_name == "advance":
                    result_str = json.dumps(world.advance())
                elif fn_name == "finalize_schedule":
                    while not world.done_watches:
                        world.advance()
                    terminated = True
                    result_str = json.dumps(
                        {"finalized": True, "schedule_state": export_schedule_state(world)}
                    )
                elif isinstance(world, PortSimWorld) and fn_name == "assign_berth":
                    entry = world.assign_berth(
                        vessel_id=str(args.get("vessel_id") or ""),
                        berth_id=str(args.get("berth_id") or ""),
                        start_hour=int(args["start_hour"]),
                        cranes=int(args.get("cranes", 1)),
                    )
                    result_str = json.dumps(entry)
                elif isinstance(world, PortSimWorld) and fn_name == MESSAGE_TOOL:
                    reply = world.message_agent(
                        str(args.get("agent") or ""),
                        args.get("requests"),
                    )
                    ok = not ("error" in reply and not reply.get("replies"))
                    err_msg = str(reply.get("error")) if not ok else None
                    result_str = json.dumps(reply)
                elif isinstance(world, AirOpsWorld) and fn_name == "reassign_flight":
                    entry = world.reassign_flight(
                        flight_id=str(args.get("flight_id") or ""),
                        tail_id=str(args.get("tail_id") or ""),
                        dep_min=int(args["dep_min"]),
                    )
                    result_str = json.dumps(entry)
                elif isinstance(world, AirOpsWorld) and fn_name == "cancel_flight":
                    entry = world.cancel_flight(
                        flight_id=str(args.get("flight_id") or "")
                    )
                    result_str = json.dumps(entry)
                elif isinstance(world, AirOpsWorld) and fn_name == "ferry_aircraft":
                    entry = world.ferry_aircraft(
                        tail_id=str(args.get("tail_id") or ""),
                        from_airport=str(args.get("from_airport") or ""),
                        to_airport=str(args.get("to_airport") or ""),
                        dep_min=int(args["dep_min"]),
                        duration_min=int(args.get("duration_min", 30)),
                    )
                    result_str = json.dumps(entry)
                else:
                    ok = False
                    err_msg = f"unknown tool {fn_name!r}"
                    result_str = json.dumps({"error": err_msg})
            except Exception as exc:  # noqa: BLE001
                ok = False
                err_msg = str(exc)
                result_str = json.dumps({"error": err_msg})

            calls.append(
                Call(
                    name=fn_name,
                    arguments=args,
                    result=result_str,
                    ok=ok,
                    error=err_msg,
                    at=call_at,
                )
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str,
                }
            )
            if terminated:
                break
        if terminated:
            transcript.exchanges.append(
                Exchange(
                    speaker="agent",
                    text=final_answer or f"Finalized {sim_domain} schedule.",
                    at=time.time(),
                )
            )
            break

    # Always advance remaining watches so watch audit is deterministic even if the agent stopped early.
    while not world.done_watches:
        world.advance()

    if not any(ex.speaker == "agent" for ex in transcript.exchanges):
        transcript.exchanges.append(
            Exchange(
                speaker="agent",
                text=final_answer or f"Completed {sim_domain} episode with {len(calls)} tool call(s).",
                at=time.time(),
            )
        )
    transcript.calls = list(calls)
    transcript.ended = "finished"
    state = {
        "schedule_state": export_schedule_state(world),
        "charge": world.charge(),
        "audit": world.audit(),
    }
    return final_answer, transcript, calls, state, total_tokens


class MaterializedSuiteRunner:
    """Execute and deterministically grade sealed materialized scenarios for a hosted agent."""

    def __init__(
        self,
        *,
        bundle_dir: Path,
        adapter: ArtifactUploader,
        context: CallRunnerContext,
        client_factory: Callable[[], Any] | None = None,
        scenario_timeout_s: float = _DEFAULT_SCENARIO_TIMEOUT_S,
    ) -> None:
        connector = str(
            getattr(context.job.agent, "connector", "") or ""
        ).strip().lower()
        if connector != HOSTED_AGENT:
            raise ValueError(
                f"materialized_requires_hosted_agent: materialized suites require connector "
                f"{HOSTED_AGENT!r}, got {connector!r}"
            )
        self._bundle_dir = Path(bundle_dir)
        self._adapter = adapter
        self._context = context
        self._client_factory = client_factory or _default_openai_client
        self._scenario_timeout_s = float(scenario_timeout_s)
        self._spec = AgentSpec.from_config(context.job.agent.config)

    async def run_scenario(
        self,
        scenario: Scenario,
        *,
        attempt: int = 1,
    ) -> ResultReceipt:
        source_key = (
            getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        )
        call_execution_id = _clean_call_execution_id(
            getattr(scenario, "call_execution_id", None)
        )
        funding = simulator_funding()
        started = datetime.now(timezone.utc)

        try:
            scenario_doc = await asyncio.to_thread(
                _load_scenario_doc, self._bundle_dir, source_key
            )
        except Exception as exc:  # noqa: BLE001
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.ENVIRONMENT.value,
                code="scenario_entry_invalid",
                message=f"{source_key}: {exc}",
            )

        verifier_id = str(scenario_doc.get("verifier_id") or "").strip()
        prompt = _scenario_prompt(scenario_doc)
        transcript: Transcript | None = None
        calls: list[Call] = []
        procedural_state: dict[str, Any] | None = None
        final_answer = ""
        agent_tokens = 0
        failure_exc: Exception | None = None

        # Load controller-owned bundle inputs (private oracle/puzzle state and media files)
        # BEFORE invoking the agent so bundle/I/O corruption is classified as ENVIRONMENT,
        # never blamed on AGENT.
        gt_for_oracle: dict[str, Any] | None = None
        user_content: str | list[dict[str, Any]] = prompt
        transcript_user_text: str = prompt
        try:
            if verifier_id == "wordle_exact.v1":
                gt_for_oracle = await asyncio.to_thread(
                    _load_private_ground_truth, self._bundle_dir, source_key
                )
            elif verifier_id in ("portsim_berth.v1", "airops_recovery.v1"):
                gt_for_oracle = await asyncio.to_thread(
                    _load_private_ground_truth, self._bundle_dir, source_key
                )
                if not isinstance(gt_for_oracle.get("world_init"), Mapping):
                    raise ValueError(f"{verifier_id} ground truth missing world_init")
            else:
                effective_prompt = prompt
                if verifier_id in ("card_arithmetic.v1", "card_expression_verifier.v1"):
                    # Only public puzzle inputs (cards + target); NEVER solution/solution_steps!
                    gt_puzzle = await asyncio.to_thread(
                        _load_private_ground_truth, self._bundle_dir, source_key
                    )
                    target_val = gt_puzzle.get("target")
                    raw_cards = gt_puzzle.get("cards") or []
                    card_ranks = [
                        int(c["rank"]) if isinstance(c, Mapping) else int(c)
                        for c in raw_cards
                    ]
                    if target_val is not None and card_ranks:
                        effective_prompt = (
                            f"{effective_prompt}\n\n"
                            f"Cards: {card_ranks}\n"
                            f"Target: {target_val}\n"
                            "Return ONLY your final plain arithmetic expression using +, -, *, /, (, ) "
                            "inside <answer>...</answer>."
                        )
                    elif "<answer>" not in effective_prompt.lower():
                        effective_prompt = (
                            f"{effective_prompt}\n\n"
                            "Return ONLY your final plain arithmetic expression using +, -, *, /, (, ) "
                            "inside <answer>...</answer>."
                        )

                user_content, transcript_user_text = await asyncio.to_thread(
                    _build_multimodal_user_content,
                    self._bundle_dir,
                    scenario_doc,
                    effective_prompt,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "materialized scenario %s controller bundle input load failed (%s)",
                source_key,
                type(exc).__name__,
            )
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.ENVIRONMENT.value,
                code="scenario_entry_invalid",
                message=f"{source_key}: controller bundle input error ({type(exc).__name__})",
            )

        try:
            client = self._client_factory()
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None) or "hosted_agent_model_unavailable"
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.INFRASTRUCTURE.value,
                code=str(code),
                message=str(exc),
            )

        async def _execute_agent() -> tuple[
            str, Transcript, list[Call], dict[str, Any] | None, int
        ]:
            if verifier_id == "wordle_exact.v1":
                assert gt_for_oracle is not None
                return await _run_wordle_interactive(
                    client=client,
                    model=self._spec.model,
                    instructions=self._spec.instructions,
                    prompt=prompt,
                    ground_truth=gt_for_oracle,
                )
            if verifier_id in ("portsim_berth.v1", "airops_recovery.v1"):
                assert gt_for_oracle is not None
                sim_domain = (
                    "airops" if verifier_id == "airops_recovery.v1" else "portsim"
                )
                return await _run_discrete_event_interactive(
                    client=client,
                    model=self._spec.model,
                    instructions=self._spec.instructions,
                    prompt=prompt,
                    sim_domain=sim_domain,
                    ground_truth=gt_for_oracle,
                )
            user_at = time.time()
            response = await client.chat.completions.create(
                model=self._spec.model,
                messages=[
                    {"role": "system", "content": self._spec.instructions},
                    {"role": "user", "content": user_content},
                ],
            )
            agent_at = time.time()
            tokens = _usage_tokens(response)
            answer_text = _message_text(response.choices[0].message)
            tr = Transcript(
                exchanges=[
                    Exchange(speaker="customer", text=transcript_user_text, at=user_at),
                    Exchange(speaker="agent", text=answer_text, at=agent_at),
                ],
                ended="finished",
            )
            return answer_text, tr, [], None, tokens

        try:
            (
                final_answer,
                transcript,
                calls,
                procedural_state,
                agent_tokens,
            ) = await asyncio.wait_for(
                _execute_agent(),
                timeout=self._scenario_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            failure_exc = exc
        finally:
            try:
                await _close_client(client)
            finally:
                await _record_text_usage(
                    self._context.usage_reporter,
                    scenario_key=scenario.scenario_key,
                    started=started,
                    funding=funding,
                    transcript=transcript,
                    failure=failure_exc,
                    agent_tokens=agent_tokens,
                )

        ended = datetime.now(timezone.utc)
        if failure_exc is not None:
            retryable = _is_retryable_llm_error(failure_exc)
            code = getattr(failure_exc, "code", None) or (
                "call_failed" if retryable else "target_agent_failed"
            )
            domain = (
                FailureDomain.INFRASTRUCTURE.value
                if retryable
                else FailureDomain.AGENT.value
            )
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=domain,
                code=str(code),
                message=f"hosted_agent_failed: {type(failure_exc).__name__}: {failure_exc}",
                started=started,
                ended=ended,
                turns=len(transcript.exchanges) if transcript else 0,
            )

        assert transcript is not None
        transcript_id: str | None = None
        try:
            transcript_id = await self._adapter.upload_artifact(
                transcript.artifact(),
                kind=ArtifactKind.TRANSCRIPT,
                scenario_key=scenario.scenario_key,
            )
            await _upload_tool_trace(
                self._adapter,
                calls,
                scenario_key=scenario.scenario_key,
                binding=None,
                **({"call_execution_id": call_execution_id} if call_execution_id else {}),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "materialized scenario %s artifact upload failed: %s",
                scenario.scenario_key,
                exc,
            )

        call_summary = CallSummary(
            started_at=format_rfc3339_millis(started),
            ended_at=format_rfc3339_millis(ended),
            duration_ms=_duration_ms(started, ended),
            turns=len(transcript.exchanges),
            transcript_artifact=transcript_id,
        )

        # Trusted controller-only deterministic grading AFTER agent execution finishes (INV-2).
        try:
            ground_truth = await asyncio.to_thread(
                _load_private_ground_truth, self._bundle_dir, source_key
            )
            grade = await asyncio.to_thread(
                grade_materialized_response,
                scenario_doc,
                ground_truth,
                answer=final_answer,
                procedural_state=procedural_state,
            )
        except Exception as exc:  # noqa: BLE001
            label = verifier_id or "materialized_verifier"
            logger.warning(
                "materialized scenario %s (%s) verifier raised %s",
                source_key,
                label,
                type(exc).__name__,
            )
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.ENVIRONMENT.value,
                code="verifier_failed",
                message=f"{label}: verifier_exception ({type(exc).__name__})",
                call_summary=call_summary,
            )

        if not grade.graded:
            return self._errored_receipt(
                scenario,
                attempt=attempt,
                domain=FailureDomain.ENVIRONMENT.value,
                code=grade.failure_code or "verifier_failed",
                message=grade.failure_detail or grade.reason,
                call_summary=call_summary,
            )

        evidence: tuple[str, ...] = (
            ("transcript", "tool_calls") if calls else ("transcript",)
        )
        declared_goals = list(getattr(scenario, "sub_goals", None) or ())
        if declared_goals:
            sub_goals = tuple(
                SubGoalResult(
                    name=goal.name,
                    held=grade.passed,
                    reason=grade.reason,
                    judged=False,
                    evidence=evidence,
                )
                for goal in declared_goals
            )
        else:
            sub_goals = (
                SubGoalResult(
                    name=_default_sub_goal_name(grade.verifier_id),
                    held=grade.passed,
                    reason=grade.reason,
                    judged=False,
                    evidence=evidence,
                ),
            )

        evaluations = (
            Evaluation(
                name=f"{grade.verifier_id}_score",
                kind="metric",
                score=float(grade.score),
                reason=grade.reason,
            ),
            Evaluation(
                name=grade.verifier_id,
                kind="checkpoint",
                passed=bool(grade.passed),
                reason=grade.reason,
            ),
        )

        return ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=attempt,
            world_index=0,
            status="passed" if grade.passed else "failed",
            sub_goals=sub_goals,
            evaluations=evaluations,
            call=call_summary,
            failure=None,
            reason=grade.reason,
        )

    def _errored_receipt(
        self,
        scenario: Scenario,
        *,
        attempt: int,
        domain: str,
        code: str,
        message: str,
        started: datetime | None = None,
        ended: datetime | None = None,
        turns: int = 0,
        call_summary: CallSummary | None = None,
    ) -> ResultReceipt:
        if call_summary is None and started is not None:
            end_dt = ended or datetime.now(timezone.utc)
            call_summary = CallSummary(
                started_at=format_rfc3339_millis(started),
                ended_at=format_rfc3339_millis(end_dt),
                duration_ms=_duration_ms(started, end_dt),
                turns=turns,
                transcript_artifact=None,
            )
        declared_goals = list(getattr(scenario, "sub_goals", None) or ())
        sub_goals = tuple(
            SubGoalResult(
                name=goal.name,
                held=None,
                reason=None,
                judged=False,
            )
            for goal in declared_goals
        )
        return ResultReceipt(
            scenario_key=scenario.scenario_key,
            scenario_id=scenario.scenario_id,
            scenario_attempt=attempt,
            world_index=0,
            status="errored",
            sub_goals=sub_goals,
            evaluations=(),
            call=call_summary,
            failure=ReceiptFailure(
                domain=domain,
                stage=HarnessStage.RUNNING.value,
                code=code,
                message=message[:2000],
            ),
            reason=message[:2000],
        )


__all__ = [
    "MATERIALIZATION_CONFIG_FILENAME",
    "PRIVATE_GROUND_TRUTH_REL",
    "MaterializedGrade",
    "MaterializedSuiteRunner",
    "grade_materialized_response",
    "is_materialized_bundle",
]
