"""Shared multimodal vision LLM chat transport for visual rubric & WebJudge.

Single vision HTTP transport used by both ``evaluate_visual_rubric`` and ``WebJudge``.
Routes through the AgentCC gateway when configured (``AGENTCC_API_KEY`` / ``AGENTCC_BASE_URL``),
falling back to OpenAI-compatible env vars (``OPENAI_API_KEY`` / ``OPENAI_BASE_URL``).
Never fabricates a verdict: missing credentials, transport errors, or non-JSON responses
return ``Unmeasured(reason=...)`` cleanly.
"""

from __future__ import annotations

import inspect
import json
import os
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

NO_API_KEY_REASON = "visual VLM evaluator unavailable (no API key configured)"


@dataclass(frozen=True)
class Unmeasured:
    """Returned when a vision grading call cannot be measured (e.g. missing key/transport)."""

    reason: str


def resolve_vision_model(model: str | None = None) -> str:
    """Resolve the model name for vision grading calls."""
    return (
        (model or "").strip()
        or os.environ.get("ALK_VISUAL_JUDGE_MODEL", "").strip()
        or os.environ.get("ALK_HARNESS_MODEL", "").strip()
        or "gpt-4o-mini"
    )


def _invoke_evaluator(
    evaluator: Any,
    messages: list[dict[str, Any]],
    model: str,
) -> Any:
    """Call an injected test/offline evaluator accepting ``(messages, model)`` or ``(messages,)``."""
    try:
        sig = inspect.signature(evaluator)
    except (TypeError, ValueError):
        return evaluator(messages, model)
    params = list(sig.parameters.values())
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    positional = [
        p
        for p in params
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    kw_names = {
        p.name
        for p in params
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    if "model" in kw_names or has_varkw:
        return evaluator(messages, model=model)
    if has_varargs or len(positional) >= 2:
        return evaluator(messages, model)
    return evaluator(messages)


def _parse_json_object(raw: Any, *, source: str) -> dict[str, Any] | Unmeasured:
    if isinstance(raw, Unmeasured):
        return raw
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return Unmeasured(reason=f"{source} returned empty content")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return Unmeasured(reason=f"{source} returned invalid JSON: {exc}")
        if not isinstance(parsed, Mapping):
            return Unmeasured(
                reason=f"{source} returned non-object JSON ({type(parsed).__name__})"
            )
        return dict(parsed)
    return Unmeasured(
        reason=f"{source} returned unexpected type ({type(raw).__name__})"
    )


def vision_chat(
    messages: list[dict[str, Any]],
    *,
    model: str = "",
    evaluator: Any = None,
    timeout: float = 30.0,
) -> dict[str, Any] | Unmeasured:
    """Execute one multimodal (or JSON text) vision chat completion.

    Accepts an injectable ``evaluator`` callable for deterministic offline tests.
    Otherwise sends a JSON-mode ``/chat/completions`` POST via AgentCC gateway or
    ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL``. Any configuration, transport, or JSON
    parsing failure returns ``Unmeasured(reason=...)`` rather than fabricating a verdict.
    """
    chosen = resolve_vision_model(model)

    if callable(evaluator):
        try:
            raw = _invoke_evaluator(evaluator, messages, chosen)
        except Exception as exc:  # noqa: BLE001
            return Unmeasured(
                reason=f"visual VLM evaluator failed: {type(exc).__name__}: {exc}"
            )
        return _parse_json_object(raw, source="visual VLM evaluator")

    from fi import agentcc

    gw = agentcc.gateway()
    if gw is not None:
        api_key = gw.api_key
        base_url = (
            gw.base_url if gw.base_url.endswith("/v1") else gw.openai_base_url
        ).rstrip("/")
    else:
        api_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
        if not api_key:
            return Unmeasured(reason=NO_API_KEY_REASON)
        base_url = (
            (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1")
            .strip()
            .rstrip("/")
        )

    if not base_url.startswith(("http://", "https://")):
        return Unmeasured(
            reason=f"visual VLM endpoint has unsupported URL scheme: {base_url!r}"
        )

    payload = {
        "model": chosen,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured LLM API endpoint
            raw_body = resp.read().decode("utf-8")
        data = json.loads(raw_body)
    except Exception as exc:  # noqa: BLE001
        return Unmeasured(
            reason=f"visual VLM evaluation failed: {type(exc).__name__}: {exc}"
        )

    if not isinstance(data, Mapping):
        return Unmeasured(reason="visual VLM response payload is not a JSON object")
    choices = data.get("choices")
    if (
        not isinstance(choices, list)
        or not choices
        or not isinstance(choices[0], Mapping)
    ):
        return Unmeasured(reason="visual VLM response missing choices")
    message = choices[0].get("message")
    if not isinstance(message, Mapping):
        return Unmeasured(reason="visual VLM response missing assistant message")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        return Unmeasured(reason="visual VLM returned empty message content")
    return _parse_json_object(content, source="visual VLM")
