"""The relay between the agent under test and an outside trainer's model (RL path B).

The agent runs in the sandbox as in any hosted run; only its model lives outside. Its client is
pointed at this relay (`environment()` or `cli_environment()`), one per world or per CLI trial,
on loopback. Each call is labelled with `X-FI-Episode-Id`, `X-FI-Attempt-Number`, and
`X-FI-Call-Seq` (read from the call file on every request), so the trainer can pair each reward
with the outputs that earned it. The trainer's key lives only in this process: the agent holds a
local token that is good for nothing but this relay.

PolicyRelay v2 supports OpenAI Chat Completions, Anthropic Messages (`/v1/messages`), OpenAI
Responses (`/v1/responses`), and Google GenAI (`/v1beta/models/{m}:generateContent`), translating
non-chat protocols into `/v1/chat/completions` upstream so the trainer has one capture path.

A call made while no episode runs is refused, never forwarded unlabelled.
"""

from __future__ import annotations

import http.client
import json
import re
import secrets
import threading
import time
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .policy_protocols import (
    GENAI_CODEC,
    MESSAGES_CODEC,
    RESPONSES_CODEC,
    ChatResult,
    ChatStream,
    Codec,
    ToolArgs,
    UnsupportedFeatureError,
    chat_result_from_json,
    parse_genai_path,
)

EPISODE_HEADER = "X-FI-Episode-Id"
ATTEMPT_HEADER = "X-FI-Attempt-Number"
ATTEMPT_ID_HEADER = "X-FI-Attempt-Id"
CALL_SEQ_HEADER = "X-FI-Call-Seq"
ORIGINAL_MODEL_HEADER = "X-FI-Original-Model"
# The agent's OpenAI client calls `<base>/chat/completions` with a base that ends in `/v1`; the
# trainer's base URL stands for that `/v1`.
_PREFIX = "/v1"
_MODEL_REWRITE_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/responses",
    }
)
_ALLOWED_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/responses",
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/embeddings",
        "/v1/models",
    }
)
_SAMPLED_PASSTHROUGH_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/responses",
    }
)
_ATTEMPT_ID_RE = re.compile(r"^[1-9]\d*(?:\.[1-9]\d*)?$")
_PIECE = 65536
_MAX_REQUEST_BYTES = 32 * 1024 * 1024
_MAX_CHUNK_LINE = 65537
_HEX_SIZE = re.compile(rb"[0-9a-fA-F]+")
# SDKs that append `/v1/...` or `/v1beta/...` themselves must receive the root URL without `/v1` (D9).
_ROOT_BASE_URL_ENVS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_BASE",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENERATIVE_AI_BASE_URL",
        "GOOGLE_GENAI_BASE_URL",
        "GEMINI_BASE_URL",
    }
)
_MODEL_BASE_URL_ENVS: frozenset[str] = frozenset(
    {
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_OPENAI_BASE_URL",
        "AZURE_OPENAI_API_BASE",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_BASE",
        "LITELLM_BASE_URL",
        "LITELLM_API_BASE",
        "LITELLM_PROXY_BASE_URL",
        "LITELLM_PROXY_API_BASE",
        "LLM_BASE_URL",
        "LLM_API_BASE",
        "MODEL_BASE_URL",
        "MODEL_API_BASE",
        "GATEWAY_BASE_URL",
        "GATEWAY_API_BASE",
        "AGENTCC_BASE_URL",
        "AGENTCC_API_BASE",
        "GEMINI_BASE_URL",
        "GOOGLE_GENAI_BASE_URL",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENERATIVE_AI_BASE_URL",
        "OPENROUTER_BASE_URL",
        "OPENROUTER_API_BASE",
        "TOGETHER_BASE_URL",
        "TOGETHER_API_BASE",
        "TOGETHERAI_BASE_URL",
        "TOGETHERAI_API_BASE",
        "GROQ_BASE_URL",
        "GROQ_API_BASE",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_API_BASE",
        "FIREWORKS_BASE_URL",
        "FIREWORKS_API_BASE",
        "MISTRAL_BASE_URL",
        "MISTRAL_API_BASE",
        "COHERE_BASE_URL",
        "COHERE_API_BASE",
        "XAI_BASE_URL",
        "XAI_API_BASE",
        "PERPLEXITY_BASE_URL",
        "PERPLEXITY_API_BASE",
    }
)
_MODEL_API_KEY_ENVS: frozenset[str] = frozenset(
    {
        "OPENAI_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "LITELLM_API_KEY",
        "LITELLM_PROXY_API_KEY",
        "LLM_API_KEY",
        "MODEL_API_KEY",
        "GATEWAY_API_KEY",
        "AGENTCC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "TOGETHER_API_KEY",
        "TOGETHERAI_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
        "FIREWORKS_API_KEY",
        "MISTRAL_API_KEY",
        "COHERE_API_KEY",
        "CO_API_KEY",
        "XAI_API_KEY",
        "PERPLEXITY_API_KEY",
    }
)
_NON_POLICY_LLM_ENV_EXACT = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "GOOGLE_GENERATIVE_AI_BASE_URL",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "VERTEX_AI_PROJECT",
        "VERTEX_AI_LOCATION",
        "VERTEXAI_PROJECT",
        "VERTEXAI_LOCATION",
        "AWS_BEARER_TOKEN_BEDROCK",
        "BEDROCK_API_KEY",
        "COHERE_API_KEY",
        "CO_API_KEY",
        "HUGGINGFACEHUB_API_TOKEN",
        "REPLICATE_API_TOKEN",
        "AI21_API_KEY",
        "VOYAGE_API_KEY",
        "AZURE_API_KEY",
        "AZURE_API_BASE",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
        "OPENAI_PROJECT",
    }
)


# Anthropic and Google GenAI are now supported via PolicyRelay v2 codecs; Cohere stays refused.
_UNSUPPORTED_SDK_PREFIXES = ("COHERE_",)


class UnsupportedPolicySDKError(ValueError):
    """Raised when an agent on Path B declares an unsupported model SDK secret."""


def is_unsupported_policy_sdk_env(name: str) -> bool:
    """Whether ``name`` belongs to a model SDK unsupported on Path B."""
    return name.upper().startswith(_UNSUPPORTED_SDK_PREFIXES)


def is_known_model_env_var(name: str) -> bool:
    """Whether ``name`` is a known model SDK env var."""
    upper = name.upper()
    return (
        upper in _MODEL_BASE_URL_ENVS
        or upper in _MODEL_API_KEY_ENVS
        or upper in _NON_POLICY_LLM_ENV_EXACT
        or upper.startswith(_UNSUPPORTED_SDK_PREFIXES)
    )


def is_non_policy_llm_env(name: str) -> bool:
    """Whether ``name`` is a non-policy LLM credential or provider base URL to strip in policy mode."""
    upper = name.upper()
    return (
        upper in _NON_POLICY_LLM_ENV_EXACT
        or upper in _MODEL_BASE_URL_ENVS
        or upper in _MODEL_API_KEY_ENVS
    )


def strip_non_policy_llm_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Return a copy of ``env`` with non-policy LLM credentials and provider base URLs removed."""
    if not env:
        return {}
    return {
        key: value for key, value in env.items() if not is_non_policy_llm_env(str(key))
    }


def is_trainer_failure(status: int | None) -> bool:
    """Return True when an upstream failure status belongs to the trainer (transport/408/429/5xx)."""
    if status is None:
        return True
    return status in (408, 429) or status >= 500


# Never forwarded: the hop to this relay, the agent's local token (any auth header), a label the
# agent tried to set itself, and the body's framing, which is sent again for the body as read.
_DROPPED_REQUEST = frozenset(
    {
        "host",
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        EPISODE_HEADER.lower(),
        ATTEMPT_HEADER.lower(),
        ATTEMPT_ID_HEADER.lower(),
        CALL_SEQ_HEADER.lower(),
        "content-length",
        "transfer-encoding",
        "connection",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "proxy-authorization",
        "accept-encoding",
    }
)
# The answer is relayed until the trainer closes it, so its own framing is not.
_DROPPED_RESPONSE = frozenset(
    {"content-length", "transfer-encoding", "connection", "keep-alive"}
)


@dataclass(frozen=True)
class CallLimits:
    """Strict per-trial policy call and wall-clock deadline limits enforced inside PolicyRelay."""

    max_calls: int
    deadline: float  # time.monotonic()

    def __post_init__(self) -> None:
        if self.max_calls < 0:
            raise ValueError("max_calls must be non-negative")


@dataclass(frozen=True)
class RelayCall:
    """Trusted per-call ledger entry recorded inside PolicyRelay (no prompt text, no key)."""

    seq: int
    protocol: str
    status: int
    complete: bool
    finish_reason: str | None
    tool_calls: int
    dropped_tools: tuple[str, ...]
    started_at: float
    ended_at: float


class RequestBodyError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _BadChunkedBody(RequestBodyError):
    def __init__(self, message: str) -> None:
        super().__init__("invalid_body", message, status=400)


class _PayloadTooLarge(RequestBodyError):
    def __init__(self, message: str) -> None:
        super().__init__("payload_too_large", message, status=413)


def _read_chunked_body(rfile, *, max_bytes: int) -> bytes:
    """Decode an HTTP/1.1 chunked request body up to `max_bytes`."""
    chunks: list[bytes] = []
    total = 0
    while True:
        line = rfile.readline(_MAX_CHUNK_LINE)
        if not line or not line.endswith(b"\n"):
            raise _BadChunkedBody("malformed chunk size line")
        size_part = line.rstrip(b"\r\n").split(b";", 1)[0].strip()
        if not _HEX_SIZE.fullmatch(size_part):
            raise _BadChunkedBody("invalid chunk size")
        chunk_size = int(size_part, 16)
        if chunk_size == 0:
            while True:
                trailer = rfile.readline(_MAX_CHUNK_LINE)
                if not trailer or not trailer.endswith(b"\n"):
                    raise _BadChunkedBody("malformed chunk trailer")
                if trailer in (b"\r\n", b"\n"):
                    break
            break
        if total + chunk_size > max_bytes:
            raise _PayloadTooLarge(f"request body exceeds {max_bytes} bytes")
        data = rfile.read(chunk_size)
        if len(data) != chunk_size:
            raise _BadChunkedBody("incomplete chunk data")
        terminator = rfile.readline(3)
        if terminator not in (b"\r\n", b"\n"):
            raise _BadChunkedBody("missing chunk terminator")
        chunks.append(data)
        total += chunk_size
    return b"".join(chunks)


def read_request_body(headers, rfile, *, max_bytes: int) -> bytes:
    """Read either a chunked or Content-Length-framed HTTP request body."""
    transfer_encodings = [
        token.strip().lower()
        for header_value in (headers.get_all("transfer-encoding") or [])
        for token in header_value.split(",")
        if token.strip()
    ]
    if transfer_encodings:
        if transfer_encodings != ["chunked"]:
            raise RequestBodyError(
                "unsupported_transfer_encoding",
                "only chunked transfer-encoding is supported",
            )
        return _read_chunked_body(rfile, max_bytes=max_bytes)

    lengths = headers.get_all("content-length") or []
    if len({value.strip() for value in lengths}) > 1:
        raise RequestBodyError(
            "invalid_content_length",
            "conflicting content-length headers",
        )
    if lengths:
        try:
            size = int(lengths[0].strip())
        except ValueError as exc:
            raise RequestBodyError(
                "invalid_content_length",
                "content-length must be a non-negative integer",
            ) from exc
        if size < 0:
            raise RequestBodyError(
                "invalid_content_length",
                "content-length must be a non-negative integer",
            )
        if size > max_bytes:
            raise RequestBodyError(
                "payload_too_large",
                f"request body exceeds {max_bytes} bytes",
                status=413,
            )
    else:
        size = 0
    body = rfile.read(size) if size else b""
    if len(body) != size:
        raise RequestBodyError(
            "incomplete_body",
            "request body ended before content-length bytes",
        )
    return body


def filter_request_headers(
    headers, *, dropped: frozenset[str] = _DROPPED_REQUEST
) -> dict[str, str]:
    """Copy request headers excluding hop-by-hop and stripped headers."""
    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in dropped
    }


def rewrite_model_payload(
    payload: dict[str, object],
    served_model: str | None,
    headers: dict[str, str],
) -> str | None:
    """Rewrite ``payload['model']`` to ``served_model`` if configured, preserving the
    original model in ``headers[ORIGINAL_MODEL_HEADER]`` and returning it."""
    if served_model is None:
        return None
    raw_model = payload.get("model")
    original_model = raw_model if isinstance(raw_model, str) and raw_model else None
    if original_model is not None:
        headers[ORIGINAL_MODEL_HEADER] = original_model
    payload["model"] = served_model
    return original_model


def stream_upstream_response(
    handler: BaseHTTPRequestHandler,
    answer: http.client.HTTPResponse,
    *,
    piece_size: int = _PIECE,
    scrub_fn: Callable[[str], str] | None = None,
) -> None:
    """Forward ``answer`` status, filtered headers, and body chunks to ``handler``.

    When ``answer.status >= 400`` and ``scrub_fn`` is provided, the error body is
    buffered and passed through ``scrub_fn`` so an upstream error response echoing
    the trainer's API key never leaks it to the agent.
    """
    if answer.status >= 400 and scrub_fn is not None:
        max_error_body_bytes = 1024 * 1024
        raw_err = answer.read(max_error_body_bytes)
        enc = str(answer.getheader("content-encoding") or "").strip().lower()
        if enc == "gzip":
            try:
                raw_err = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(
                    raw_err, max_error_body_bytes
                )
            except (OSError, EOFError, zlib.error):
                pass
        scrubbed = scrub_fn(raw_err.decode("utf-8", errors="replace")).encode("utf-8")
        handler.send_response(answer.status, answer.reason)
        for key, value in answer.getheaders():
            kl = key.lower()
            if kl not in _DROPPED_RESPONSE and kl != "content-encoding":
                safe_key = key.replace("\r", "").replace("\n", "")
                safe_val = scrub_fn(value).replace("\r", "").replace("\n", "")
                handler.send_header(safe_key, safe_val)
        handler.send_header("content-length", str(len(scrubbed)))
        handler.send_header("connection", "close")
        handler.end_headers()
        handler.wfile.write(scrubbed)
        handler.wfile.flush()
        return

    handler.send_response(answer.status, answer.reason)
    for key, value in answer.getheaders():
        if key.lower() not in _DROPPED_RESPONSE:
            safe_key = key.replace("\r", "").replace("\n", "")
            safe_val = value.replace("\r", "").replace("\n", "")
            handler.send_header(safe_key, safe_val)
    handler.send_header("connection", "close")
    handler.end_headers()
    while piece := answer.read1(piece_size):
        handler.wfile.write(piece)
        handler.wfile.flush()


class _RelayHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True


class PolicyRelay:
    """One world's (or CLI trial's) relay to the trainer, counting `2xx` sampled calls."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        call_file: Path,
        *,
        timeout: float | None = None,
        max_request_bytes: int = _MAX_REQUEST_BYTES,
        episode_path_routing: bool = False,
        url_mode: str = "header",
        served_model: str | None = None,
        limits: CallLimits | None = None,
        translate_responses: bool = False,
        heartbeat_seconds: float = 10.0,
    ) -> None:
        target = urlsplit(base_url.rstrip("/"))
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("the policy endpoint must be an absolute http(s) URL")
        if max_request_bytes < 1:
            raise ValueError("max_request_bytes must be positive")
        if url_mode not in ("header", "path"):
            raise ValueError("url_mode must be 'header' or 'path'")
        self._target = target
        self._api_key = api_key
        self._call_file = call_file
        self._timeout = timeout if timeout is not None else _call_seconds()
        self._max_request_bytes = max_request_bytes
        self._episode_path_routing = episode_path_routing
        self._url_mode = url_mode
        self._served_model = served_model
        self._limits = limits
        self._translate_responses = bool(translate_responses)
        self._heartbeat_seconds = max(0.05, float(heartbeat_seconds))
        self._token = secrets.token_hex(24)
        self._calls: Counter[tuple[str, str]] = Counter()
        self._attempted_calls: Counter[tuple[str, str]] = Counter()
        self._sequences: Counter[tuple[str, str]] = Counter()
        self._reserved_calls: int = 0
        self._ledger: dict[tuple[str, str], list[RelayCall]] = defaultdict(list)
        self._transcripts: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._tool_args = ToolArgs()
        self._lock = threading.Lock()
        self.exhausted = threading.Event()
        self.deadline_exceeded = threading.Event()
        self.exhausted_reason: str | None = None
        self.server = _RelayHTTPServer(("127.0.0.1", 0), _handler(self))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def root_url(self) -> str:
        """Loopback root URL without ``/v1`` (for Anthropic & Google GenAI SDKs)."""
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def url(self) -> str:
        """Loopback ``/v1`` URL (for OpenAI-compatible SDKs)."""
        return f"{self.root_url}{_PREFIX}"

    def environment(self, agent_env_names: Iterable[str] = ()) -> dict[str, str]:
        """The agent's model settings redirected to this relay.

        OpenAI-style variables keep ``/v1``; Anthropic and Google GenAI base URLs receive the
        root URL without ``/v1`` (fixes D9). The key is this relay's local token, never the
        trainer's.
        """
        env = {
            "OPENAI_BASE_URL": self.url,
            "OPENAI_API_BASE": self.url,
            "OPENAI_API_KEY": self._token,
            "LITELLM_PROXY_API_BASE": self.url,
            "LITELLM_PROXY_API_KEY": self._token,
            "LITELLM_API_BASE": self.url,
            "LITELLM_API_KEY": self._token,
            "LLM_BASE_URL": self.url,
            "LLM_API_BASE": self.url,
            "LLM_API_KEY": self._token,
            "OPENROUTER_BASE_URL": self.url,
            "OPENROUTER_API_KEY": self._token,
        }
        for raw_name in agent_env_names:
            name = str(raw_name)
            upper = name.upper()
            if upper in _ROOT_BASE_URL_ENVS:
                env[name] = self.root_url
            elif upper in _MODEL_BASE_URL_ENVS:
                env[name] = self.url
            elif upper in _MODEL_API_KEY_ENVS:
                env[name] = self._token
        return env

    def cli_environment(self) -> dict[str, str]:
        """Model environment variables for Path B CLI harnesses (OpenAI, Anthropic, Google GenAI)."""
        return {
            "OPENAI_BASE_URL": self.url,
            "OPENAI_API_BASE": self.url,
            "OPENAI_API_KEY": self._token,
            "ANTHROPIC_BASE_URL": self.root_url,
            "ANTHROPIC_API_KEY": self._token,
            "ANTHROPIC_AUTH_TOKEN": self._token,
            "GOOGLE_GEMINI_BASE_URL": self.root_url,
            "GEMINI_API_KEY": self._token,
            "GOOGLE_API_KEY": self._token,
        }

    def calls(self, episode: str, attempt: int | str | None = None) -> int:
        """How many 2xx sampled calls this relay forwarded for `episode` (or a specific `attempt`)."""
        with self._lock:
            if attempt is not None:
                return self._calls[(episode, str(attempt))]
            return sum(count for (ep, _), count in self._calls.items() if ep == episode)

    def attempted_calls(self, episode: str, attempt: int | str | None = None) -> int:
        """How many upstream sampled calls this relay attempted for `episode` (regardless of status)."""
        with self._lock:
            if attempt is not None:
                return self._attempted_calls[(episode, str(attempt))]
            return sum(
                count for (ep, _), count in self._attempted_calls.items() if ep == episode
            )

    def ledger(self, episode: str, attempt: int | str = "1") -> tuple[RelayCall, ...]:
        """Trusted per-call ledger for ``(episode, attempt)`` (no prompt text, no keys)."""
        with self._lock:
            return tuple(self._ledger.get((episode, str(attempt)), ()))

    def transcript(self, episode: str, attempt: int | str = "1") -> list[dict[str, Any]]:
        """Last chat message list observed by this relay for ``(episode, attempt)``."""
        with self._lock:
            return list(self._transcripts.get((episode, str(attempt)), ()))

    def _record_ledger(
        self,
        episode: str,
        attempt: int | str,
        entry: RelayCall,
        *,
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        key = (episode, str(attempt))
        with self._lock:
            self._ledger[key].append(entry)
            if messages is not None:
                self._transcripts[key] = list(messages)

    def _reserve_call_slot(self) -> str | None:
        """Atomically reserve one call slot under ``self._limits``.

        Returns ``None`` on success, ``"deadline_exceeded"`` if the wall-clock deadline has
        passed, or ``"call_limit"`` if ``max_calls`` has been reached.
        """
        if self._limits is None:
            return None
        with self._lock:
            if time.monotonic() >= self._limits.deadline:
                self.exhausted_reason = "deadline_exceeded"
                self.deadline_exceeded.set()
                self.exhausted.set()
                return "deadline_exceeded"
            if self._reserved_calls >= self._limits.max_calls:
                self.exhausted_reason = "call_limit"
                self.exhausted.set()
                return "call_limit"
            self._reserved_calls += 1
            return None

    def episode_attempt(self) -> tuple[str, str] | None:
        try:
            raw = self._call_file.read_text(encoding="utf-8")
        except OSError:
            return None
        lines = raw.splitlines()
        if not lines:
            return None
        episode = lines[0].strip()
        if not episode:
            return None
        if len(lines) >= 2 and lines[1].strip():
            attempt_id = lines[1].strip()
            if not _ATTEMPT_ID_RE.fullmatch(attempt_id):
                return None
        else:
            attempt_id = "1"
        return episode, attempt_id

    def episode(self) -> str | None:
        pair = self.episode_attempt()
        return pair[0] if pair is not None else None

    def next_sequence(self, episode: str, attempt: int | str = "1") -> int:
        with self._lock:
            key = (episode, str(attempt))
            self._sequences[key] += 1
            return self._sequences[key]

    def count_attempt(self, episode: str, attempt: int | str = "1") -> None:
        with self._lock:
            self._attempted_calls[(episode, str(attempt))] += 1

    def count(self, episode: str, attempt: int | str = "1") -> None:
        with self._lock:
            self._calls[(episode, str(attempt))] += 1

    def _scrub_key(self, text: str) -> str:
        if self._api_key and self._api_key in text:
            return text.replace(self._api_key, "***")
        return text

    def _build_upstream_path(
        self, episode: str, attempt_id: str, v1_path: str
    ) -> str:
        target = self._target
        if self._url_mode == "path":
            return (
                f"{target.path}/fi/{quote(str(episode), safe='')}"
                f"/{quote(attempt_id, safe='')}/v1{v1_path[len(_PREFIX) :]}"
            )
        if self._episode_path_routing:
            upstream_base = (
                target.path[: -len(_PREFIX)]
                if target.path == _PREFIX or target.path.endswith(_PREFIX)
                else target.path
            )
            return (
                f"{upstream_base}/policy/{quote(episode, safe='-._~')}"
                f"/{quote(attempt_id, safe='')}{v1_path}"
            )
        return target.path + v1_path[len(_PREFIX) :]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _call_seconds() -> float:
    """As long as the runner waits on one chat turn, since the agent's model call is inside it."""
    from .chat_call_runner import _chat_target_timeout_seconds

    return _chat_target_timeout_seconds()


def _authenticate_headers(headers: Any, expected_token: str) -> bool:
    """Accept the local token from Authorization Bearer, x-api-key, or x-goog-api-key."""
    expected_bytes = expected_token.encode("utf-8")
    auth = headers.get("authorization", "")
    if auth and secrets.compare_digest(
        auth.encode("utf-8", "surrogateescape"),
        b"Bearer " + expected_bytes,
    ):
        return True
    for header_name in ("x-api-key", "x-goog-api-key"):
        val = headers.get(header_name, "")
        if val and secrets.compare_digest(
            val.encode("utf-8", "surrogateescape"),
            expected_bytes,
        ):
            return True
    return False


def _append_assistant_to_messages(
    messages: Any, result: ChatResult
) -> list[dict[str, Any]] | None:
    if not isinstance(messages, list):
        return None
    out = [dict(m) for m in messages if isinstance(m, Mapping)]
    assistant: dict[str, Any] = {
        "role": "assistant",
        "content": result.content,
    }
    if result.tool_calls:
        assistant["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments},
            }
            for tc in result.tool_calls
        ]
    out.append(assistant)
    return out


def _handler(relay: PolicyRelay) -> type[BaseHTTPRequestHandler]:
    target = relay._target

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _send_json(self, status: int, body: Mapping[str, Any]) -> None:
            content = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(content)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(content)
            self.close_connection = True

        def _refuse(
            self,
            status: int,
            code: str,
            message: str,
            *,
            codec: Codec | None = None,
        ) -> None:
            safe_message = relay._scrub_key(message)
            if codec is not None:
                payload = codec.error(status, code, safe_message)
            else:
                payload = {
                    "error": {
                        "message": safe_message,
                        "type": "policy_relay",
                        "code": code,
                    }
                }
            self._send_json(status, payload)

        def _open_upstream(self) -> http.client.HTTPConnection:
            connection_type = (
                http.client.HTTPSConnection
                if target.scheme == "https"
                else http.client.HTTPConnection
            )
            return connection_type(target.hostname, target.port, timeout=relay._timeout)

        def _label_headers(
            self,
            headers: dict[str, str],
            *,
            episode: str,
            attempt_id: str,
            seq: int,
            content_length: int,
        ) -> None:
            headers["Authorization"] = f"Bearer {relay._api_key}"
            headers[EPISODE_HEADER] = episode
            if "." in attempt_id:
                headers[ATTEMPT_ID_HEADER] = attempt_id
                headers[ATTEMPT_HEADER] = attempt_id.rsplit(".", 1)[-1]
            else:
                headers[ATTEMPT_HEADER] = attempt_id
            headers[CALL_SEQ_HEADER] = str(seq)
            headers["Content-Length"] = str(content_length)

        def _handle_translated(
            self,
            *,
            codec: Codec,
            episode: str,
            attempt_id: str,
            raw_body: bytes,
            genai_meta: tuple[str, bool] | None = None,
        ) -> None:
            started_at = time.monotonic()
            try:
                inbound_json = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._refuse(400, "invalid_json", f"invalid JSON body: {exc}", codec=codec)
                return
            if not isinstance(inbound_json, dict):
                self._refuse(
                    400, "invalid_json", "request JSON body must be an object", codec=codec
                )
                return
            if genai_meta is not None:
                inbound_json = dict(inbound_json)
                inbound_json.setdefault("model", genai_meta[0])
                inbound_json["_stream"] = genai_meta[1]

            try:
                chat_call = codec.to_chat(inbound_json, relay._tool_args)
            except UnsupportedFeatureError as exc:
                self._refuse(exc.status, exc.code, str(exc), codec=codec)
                return

            limit_hit = relay._reserve_call_slot()
            if limit_hit is not None:
                if limit_hit == "deadline_exceeded":
                    self._refuse(
                        400,
                        "deadline_exceeded",
                        "trial deadline exceeded",
                        codec=codec,
                    )
                else:
                    self._refuse(
                        400,
                        "call_limit_reached",
                        "policy call limit reached",
                        codec=codec,
                    )
                return

            seq = relay.next_sequence(episode, attempt_id)
            chat_payload = dict(chat_call.payload)
            # §3.4: always request stream=True upstream for translated calls.
            chat_payload["stream"] = True

            # Translated calls build fresh headers and forward nothing from the CLI.
            headers: dict[str, str] = {"Content-Type": "application/json"}
            original_model = rewrite_model_payload(
                chat_payload, relay._served_model, headers
            )
            resp_model = (
                original_model
                or str(inbound_json.get("model") or "")
                or str(chat_payload.get("model") or "")
            )
            forwarded_body = json.dumps(chat_payload, ensure_ascii=False).encode("utf-8")
            self._label_headers(
                headers,
                episode=episode,
                attempt_id=attempt_id,
                seq=seq,
                content_length=len(forwarded_body),
            )
            upstream_path = relay._build_upstream_path(
                episode, attempt_id, "/v1/chat/completions"
            )
            upstream = self._open_upstream()
            relay.count_attempt(episode, attempt_id)
            try:
                upstream.request("POST", upstream_path, body=forwarded_body, headers=headers)
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                upstream.close()
                relay._record_ledger(
                    episode,
                    attempt_id,
                    RelayCall(
                        seq=seq,
                        protocol=codec.name,
                        status=502,
                        complete=False,
                        finish_reason=None,
                        tool_calls=0,
                        dropped_tools=chat_call.dropped_tools,
                        started_at=started_at,
                        ended_at=time.monotonic(),
                    ),
                )
                self._refuse(
                    502,
                    "policy_unreachable",
                    "the trainer's endpoint could not be reached",
                    codec=codec,
                )
                return

            try:
                status = answer.status
                if not (200 <= status < 300):
                    err_bytes = answer.read()
                    err_text = relay._scrub_key(err_bytes.decode("utf-8", errors="replace"))
                    relay._record_ledger(
                        episode,
                        attempt_id,
                        RelayCall(
                            seq=seq,
                            protocol=codec.name,
                            status=status,
                            complete=False,
                            finish_reason=None,
                            tool_calls=0,
                            dropped_tools=chat_call.dropped_tools,
                            started_at=started_at,
                            ended_at=time.monotonic(),
                        ),
                    )
                    self._refuse(status, "upstream_error", err_text or answer.reason, codec=codec)
                    return

                content_type = (answer.getheader("Content-Type") or "").lower()
                upstream_is_sse = content_type.startswith("text/event-stream")

                if chat_call.wants_stream:
                    # Upstream status is already 200; start SSE stream and emit heartbeats while
                    # accumulating the full response from upstream.
                    self.send_response(200, "OK")
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("cache-control", "no-cache")
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.close_connection = True

                    reader_done = threading.Event()
                    holder: dict[str, Any] = {"result": None, "complete": False, "error": None}

                    def _read_upstream() -> None:
                        try:
                            if upstream_is_sse:
                                stream = ChatStream(
                                    custom_tool_names=chat_call.custom_tool_names
                                )
                                while piece := answer.read1(_PIECE):
                                    stream.feed(piece)
                                stream.finish()
                                holder["result"] = stream.result()
                                holder["complete"] = stream.complete
                            else:
                                raw_resp = answer.read()
                                parsed = json.loads(raw_resp.decode("utf-8"))
                                holder["result"] = chat_result_from_json(
                                    parsed,
                                    custom_tool_names=chat_call.custom_tool_names,
                                )
                                holder["complete"] = True
                        except Exception as exc:  # noqa: BLE001
                            holder["error"] = exc
                        finally:
                            reader_done.set()

                    worker = threading.Thread(target=_read_upstream, daemon=True)
                    worker.start()
                    try:
                        while not reader_done.wait(timeout=relay._heartbeat_seconds):
                            self.wfile.write(codec.heartbeat)
                            self.wfile.flush()
                    except OSError:
                        upstream.close()
                        worker.join(timeout=1.0)
                        relay._record_ledger(
                            episode,
                            attempt_id,
                            RelayCall(
                                seq=seq,
                                protocol=codec.name,
                                status=status,
                                complete=False,
                                finish_reason=None,
                                tool_calls=0,
                                dropped_tools=chat_call.dropped_tools,
                                started_at=started_at,
                                ended_at=time.monotonic(),
                            ),
                        )
                        return

                    if holder["error"] is not None or holder["result"] is None:
                        err_obj = codec.error(
                            502,
                            "stream_failed",
                            relay._scrub_key(
                                f"upstream stream failed: {holder['error']}"
                            ),
                        )
                        try:
                            self.wfile.write(
                                f"event: error\ndata: {json.dumps(err_obj)}\n\n".encode()
                            )
                            self.wfile.flush()
                        except OSError:
                            pass
                        relay._record_ledger(
                            episode,
                            attempt_id,
                            RelayCall(
                                seq=seq,
                                protocol=codec.name,
                                status=502,
                                complete=False,
                                finish_reason=None,
                                tool_calls=0,
                                dropped_tools=chat_call.dropped_tools,
                                started_at=started_at,
                                ended_at=time.monotonic(),
                            ),
                        )
                        return

                    result: ChatResult = holder["result"]
                    is_complete = bool(holder["complete"])
                    relay._tool_args.remember_result(result)
                    relay.count(episode, attempt_id)
                    relay._record_ledger(
                        episode,
                        attempt_id,
                        RelayCall(
                            seq=seq,
                            protocol=codec.name,
                            status=status,
                            complete=is_complete,
                            finish_reason=result.finish_reason,
                            tool_calls=len(result.tool_calls),
                            dropped_tools=chat_call.dropped_tools,
                            started_at=started_at,
                            ended_at=time.monotonic(),
                        ),
                        messages=_append_assistant_to_messages(
                            chat_payload.get("messages"), result
                        ),
                    )
                    try:
                        for ev in codec.to_events(result, resp_model):
                            self.wfile.write(ev)
                            self.wfile.flush()
                    except OSError:
                        return
                else:
                    try:
                        if upstream_is_sse:
                            stream = ChatStream(
                                custom_tool_names=chat_call.custom_tool_names
                            )
                            while piece := answer.read1(_PIECE):
                                stream.feed(piece)
                            stream.finish()
                            result = stream.result()
                            is_complete = stream.complete
                        else:
                            raw_resp = answer.read()
                            parsed = json.loads(raw_resp.decode("utf-8"))
                            result = chat_result_from_json(
                                parsed,
                                custom_tool_names=chat_call.custom_tool_names,
                            )
                            is_complete = True
                    except (OSError, http.client.HTTPException, ValueError) as exc:
                        relay._record_ledger(
                            episode,
                            attempt_id,
                            RelayCall(
                                seq=seq,
                                protocol=codec.name,
                                status=502,
                                complete=False,
                                finish_reason=None,
                                tool_calls=0,
                                dropped_tools=chat_call.dropped_tools,
                                started_at=started_at,
                                ended_at=time.monotonic(),
                            ),
                        )
                        self._refuse(
                            502,
                            "invalid_upstream_response",
                            f"failed to decode upstream response: {exc}",
                            codec=codec,
                        )
                        return

                    relay._tool_args.remember_result(result)
                    relay.count(episode, attempt_id)
                    relay._record_ledger(
                        episode,
                        attempt_id,
                        RelayCall(
                            seq=seq,
                            protocol=codec.name,
                            status=status,
                            complete=is_complete,
                            finish_reason=result.finish_reason,
                            tool_calls=len(result.tool_calls),
                            dropped_tools=chat_call.dropped_tools,
                            started_at=started_at,
                            ended_at=time.monotonic(),
                        ),
                        messages=_append_assistant_to_messages(
                            chat_payload.get("messages"), result
                        ),
                    )
                    self._send_json(200, codec.to_json(result, resp_model))
            finally:
                upstream.close()

        def _forward(self) -> None:
            if not _authenticate_headers(self.headers, relay._token):
                self._refuse(401, "invalid_token", "this relay takes only the token it was given")
                return

            path = self.path
            route = path.split("?", 1)[0]
            genai_meta = parse_genai_path(path)

            if genai_meta is None:
                if (
                    path != _PREFIX
                    and not path.startswith(_PREFIX + "/")
                    and not path.startswith(_PREFIX + "?")
                ):
                    self._refuse(404, "not_found", f"the relay serves {_PREFIX}/...")
                    return
                if route not in _ALLOWED_PATHS:
                    self._refuse(
                        501,
                        "unsupported_protocol",
                        f"the relay supports only {', '.join(sorted(_ALLOWED_PATHS))}",
                    )
                    return

            # Local-only POST route: /v1/messages/count_tokens (not counted).
            if route == "/v1/messages/count_tokens":
                try:
                    body = read_request_body(
                        self.headers, self.rfile, max_bytes=relay._max_request_bytes
                    )
                except RequestBodyError as exc:
                    self._refuse(exc.status, exc.code, str(exc), codec=MESSAGES_CODEC)
                    return
                self._send_json(200, {"input_tokens": max(1, len(body) // 4)})
                return

            pair = relay.episode_attempt()
            if pair is None:
                codec_err = (
                    MESSAGES_CODEC
                    if route == "/v1/messages"
                    else (GENAI_CODEC if genai_meta is not None else None)
                )
                self._refuse(
                    409,
                    "no_episode",
                    "no episode is running in this world, so the call is not forwarded",
                    codec=codec_err,
                )
                return
            episode, attempt_id = pair

            try:
                body = read_request_body(
                    self.headers, self.rfile, max_bytes=relay._max_request_bytes
                )
            except RequestBodyError as exc:
                self._refuse(exc.status, exc.code, str(exc))
                return

            # Translated routes: /v1/messages, /v1/responses (when enabled), and Google GenAI.
            if route == "/v1/messages":
                self._handle_translated(
                    codec=MESSAGES_CODEC,
                    episode=episode,
                    attempt_id=attempt_id,
                    raw_body=body,
                )
                return
            if route == "/v1/responses" and relay._translate_responses:
                self._handle_translated(
                    codec=RESPONSES_CODEC,
                    episode=episode,
                    attempt_id=attempt_id,
                    raw_body=body,
                )
                return
            if genai_meta is not None:
                self._handle_translated(
                    codec=GENAI_CODEC,
                    episode=episode,
                    attempt_id=attempt_id,
                    raw_body=body,
                    genai_meta=genai_meta,
                )
                return

            # Pass-through routes: /v1/chat/completions, /v1/completions, /v1/responses (hosted),
            # and /v1/embeddings (NOT counted as a policy call — fixes D11).
            is_sampled = route in _SAMPLED_PASSTHROUGH_PATHS
            if is_sampled:
                limit_hit = relay._reserve_call_slot()
                if limit_hit is not None:
                    if limit_hit == "deadline_exceeded":
                        self._refuse(
                            400,
                            "deadline_exceeded",
                            "trial deadline exceeded",
                        )
                    else:
                        self._refuse(
                            400,
                            "call_limit_reached",
                            "policy call limit reached",
                        )
                    return

            started_at = time.monotonic()
            seq = relay.next_sequence(episode, attempt_id)
            headers = filter_request_headers(self.headers)
            parsed_req: dict[str, Any] | None = None
            if route in _MODEL_REWRITE_PATHS and body:
                try:
                    decoded = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    decoded = None
                if isinstance(decoded, dict):
                    parsed_req = decoded
                    if relay._served_model is not None:
                        rewrite_model_payload(parsed_req, relay._served_model, headers)
                        body = json.dumps(parsed_req).encode("utf-8")

            self._label_headers(
                headers,
                episode=episode,
                attempt_id=attempt_id,
                seq=seq,
                content_length=len(body),
            )
            upstream = self._open_upstream()
            upstream_path = relay._build_upstream_path(episode, attempt_id, path)
            if is_sampled:
                relay.count_attempt(episode, attempt_id)
            try:
                upstream.request(
                    self.command,
                    upstream_path,
                    body=body,
                    headers=headers,
                )
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                upstream.close()
                if is_sampled:
                    relay._record_ledger(
                        episode,
                        attempt_id,
                        RelayCall(
                            seq=seq,
                            protocol="chat" if route == "/v1/chat/completions" else route,
                            status=502,
                            complete=False,
                            finish_reason=None,
                            tool_calls=0,
                            dropped_tools=(),
                            started_at=started_at,
                            ended_at=time.monotonic(),
                        ),
                    )
                self._refuse(
                    502, "policy_unreachable", "the trainer's endpoint could not be reached"
                )
                return

            status = answer.status
            if is_sampled and 200 <= status < 300:
                relay.count(episode, attempt_id)

            try:
                if route == "/v1/chat/completions" and 200 <= status < 300:
                    content_type = (answer.getheader("Content-Type") or "").lower()
                    is_sse = (
                        (parsed_req is not None and bool(parsed_req.get("stream")))
                        or content_type.startswith("text/event-stream")
                    )
                    if is_sse:
                        stream = ChatStream()
                        self.send_response(answer.status, answer.reason)
                        for key, value in answer.getheaders():
                            if key.lower() not in _DROPPED_RESPONSE:
                                self.send_header(key, value)
                        self.send_header("connection", "close")
                        self.end_headers()
                        broken = False
                        try:
                            while piece := answer.read1(_PIECE):
                                stream.feed(piece)
                                self.wfile.write(piece)
                                self.wfile.flush()
                            stream.finish()
                        except OSError:
                            broken = True
                        result = stream.result()
                        relay._tool_args.remember_result(result)
                        relay._record_ledger(
                            episode,
                            attempt_id,
                            RelayCall(
                                seq=seq,
                                protocol="chat",
                                status=status,
                                complete=(not broken) and stream.complete,
                                finish_reason=result.finish_reason,
                                tool_calls=len(result.tool_calls),
                                dropped_tools=(),
                                started_at=started_at,
                                ended_at=time.monotonic(),
                            ),
                            messages=_append_assistant_to_messages(
                                parsed_req.get("messages") if parsed_req else None,
                                result,
                            ),
                        )
                    else:
                        resp_bytes = answer.read()
                        result_opt: ChatResult | None = None
                        try:
                            parsed_resp = json.loads(resp_bytes.decode("utf-8"))
                            if isinstance(parsed_resp, Mapping) and parsed_resp.get("choices"):
                                result_opt = chat_result_from_json(parsed_resp)
                        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                            result_opt = None
                        if result_opt is not None:
                            relay._tool_args.remember_result(result_opt)
                        relay._record_ledger(
                            episode,
                            attempt_id,
                            RelayCall(
                                seq=seq,
                                protocol="chat",
                                status=status,
                                complete=True,
                                finish_reason=result_opt.finish_reason if result_opt else None,
                                tool_calls=len(result_opt.tool_calls) if result_opt else 0,
                                dropped_tools=(),
                                started_at=started_at,
                                ended_at=time.monotonic(),
                            ),
                            messages=(
                                _append_assistant_to_messages(
                                    parsed_req.get("messages") if parsed_req else None,
                                    result_opt,
                                )
                                if result_opt is not None
                                else None
                            ),
                        )
                        self.send_response(answer.status, answer.reason)
                        for key, value in answer.getheaders():
                            if key.lower() not in _DROPPED_RESPONSE:
                                self.send_header(key, value)
                        self.send_header("content-length", str(len(resp_bytes)))
                        self.send_header("connection", "close")
                        self.end_headers()
                        self.wfile.write(resp_bytes)
                else:
                    if is_sampled:
                        relay._record_ledger(
                            episode,
                            attempt_id,
                            RelayCall(
                                seq=seq,
                                protocol=route,
                                status=status,
                                complete=200 <= status < 300,
                                finish_reason=None,
                                tool_calls=0,
                                dropped_tools=(),
                                started_at=started_at,
                                ended_at=time.monotonic(),
                            ),
                        )
                    stream_upstream_response(self, answer, scrub_fn=relay._scrub_key)
            except OSError:
                return
            finally:
                self.close_connection = True
                upstream.close()

        def _handle_get(self) -> None:
            if not _authenticate_headers(self.headers, relay._token):
                self._refuse(401, "invalid_token", "this relay takes only the token it was given")
                return
            route = self.path.split("?", 1)[0]
            if route == "/v1/models":
                model_id = relay._served_model or "policy"
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "data": [{"id": model_id, "object": "model"}],
                    },
                )
                return
            self._refuse(501, "unsupported_protocol", "only GET /v1/models is supported")

        def _handle_head(self) -> None:
            route = self.path.split("?", 1)[0]
            if route == "/":
                self.send_response(200)
                self.send_header("content-length", "0")
                self.send_header("connection", "close")
                self.end_headers()
                self.close_connection = True
                return
            self._refuse(501, "unsupported_protocol", "only HEAD / is supported")

        do_POST = _forward
        do_GET = _handle_get
        do_HEAD = _handle_head

    return Handler


__all__ = [
    "ATTEMPT_HEADER",
    "ATTEMPT_ID_HEADER",
    "CALL_SEQ_HEADER",
    "EPISODE_HEADER",
    "ORIGINAL_MODEL_HEADER",
    "CallLimits",
    "PolicyRelay",
    "RelayCall",
    "UnsupportedPolicySDKError",
    "is_known_model_env_var",
    "is_non_policy_llm_env",
    "is_trainer_failure",
    "is_unsupported_policy_sdk_env",
    "strip_non_policy_llm_env",
]
