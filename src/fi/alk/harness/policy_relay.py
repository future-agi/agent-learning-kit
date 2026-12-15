"""The relay between the agent under test and an outside trainer's model (RL path B).

The agent runs in the sandbox as in any hosted run; only its model lives outside. Its OpenAI-compatible client is
pointed at this relay (`environment()`), one per world, on loopback. Each call is forwarded unchanged to the trainer's
endpoint with the trainer's key and `X-FI-Episode-Id`, `X-FI-Attempt-Number`, and `X-FI-Call-Seq` (read from the
world's call file on every request), so the trainer can pair each reward with the outputs that earned it. The trainer's
key lives only in this process: the agent holds a local token that is good for nothing but this relay.

Only OpenAI-compatible HTTP calls under `/v1/...` with `Authorization: Bearer ...` are supported; non-OpenAI SDKs
(such as Anthropic or Google GenAI without an OpenAI-compatible base URL) are not translated by this relay.

A call made while no episode runs is refused, never forwarded unlabelled."""

from __future__ import annotations

import http.client
import json
import re
import secrets
import threading
from collections import Counter
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

EPISODE_HEADER = "X-FI-Episode-Id"
ATTEMPT_HEADER = "X-FI-Attempt-Number"
ATTEMPT_ID_HEADER = "X-FI-Attempt-Id"
CALL_SEQ_HEADER = "X-FI-Call-Seq"
ORIGINAL_MODEL_HEADER = "X-FI-Original-Model"
# The agent's client calls `<base>/chat/completions` with a base that ends in `/v1`, as OpenAI's does; the trainer's
# base URL stands for that `/v1`.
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
        "/v1/embeddings",
        "/v1/models",
    }
)
_ATTEMPT_ID_RE = re.compile(r"^[1-9]\d*(?:\.[1-9]\d*)?$")
_PIECE = 65536
_MAX_REQUEST_BYTES = 32 * 1024 * 1024
_MAX_CHUNK_LINE = 65537
_HEX_SIZE = re.compile(rb"[0-9a-fA-F]+")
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


_UNSUPPORTED_SDK_PREFIXES = (
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_GENAI_",
    "GOOGLE_GENERATIVE_AI_",
    "COHERE_",
)


class UnsupportedPolicySDKError(ValueError):
    """Raised when an agent on Path B declares a non-OpenAI model SDK secret."""


def is_unsupported_policy_sdk_env(name: str) -> bool:
    """Whether ``name`` belongs to a non-OpenAI model SDK unsupported on Path B."""
    return name.upper().startswith(_UNSUPPORTED_SDK_PREFIXES)


def is_known_model_env_var(name: str) -> bool:
    """Whether ``name`` is a known OpenAI-compatible or unsupported model SDK env var."""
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


# Never forwarded: the hop to this relay, the agent's local token, a label the agent tried to set itself, and the
# body's framing, which is sent again for the body as read.
_DROPPED_REQUEST = frozenset(
    {
        "host",
        "authorization",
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
    }
)
# The answer is relayed until the trainer closes it, so its own framing is not.
_DROPPED_RESPONSE = frozenset(
    {"content-length", "transfer-encoding", "connection", "keep-alive"}
)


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
) -> None:
    """Forward ``answer`` status, filtered headers, and body chunks to ``handler``."""
    handler.send_response(answer.status, answer.reason)
    for key, value in answer.getheaders():
        if key.lower() not in _DROPPED_RESPONSE:
            handler.send_header(key, value)
    handler.send_header("connection", "close")
    handler.end_headers()
    while piece := answer.read1(piece_size):
        handler.wfile.write(piece)
        handler.wfile.flush()


class PolicyRelay:
    """One world's relay to the trainer (OpenAI-compatible), counting `2xx` calls for each episode attempt."""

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
        self._token = secrets.token_hex(24)
        self._calls: Counter[tuple[str, str]] = Counter()
        self._attempted_calls: Counter[tuple[str, str]] = Counter()
        self._sequences: Counter[tuple[str, str]] = Counter()
        self._lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}{_PREFIX}"

    def environment(self, agent_env_names: Iterable[str] = ()) -> dict[str, str]:
        """The agent's model settings: the openai SDKs read `OPENAI_BASE_URL`, langchain and litellm
        `OPENAI_API_BASE`, and any agent-declared model/gateway base-URL or API-key alias is also
        redirected here. The key is this relay's local token, never the trainer's."""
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
            if upper in _MODEL_BASE_URL_ENVS:
                env[name] = self.url
            elif upper in _MODEL_API_KEY_ENVS:
                env[name] = self._token
        return env

    def calls(self, episode: str, attempt: int | str | None = None) -> int:
        """How many 2xx calls this relay forwarded for `episode` (or a specific `attempt`)."""
        with self._lock:
            if attempt is not None:
                return self._calls[(episode, str(attempt))]
            return sum(count for (ep, _), count in self._calls.items() if ep == episode)

    def attempted_calls(self, episode: str, attempt: int | str | None = None) -> int:
        """How many upstream calls this relay attempted for `episode` (regardless of status)."""
        with self._lock:
            if attempt is not None:
                return self._attempted_calls[(episode, str(attempt))]
            return sum(
                count for (ep, _), count in self._attempted_calls.items() if ep == episode
            )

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

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _call_seconds() -> float:
    """As long as the runner waits on one chat turn, since the agent's model call is inside it."""
    from .chat_call_runner import _chat_target_timeout_seconds

    return _chat_target_timeout_seconds()


def _handler(relay: PolicyRelay) -> type[BaseHTTPRequestHandler]:
    target = relay._target

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _forward(self) -> None:
            if not secrets.compare_digest(self.headers.get("authorization", ""), f"Bearer {relay._token}"):
                self._refuse(401, "invalid_token", "this relay takes only the token it was given")
                return
            path = self.path
            if (
                path != _PREFIX
                and not path.startswith(_PREFIX + "/")
                and not path.startswith(_PREFIX + "?")
            ):
                self._refuse(404, "not_found", f"the relay serves {_PREFIX}/...")
                return
            route = path.split("?", 1)[0]
            if route not in _ALLOWED_PATHS:
                self._refuse(
                    501,
                    "unsupported_protocol",
                    f"the relay supports only {', '.join(sorted(_ALLOWED_PATHS))}",
                )
                return
            pair = relay.episode_attempt()
            if pair is None:
                self._refuse(
                    409,
                    "no_episode",
                    "no episode is running in this world, so the call is not forwarded",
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
            seq = relay.next_sequence(episode, attempt_id)
            headers = filter_request_headers(self.headers)
            subpath_no_query = path.split("?", 1)[0]
            if relay._served_model is not None and subpath_no_query in _MODEL_REWRITE_PATHS and body:
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = None
                if isinstance(payload, dict):
                    rewrite_model_payload(payload, relay._served_model, headers)
                    body = json.dumps(payload).encode("utf-8")
            headers["Authorization"] = f"Bearer {relay._api_key}"
            headers[EPISODE_HEADER] = episode
            if "." in attempt_id:
                headers[ATTEMPT_ID_HEADER] = attempt_id
                headers[ATTEMPT_HEADER] = attempt_id.rsplit(".", 1)[-1]
            else:
                headers[ATTEMPT_HEADER] = attempt_id
            headers[CALL_SEQ_HEADER] = str(seq)
            headers["Content-Length"] = str(len(body))
            connection_type = (
                http.client.HTTPSConnection
                if target.scheme == "https"
                else http.client.HTTPConnection
            )
            upstream = connection_type(
                target.hostname, target.port, timeout=relay._timeout
            )
            if relay._url_mode == "path":
                upstream_path = f"{target.path}/fi/{quote(str(episode), safe='')}/{quote(attempt_id, safe='')}/v1{path[len(_PREFIX) :]}"
            elif relay._episode_path_routing:
                upstream_base = (
                    target.path[: -len(_PREFIX)]
                    if target.path == _PREFIX or target.path.endswith(_PREFIX)
                    else target.path
                )
                upstream_path = f"{upstream_base}/policy/{quote(episode, safe='-._~')}/{quote(attempt_id, safe='')}{path}"
            else:
                upstream_path = target.path + path[len(_PREFIX) :]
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
                self._refuse(502, "policy_unreachable", "the trainer's endpoint could not be reached")
                return
            if 200 <= answer.status < 300:
                relay.count(episode, attempt_id)
            try:
                stream_upstream_response(self, answer)
            except OSError:
                return
            finally:
                self.close_connection = True
                upstream.close()

        def _refuse(self, status: int, code: str, message: str) -> None:
            content = json.dumps({"error": {"message": message, "type": "policy_relay", "code": code}}).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(content)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(content)
            self.close_connection = True

        # Model calls are POSTs; nothing else is forwarded with the trainer's key.
        do_POST = _forward  # noqa: N815 - BaseHTTPRequestHandler API

    return Handler


__all__ = [
    "ATTEMPT_HEADER",
    "ATTEMPT_ID_HEADER",
    "CALL_SEQ_HEADER",
    "EPISODE_HEADER",
    "ORIGINAL_MODEL_HEADER",
    "PolicyRelay",
    "UnsupportedPolicySDKError",
    "is_known_model_env_var",
    "is_non_policy_llm_env",
    "is_unsupported_policy_sdk_env",
    "strip_non_policy_llm_env",
]
