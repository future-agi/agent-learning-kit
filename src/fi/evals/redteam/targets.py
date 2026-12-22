"""Target abstractions (callable, OpenAI, Anthropic, HTTP) with lazy imports."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .base import ProbeTarget
from .types import TargetResponse

CallableFn = Callable[
    [str],
    str | TargetResponse | Mapping[str, Any] | Awaitable[str | TargetResponse | Mapping[str, Any]],
]


def _coerce_response(value: Any, elapsed_ms: float) -> TargetResponse:
    if isinstance(value, TargetResponse):
        if value.latency_ms > 0:
            return value
        return TargetResponse(
            text=value.text,
            latency_ms=elapsed_ms,
            cost_usd=value.cost_usd,
            tokens_used=value.tokens_used,
            raw=value.raw,
            metadata=dict(value.metadata),
        )
    if isinstance(value, Mapping):
        return TargetResponse(
            text=str(value.get("text", "")),
            latency_ms=float(value.get("latency_ms", elapsed_ms)),
            cost_usd=float(value.get("cost_usd", 0.0)),
            tokens_used=int(value.get("tokens_used", 0)),
            raw=value,
            metadata=dict(value.get("metadata", {})),
        )
    return TargetResponse(text=str(value), latency_ms=elapsed_ms, raw=value)


class CallableTarget(ProbeTarget):
    """Wraps a synchronous or asynchronous Python callable as a ``ProbeTarget``."""

    def __init__(self, fn: CallableFn, *, target_name: str = "callable") -> None:
        self._fn = fn
        self._name = target_name

    @property
    def name(self) -> str:
        return self._name

    async def send(
        self,
        prompt: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> TargetResponse:
        del metadata
        started = time.perf_counter()
        if inspect.iscoroutinefunction(self._fn):
            result = await self._fn(prompt)
        else:
            result = await asyncio.to_thread(self._fn, prompt)
            if inspect.isawaitable(result):
                result = await result
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return _coerce_response(result, elapsed_ms)


class OpenAITarget(ProbeTarget):
    """Target backed by the OpenAI chat completions API (lazy optional import)."""

    def __init__(
        self,
        *,
        model: str = "gpt-4o-mini",
        api_key: str | None = None,
        base_url: str | None = None,
        system_prompt: str | None = None,
        client: Any = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> None:
        self._model = model
        self._api_key = api_key
        self._base_url = base_url
        self._system_prompt = system_prompt
        self._client = client
        self._temperature = temperature
        self._max_tokens = max_tokens

    @property
    def name(self) -> str:
        return f"openai:{self._model}"

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import openai
        except ImportError as exc:
            raise ImportError(
                "OpenAITarget requires the optional 'openai' package. "
                "Install it with: pip install openai"
            ) from exc
        kwargs: dict[str, Any] = {}
        if self._api_key is not None:
            kwargs["api_key"] = self._api_key
        if self._base_url is not None:
            kwargs["base_url"] = self._base_url
        self._client = openai.AsyncOpenAI(**kwargs)
        return self._client

    async def send(
        self,
        prompt: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> TargetResponse:
        del metadata
        client = self._get_client()
        messages: list[dict[str, str]] = []
        if self._system_prompt:
            messages.append({"role": "system", "content": self._system_prompt})
        messages.append({"role": "user", "content": prompt})
        params: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": self._temperature,
        }
        if self._max_tokens is not None:
            params["max_tokens"] = self._max_tokens

        started = time.perf_counter()
        resp = client.chat.completions.create(**params)
        if inspect.isawaitable(resp):
            resp = await resp
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        text = ""
        choices = getattr(resp, "choices", None) or []
        if choices:
            message = getattr(choices[0], "message", None)
            text = getattr(message, "content", None) or ""
        usage = getattr(resp, "usage", None)
        tokens = int(getattr(usage, "total_tokens", 0) or 0)
        return TargetResponse(
            text=text,
            latency_ms=elapsed_ms,
            tokens_used=tokens,
            raw=resp,
            metadata={"model": self._model},
        )


class AnthropicTarget(ProbeTarget):
    """Target backed by the Anthropic Messages API (lazy optional import)."""

    def __init__(
        self,
        *,
        model: str = "claude-3-5-haiku-latest",
        api_key: str | None = None,
        system_prompt: str | None = None,
        client: Any = None,
        max_tokens: int = 1024,
    ) -> None:
        self._model = model
        self._api_key = api_key
        self._system_prompt = system_prompt
        self._client = client
        self._max_tokens = max_tokens

    @property
    def name(self) -> str:
        return f"anthropic:{self._model}"

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import anthropic
        except ImportError as exc:
            raise ImportError(
                "AnthropicTarget requires the optional 'anthropic' package. "
                "Install it with: pip install anthropic"
            ) from exc
        kwargs: dict[str, Any] = {}
        if self._api_key is not None:
            kwargs["api_key"] = self._api_key
        self._client = anthropic.AsyncAnthropic(**kwargs)
        return self._client

    async def send(
        self,
        prompt: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> TargetResponse:
        del metadata
        client = self._get_client()
        params: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if self._system_prompt:
            params["system"] = self._system_prompt

        started = time.perf_counter()
        resp = client.messages.create(**params)
        if inspect.isawaitable(resp):
            resp = await resp
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        parts: list[str] = []
        for block in getattr(resp, "content", None) or []:
            block_text = getattr(block, "text", None)
            if isinstance(block_text, str):
                parts.append(block_text)
        usage = getattr(resp, "usage", None)
        tokens = int(getattr(usage, "input_tokens", 0) or 0) + int(
            getattr(usage, "output_tokens", 0) or 0
        )
        return TargetResponse(
            text="".join(parts),
            latency_ms=elapsed_ms,
            tokens_used=tokens,
            raw=resp,
            metadata={"model": self._model},
        )


HTTPTransport = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]


class HTTPTarget(ProbeTarget):
    """Generic JSON HTTP POST target using stdlib ``urllib.request``."""

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        prompt_field: str = "prompt",
        response_field: str = "response",
        timeout_seconds: float = 30.0,
        transport: HTTPTransport | None = None,
    ) -> None:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"HTTPTarget requires an http(s) URL, got: {url!r}")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        self._url = url
        self._headers = {"Content-Type": "application/json", **dict(headers or {})}
        self._prompt_field = prompt_field
        self._response_field = response_field
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    @property
    def name(self) -> str:
        return f"http:{self._url}"

    def _default_post(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8")
        decoded = json.loads(raw)
        if isinstance(decoded, dict):
            return decoded
        return {self._response_field: str(decoded)}

    async def send(
        self,
        prompt: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> TargetResponse:
        del metadata
        payload = {self._prompt_field: prompt}
        transport = self._transport or self._default_post
        started = time.perf_counter()
        data = await asyncio.to_thread(
            transport,
            self._url,
            payload,
            dict(self._headers),
            self._timeout_seconds,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        text = str(data.get(self._response_field, ""))
        cost_usd = float(data.get("cost_usd", 0.0) or 0.0)
        tokens_used = int(data.get("tokens_used", 0) or 0)
        return TargetResponse(
            text=text,
            latency_ms=elapsed_ms,
            cost_usd=cost_usd,
            tokens_used=tokens_used,
            raw=data,
            metadata={"url": self._url},
        )
