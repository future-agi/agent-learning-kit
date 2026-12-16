"""Shared LLM/VLM judge HTTP transport helper (stdlib-only, offline-testable).

Provides one credential seam (RW-6: ``JUDGE_API_KEY``), retry/backoff/stream/cut-off
policy, and ``JudgeUnavailable`` error propagation shared by the FineProof 0-7 rubric
judge, Watercolour ``HttpVlmJudge``, and multilingual ``descriptive_vqa`` judge.

Invariants:
- INV-1: Transport, credential, configuration, or incomplete-reply failures raise
  ``JudgeUnavailable`` and NEVER silently return a 0 score.
- Zero third-party HTTP dependencies: uses Python stdlib ``urllib.request`` only, with
  a pluggable ``transport`` callable so unit tests run 100% offline.

Portions adapted from FineEnvs 08-math-environments/fineproof (Apache-2.0).
"""

from __future__ import annotations

import http.client
import io
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

PROVIDERS: Mapping[str, str | None] = {
    "hf": "https://router.huggingface.co/v1",
    "openai": "https://api.openai.com/v1",
    "vllm": None,  # JUDGE_BASE_URL is required
    "anthropic": "https://api.anthropic.com/v1",
}

DEFAULT_TIMEOUT_SECONDS = 900.0
DEFAULT_RETRIES = 6
RETRY_CAP_SECONDS = 300.0
DEFAULT_BACKOFF_BASE_SECONDS = 15.0
MAX_CUT_OFF = 2

CUT_OFF_FINISH_REASONS: tuple[str, ...] = ("length", "max_tokens")
NO_ANSWER_FINISH_REASONS: tuple[str, ...] = ("content_filter", "refusal")
NON_RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({400, 401, 403, 404})

# Callable transport signature for offline testing / custom adapters:
#   transport(url, headers, body, timeout_seconds) -> parsed JSON dict or raw bytes (JSON or SSE)
JudgeTransport = Callable[
    [str, Mapping[str, str], Mapping[str, Any], float],
    Mapping[str, Any] | bytes,
]


class JudgeUnavailable(Exception):
    """Raised when no complete judge verdict could be obtained (INV-1: never a silent 0).

    ``partial`` carries any samples graded prior to failure for operator diagnostics,
    never to be averaged into a reward.
    """

    def __init__(self, message: str, *, partial: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.partial: dict[str, Any] = dict(partial) if partial is not None else {}


class IncompleteReply(Exception):
    """A reply that is not a complete verdict (error body, empty, cut-off, truncated stream)."""

    def __init__(self, message: str, *, cut_off: bool = False) -> None:
        super().__init__(message)
        self.cut_off = cut_off


def parse_positive_int_setting(
    name: str,
    default: int,
    env: Mapping[str, str] | None = None,
) -> int:
    """Parse a positive integer (>= 1) environment setting; invalid values raise JudgeUnavailable."""
    source = os.environ if env is None else env
    raw = (source.get(name) or "").strip() or str(default)
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise JudgeUnavailable(f"{name} must be a whole number >= 1, got {raw[:40]!r}")
    return value


def streams_enabled(provider: str, env: Mapping[str, str] | None = None) -> bool:
    """Whether SSE streaming is enabled for chat-completions requests.

    Defaults to on for ``hf`` (the HF router times out long non-streamed judge replies)
    and off for other providers unless ``JUDGE_STREAM`` is set.
    """
    source = os.environ if env is None else env
    default = "1" if provider.lower() == "hf" else "0"
    return (source.get("JUDGE_STREAM") or default).strip().lower() in ("1", "true", "yes")


def retry_delay(
    attempt: int,
    retry_after: str | None = None,
    *,
    base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    cap_seconds: float = RETRY_CAP_SECONDS,
) -> float:
    """Seconds to wait before retry ``attempt`` (0-indexed), honoring numeric Retry-After."""
    try:
        if retry_after is not None:
            return min(cap_seconds, max(0.0, float(retry_after)))
    except ValueError:
        pass  # HTTP-date Retry-After: fall back to exponential backoff
    return min(cap_seconds, base_seconds * (2**attempt))


@dataclass(frozen=True)
class JudgeClientConfig:
    """Resolved judge transport configuration."""

    provider: str = "hf"
    api_key: str | None = field(default=None, repr=False)
    models: tuple[str, ...] = ()
    base_url: str | None = None
    max_tokens: int = 32768
    reasoning_effort: str | None = "medium"
    temperature: float | None = 1.0
    extra_body: Mapping[str, Any] = field(default_factory=dict)
    stream: bool | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    retries: int = DEFAULT_RETRIES
    retry_cap_seconds: float = RETRY_CAP_SECONDS
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS
    max_cut_off: int = MAX_CUT_OFF
    user_agent: str = "futureagi-alk-judge/1.0"

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        default_models: Sequence[str] = (),
        default_max_tokens: int = 32768,
        default_reasoning_effort: str | None = "medium",
        default_temperature: float | None = 1.0,
        allow_hf_token_fallback: bool = False,
        user_agent: str = "futureagi-alk-judge/1.0",
    ) -> JudgeClientConfig:
        """Build a validated config from environment variables (RW-6 ``JUDGE_API_KEY`` seam)."""
        source = os.environ if env is None else env
        provider = (source.get("JUDGE_PROVIDER") or "hf").strip().lower()
        if provider not in PROVIDERS:
            raise JudgeUnavailable(
                f"unknown JUDGE_PROVIDER {provider!r}; use one of {sorted(PROVIDERS)}"
            )

        key = (source.get("JUDGE_API_KEY") or "").strip() or None
        if not key and allow_hf_token_fallback and provider == "hf":
            key = (source.get("HF_TOKEN") or "").strip() or None
        if not key:
            raise JudgeUnavailable("no JUDGE_API_KEY in the verifier's environment")

        base_url = (source.get("JUDGE_BASE_URL") or "").strip() or PROVIDERS[provider]
        if not base_url:
            raise JudgeUnavailable(f"JUDGE_PROVIDER={provider} needs JUDGE_BASE_URL")

        raw_models = (source.get("JUDGE_MODEL") or "").strip()
        if raw_models:
            models = tuple(m.strip() for m in raw_models.split(",") if m.strip())
        else:
            models = tuple(m.strip() for m in default_models if m.strip())
        if not models:
            raise JudgeUnavailable("no JUDGE_MODEL configured")

        max_tokens = parse_positive_int_setting("JUDGE_MAX_TOKENS", default_max_tokens, source)

        if "JUDGE_REASONING_EFFORT" in source:
            effort_raw = source.get("JUDGE_REASONING_EFFORT") or ""
            reasoning_effort: str | None = effort_raw.strip() or None
        else:
            reasoning_effort = default_reasoning_effort

        raw_extra = (source.get("JUDGE_EXTRA_BODY") or "").strip()
        if raw_extra:
            try:
                parsed_extra = json.loads(raw_extra)
            except json.JSONDecodeError as exc:
                raise JudgeUnavailable(f"JUDGE_EXTRA_BODY is not valid JSON: {exc}") from exc
            if not isinstance(parsed_extra, Mapping):
                raise JudgeUnavailable("JUDGE_EXTRA_BODY must decode to a JSON object")
            extra_body: dict[str, Any] = dict(parsed_extra)
        else:
            extra_body = {}

        return cls(
            provider=provider,
            api_key=key,
            models=models,
            base_url=base_url,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            temperature=default_temperature,
            extra_body=extra_body,
            stream=streams_enabled(provider, source),
            user_agent=user_agent,
        )


def build_judge_request(
    messages: Sequence[Mapping[str, Any]],
    config: JudgeClientConfig,
    *,
    model: str | None = None,
    system: str | None = None,
    response_format: Mapping[str, Any] | None = None,
    seed: int | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Construct ``(url, headers, body)`` for the configured provider."""
    provider = config.provider.lower()
    if provider not in PROVIDERS:
        raise JudgeUnavailable(
            f"unknown JUDGE_PROVIDER {provider!r}; use one of {sorted(PROVIDERS)}"
        )
    if not config.api_key:
        raise JudgeUnavailable("no JUDGE_API_KEY in the verifier's environment")
    base = (config.base_url or PROVIDERS[provider] or "").strip()
    if not base:
        raise JudgeUnavailable(f"JUDGE_PROVIDER={provider} needs JUDGE_BASE_URL")
    if config.max_tokens < 1:
        raise JudgeUnavailable(
            f"JUDGE_MAX_TOKENS must be a whole number >= 1, got {config.max_tokens!r}"
        )

    chosen_model = model or (config.models[0] if config.models else "")
    if not chosen_model:
        raise JudgeUnavailable("no JUDGE_MODEL configured")

    msg_list = [dict(m) for m in messages]
    if provider == "anthropic":
        url = base.rstrip("/") + "/messages"
        headers: dict[str, str] = {
            "x-api-key": config.api_key,
            "anthropic-version": "2023-06-01",
        }
        body: dict[str, Any] = {
            "model": chosen_model,
            "messages": msg_list,
            "max_tokens": config.max_tokens,
        }
        if system:
            body["system"] = system
        if config.temperature is not None and not config.extra_body.get("thinking"):
            body["temperature"] = config.temperature
    else:
        url = base.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {config.api_key}"}
        full_messages = (
            [{"role": "system", "content": system}, *msg_list] if system else msg_list
        )
        body = {"model": chosen_model, "messages": full_messages}
        if provider == "openai":
            body["max_completion_tokens"] = config.max_tokens
            # OpenAI reasoning models accept only their default temperature when reasoning_effort is set.
            if config.temperature is not None and not config.reasoning_effort:
                body["temperature"] = config.temperature
        else:
            body["max_tokens"] = config.max_tokens
            if config.temperature is not None:
                body["temperature"] = config.temperature
        if config.reasoning_effort:
            body["reasoning_effort"] = config.reasoning_effort
        if response_format is not None:
            body["response_format"] = dict(response_format)
        if seed is not None:
            body["seed"] = seed

    headers = {
        **headers,
        "Content-Type": "application/json",
        "User-Agent": config.user_agent,
    }
    body = {**body, **dict(config.extra_body)}
    return url, headers, body


def extract_judge_reply(out: Any) -> tuple[str, str | None]:
    """Extract ``(final_answer_text, finish_reason)`` from a provider response.

    Reasoning/thinking blocks never count toward the verdict text. Raises
    ``IncompleteReply`` on error payloads, empty content, refusals, or token-limit cut-offs.
    """
    if not isinstance(out, Mapping):
        raise IncompleteReply(f"reply is not a JSON object: {type(out).__name__}")
    if out.get("error") or out.get("type") == "error" or out.get("object") == "error":
        raise IncompleteReply(f"error body: {json.dumps(out.get('error') or out)[:300]}")

    if "choices" in out:
        raw_choices = out.get("choices")
        if raw_choices is None:
            choices: Sequence[Any] = ()
        elif isinstance(raw_choices, Sequence) and not isinstance(
            raw_choices, (str, bytes, bytearray)
        ):
            choices = raw_choices
        else:
            raise IncompleteReply("reply choices field is not a list")
        choice = choices[0] if choices else None
        if not isinstance(choice, Mapping):
            raise IncompleteReply("reply has no choices")
        finish = choice.get("finish_reason")
        message = choice.get("message") or {}
        content = message.get("content") if isinstance(message, Mapping) else None
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, Mapping) and part.get("type") == "text"
            )
    elif isinstance(out.get("content"), list):
        finish = out.get("stop_reason")
        content = "".join(
            str(block.get("text") or "")
            for block in out["content"]
            if isinstance(block, Mapping) and block.get("type") == "text"
        )
    else:
        raise IncompleteReply(
            f"reply has neither choices nor content (keys: {sorted(out)[:8]})"
        )

    if finish in CUT_OFF_FINISH_REASONS:
        raise IncompleteReply(
            f"reply cut off at the token limit (finish_reason={finish})",
            cut_off=True,
        )
    if finish in NO_ANSWER_FINISH_REASONS:
        raise IncompleteReply(f"no answer (finish_reason={finish})")
    if not isinstance(content, str) or not content.strip():
        raise IncompleteReply(f"empty reply (finish_reason={finish})")
    return content, str(finish) if finish is not None else None


def read_sse_stream(lines: Iterable[bytes | str]) -> dict[str, Any]:
    """Assemble an OpenAI-compatible SSE stream into the non-streamed chat-completions shape.

    Ignores ``delta.reasoning_content`` so reasoning never counts as the verdict.
    Raises ``IncompleteReply`` on error events or streams that terminate before ``[DONE]``.
    """
    parts: list[str] = []
    usage: dict[str, Any] = {}
    finish: str | None = None
    done = False
    for raw in lines:
        line = (
            raw.decode("utf-8", errors="replace").strip()
            if isinstance(raw, (bytes, bytearray))
            else str(raw).strip()
        )
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
            break
        chunk = json.loads(data)
        if not isinstance(chunk, Mapping):
            raise IncompleteReply("stream event is not a JSON object")
        if chunk.get("error"):
            raise IncompleteReply(f"stream error: {json.dumps(chunk['error'])[:300]}")
        chunk_usage = chunk.get("usage")
        if isinstance(chunk_usage, Mapping) and chunk_usage:
            usage = dict(chunk_usage)
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, Mapping):
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta, Mapping):
                parts.append(str(delta.get("content") or ""))
            if choice.get("finish_reason"):
                finish = str(choice["finish_reason"])
    if not done:
        raise IncompleteReply("stream ended before [DONE]")
    return {
        "choices": [{"message": {"content": "".join(parts)}, "finish_reason": finish}],
        "usage": usage,
    }


def _default_urlopen_transport(
    url: str,
    headers: Mapping[str, str],
    body: Mapping[str, Any],
    timeout_seconds: float,
) -> Mapping[str, Any] | bytes:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers=dict(headers),
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        if "stream" in body:
            return read_sse_stream(resp)
        return json.load(resp)


def call_judge_api(
    messages: Sequence[Mapping[str, Any]],
    config: JudgeClientConfig,
    *,
    models: Sequence[str] | None = None,
    system: str | None = None,
    response_format: Mapping[str, Any] | None = None,
    seed: int | None = None,
    transport: JudgeTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Send a judge request with multi-model failover, retry/backoff, and cut-off limits.

    Returns the validated response dict annotated with ``_judge_model``.
    Raises ``JudgeUnavailable`` if no complete reply is obtained (INV-1).
    """
    model_pool = list(models if models is not None else config.models)
    if not model_pool:
        raise JudgeUnavailable("no JUDGE_MODEL configured")

    use_stream = (
        config.stream
        if config.stream is not None
        else (config.provider.lower() == "hf")
    )
    send = transport or _default_urlopen_transport

    last_error = ""
    retry_after: str | None = None
    attempt = 0
    cut_off_count = 0

    for cycle in range(max(1, config.retries)):
        for model in list(model_pool):
            url, headers, body = build_judge_request(
                messages,
                config,
                model=model,
                system=system,
                response_format=response_format,
                seed=seed,
            )
            if use_stream and url.endswith("/chat/completions"):
                body = {
                    **body,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                }
            attempt += 1
            try:
                raw_out = send(url, headers, body, config.timeout_seconds)
                if isinstance(raw_out, (bytes, bytearray)):
                    if "stream" in body:
                        out: Any = read_sse_stream(io.BytesIO(bytes(raw_out)))
                    else:
                        out = json.loads(bytes(raw_out).decode("utf-8"))
                else:
                    out = raw_out
                extract_judge_reply(out)
                return {**dict(out), "_judge_model": model}
            except urllib.error.HTTPError as exc:
                try:
                    err_body = exc.read()[:300]
                except Exception:
                    err_body = b""
                last_error = f"{model}: HTTP {exc.code}: {err_body!r}"
                if exc.code in NON_RETRYABLE_HTTP_CODES:
                    model_pool.remove(model)
                    continue
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
            except IncompleteReply as exc:
                last_error = f"{model}: {exc}"
                if exc.cut_off:
                    cut_off_count += 1
                    if cut_off_count >= config.max_cut_off:
                        raise JudgeUnavailable(
                            f"{cut_off_count} judge replies were cut off at JUDGE_MAX_TOKENS: {last_error}"
                        ) from exc
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                last_error = f"{model}: {type(exc).__name__}: {exc}"

        if not model_pool:
            break
        if cycle + 1 < config.retries:
            sleep_fn(
                retry_delay(
                    cycle,
                    retry_after,
                    base_seconds=config.backoff_base_seconds,
                    cap_seconds=config.retry_cap_seconds,
                )
            )
            retry_after = None

    raise JudgeUnavailable(f"judge request failed after {attempt} tries: {last_error}")


class JudgeClient:
    """Reusable judge HTTP client wrapping ``JudgeClientConfig`` and an optional offline transport."""

    def __init__(
        self,
        config: JudgeClientConfig,
        *,
        transport: JudgeTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._transport = transport
        self._sleep_fn = sleep_fn

    def complete_messages(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        models: Sequence[str] | None = None,
        system: str | None = None,
        response_format: Mapping[str, Any] | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        return call_judge_api(
            messages,
            self.config,
            models=models,
            system=system,
            response_format=response_format,
            seed=seed,
            transport=self._transport,
            sleep_fn=self._sleep_fn,
        )

    def complete_text(
        self,
        prompt: str,
        *,
        models: Sequence[str] | None = None,
        system: str | None = None,
        response_format: Mapping[str, Any] | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        return self.complete_messages(
            [{"role": "user", "content": prompt}],
            models=models,
            system=system,
            response_format=response_format,
            seed=seed,
        )


__all__ = [
    "CUT_OFF_FINISH_REASONS",
    "DEFAULT_BACKOFF_BASE_SECONDS",
    "DEFAULT_RETRIES",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_CUT_OFF",
    "NO_ANSWER_FINISH_REASONS",
    "NON_RETRYABLE_HTTP_CODES",
    "PROVIDERS",
    "RETRY_CAP_SECONDS",
    "IncompleteReply",
    "JudgeClient",
    "JudgeClientConfig",
    "JudgeTransport",
    "JudgeUnavailable",
    "build_judge_request",
    "call_judge_api",
    "extract_judge_reply",
    "parse_positive_int_setting",
    "read_sse_stream",
    "retry_delay",
    "streams_enabled",
]
