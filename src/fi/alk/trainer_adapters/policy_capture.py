"""In-process OpenAI-compatible HTTP proxy that captures vLLM token IDs and logprobs for Path B RL."""

from __future__ import annotations

import errno
import http.client
import json
import logging
import re
import secrets
import threading
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

from .. import trainer as sdk
from ..harness.policy_protocols import (
    RESPONSES_CODEC,
    ChatResult,
    ChatStream,
    ToolArgs,
    UnsupportedFeatureError,
    chat_result_from_json,
)
from ..harness.policy_relay import (
    _ATTEMPT_ID_RE,
    _MAX_REQUEST_BYTES,
    _MODEL_REWRITE_PATHS,
    _PIECE,
    _PREFIX,
    ATTEMPT_HEADER,
    ATTEMPT_ID_HEADER,
    CALL_SEQ_HEADER,
    EPISODE_HEADER,
    ORIGINAL_MODEL_HEADER,
    RequestBodyError,
    filter_request_headers,
    read_request_body,
    rewrite_model_payload,
    stream_upstream_response,
)
from ..harness.policy_relay import _DROPPED_RESPONSE as _DROPPED_RESPONSE_HEADERS
from ._core import LabelState, resolve_pad_id
from .tito import TokenTrace, branches_from_calls

_PATH_MODE_RE = re.compile(r"^(?:/v1)?/(?:fi|policy)/([^/]+)/([^/]+)(/v1(?:/.*)?)$")
_CALLS_GET_RE = re.compile(r"^(?:/v1)?/(?:fi|policy)/([^/]+)/([^/]+)/calls$")
logger = logging.getLogger(__name__)

_STRIPPED_SAMPLING_FIELDS = frozenset(
    {
        "presence_penalty",
        "frequency_penalty",
        "logit_bias",
        "min_p",
        "best_of",
    }
)
_DEFAULT_MAX_TOKENS_CAP = 4096

_DROPPED_REQUEST_HEADERS = frozenset(
    {
        "host",
        "authorization",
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


class _BadRequest(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _parse_route(raw_path: str, headers: Any) -> tuple[str, str, str]:
    """Parse either path-mode ``/fi/<ep>/<attempt_id>/v1/...`` or header-mode ``/v1/...``."""
    parsed = urlsplit(raw_path)
    match = _PATH_MODE_RE.match(parsed.path)
    if match is not None:
        episode_id = unquote(match.group(1)).strip()
        attempt_id = unquote(match.group(2)).strip()
        if not episode_id or not _ATTEMPT_ID_RE.fullmatch(attempt_id):
            raise _BadRequest(
                "invalid_route",
                "episode_id must be non-empty and attempt_id must be a positive integer or n.m",
            )
        subpath = match.group(3)
    else:
        if parsed.path != _PREFIX and not parsed.path.startswith(_PREFIX + "/"):
            raise _BadRequest(
                "not_found",
                f"proxy serves {_PREFIX}/... or /fi/<episode_id>/<attempt_id>{_PREFIX}/...",
                status=404,
            )
        episode_id = (headers.get(EPISODE_HEADER) or "").strip()
        if not episode_id:
            raise _BadRequest(
                "missing_episode_id",
                f"missing {EPISODE_HEADER} header",
            )
        attempt_raw = (
            headers.get(ATTEMPT_ID_HEADER) or headers.get(ATTEMPT_HEADER) or ""
        ).strip()
        if attempt_raw:
            if not _ATTEMPT_ID_RE.fullmatch(attempt_raw):
                raise _BadRequest(
                    "invalid_attempt",
                    f"{ATTEMPT_ID_HEADER} must be a positive integer or n.m",
                )
            attempt_id = attempt_raw
        else:
            attempt_id = "1"
        subpath = parsed.path

    if parsed.query:
        subpath = f"{subpath}?{parsed.query}"
    return episode_id, attempt_id, subpath


def _upstream_path(target_path: str, subpath: str) -> str:
    """Join ``target_path`` and ``subpath`` (which starts with ``/v1``) without doubling ``/v1``."""
    base_path = target_path.rstrip("/")
    if base_path.endswith(_PREFIX) and (
        subpath == _PREFIX
        or subpath.startswith(_PREFIX + "/")
        or subpath.startswith(_PREFIX + "?")
    ):
        return base_path + subpath[len(_PREFIX) :]
    return base_path + subpath


def _extract_prompt_token_ids(
    resp: Mapping[str, Any], choice0: Mapping[str, Any]
) -> list[int]:
    raw = resp.get("prompt_token_ids")
    if raw is None:
        raw = resp.get("prompt_ids")
    if raw is None:
        raw = choice0.get("prompt_token_ids")
    if raw is None:
        raw = choice0.get("prompt_ids")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("prompt_token_ids must be a list")
    return [int(tok) for tok in raw]


def _extract_completion_token_ids(
    resp: Mapping[str, Any], choice0: Mapping[str, Any]
) -> list[int]:
    raw = choice0.get("token_ids")
    if raw is None:
        raw = choice0.get("completion_ids")
    if raw is None:
        raw = resp.get("completion_ids")
    if raw is None:
        raw = resp.get("completion_token_ids")
    if raw is None:
        raise ValueError(
            "upstream response is missing completion token IDs "
            "(expected choices[0].token_ids or completion_ids)"
        )
    if not isinstance(raw, list):
        raise ValueError("completion token IDs must be a list")
    return [int(tok) for tok in raw]


def _extract_logprobs(choice0: Mapping[str, Any]) -> list[float]:
    lp_obj = choice0.get("logprobs")
    if isinstance(lp_obj, Mapping):
        content = lp_obj.get("content")
        if isinstance(content, list):
            return [float(item["logprob"]) for item in content]
        token_logprobs = lp_obj.get("token_logprobs")
        if isinstance(token_logprobs, list):
            return [float(x) if x is not None else 0.0 for x in token_logprobs]
    if isinstance(lp_obj, list):
        return [float(x) for x in lp_obj]
    raise ValueError(
        "upstream response is missing logprobs "
        "(expected choices[0].logprobs.content or choices[0].logprobs.token_logprobs)"
    )


def _is_forced_tool_choice(tool_choice: Any) -> bool:
    if tool_choice is None:
        return False
    if isinstance(tool_choice, str):
        return tool_choice.strip().lower() == "required"
    if isinstance(tool_choice, Mapping):
        tc_type = str(tool_choice.get("type") or "").strip().lower()
        return tc_type not in {"", "auto", "none"}
    return False


def _is_constrained_request(payload: Mapping[str, Any]) -> bool:
    if payload.get("response_format") is not None:
        return True
    for key in (
        "guided_json",
        "guided_regex",
        "guided_choice",
        "guided_grammar",
        "structured_outputs",
    ):
        if payload.get(key) is not None:
            return True
    return _is_forced_tool_choice(payload.get("tool_choice"))


def _apply_sampling_pins(
    payload: dict[str, Any],
    pins: Mapping[str, Any],
    *,
    default_max_tokens: int = _DEFAULT_MAX_TOKENS_CAP,
) -> None:
    """Apply trainer sampling pins to a completion payload (pins win over harness values)."""
    for field in _STRIPPED_SAMPLING_FIELDS:
        payload.pop(field, None)

    for key in ("temperature", "top_p", "top_k"):
        if key in pins and pins[key] is not None:
            payload[key] = pins[key]

    rep_penalty = pins.get("repetition_penalty", 1.0)
    payload["repetition_penalty"] = float(1.0 if rep_penalty is None else rep_penalty)
    payload["n"] = 1
    payload["seed"] = secrets.randbelow((1 << 31) - 1) + 1

    cache_salt = pins.get("cache_salt")
    if cache_salt is None and pins.get("model_version") is not None:
        cache_salt = f"v{pins['model_version']}"
    if cache_salt is not None:
        payload["cache_salt"] = str(cache_salt)

    raw_cap = pins.get("max_tokens", default_max_tokens)
    cap = int(raw_cap) if raw_cap is not None else default_max_tokens
    req_max = payload.get("max_tokens")
    if isinstance(req_max, int) and not isinstance(req_max, bool) and req_max > 0:
        payload["max_tokens"] = min(req_max, cap)
    else:
        payload["max_tokens"] = cap
    req_max_comp = payload.get("max_completion_tokens")
    if (
        isinstance(req_max_comp, int)
        and not isinstance(req_max_comp, bool)
        and req_max_comp > 0
    ):
        payload["max_completion_tokens"] = min(req_max_comp, cap)
    elif "max_completion_tokens" in payload:
        payload["max_completion_tokens"] = cap


def _extract_call_record(
    resp: Mapping[str, Any],
    *,
    request_payload: Mapping[str, Any],
    attempt_id: str,
    call_index: int,
    call_seq: int | None = None,
    complete: bool = True,
    has_tools: bool | None = None,
    constrained: bool | None = None,
) -> dict[str, Any]:
    choices = resp.get("choices") or []
    if not isinstance(choices, list) or not choices:
        raise ValueError("upstream response has no choices")
    choice0 = choices[0]
    if not isinstance(choice0, Mapping):
        raise ValueError("choices[0] must be a mapping")

    prompt_token_ids = _extract_prompt_token_ids(resp, choice0)
    completion_token_ids = _extract_completion_token_ids(resp, choice0)
    logprobs = _extract_logprobs(choice0)
    if len(completion_token_ids) != len(logprobs):
        raise ValueError(
            f"completion_token_ids length ({len(completion_token_ids)}) "
            f"!= logprobs length ({len(logprobs)})"
        )
    attempt_val: int | str = int(attempt_id) if attempt_id.isdigit() else attempt_id
    eff_has_tools = bool(request_payload.get("tools")) if has_tools is None else bool(has_tools)
    eff_constrained = (
        _is_constrained_request(request_payload) if constrained is None else bool(constrained)
    )
    return {
        "call_index": call_index,
        "call_seq": call_seq if call_seq is not None else call_index + 1,
        "attempt_id": attempt_id,
        "attempt_number": attempt_val,
        "model": resp.get("model") or request_payload.get("model"),
        "prompt_token_ids": prompt_token_ids,
        "completion_token_ids": completion_token_ids,
        "logprobs": logprobs,
        "finish_reason": choice0.get("finish_reason"),
        "complete": bool(complete),
        "has_tools": eff_has_tools,
        "constrained": eff_constrained,
    }


def _record_from_chat_result(
    result: ChatResult,
    *,
    request_payload: Mapping[str, Any],
    attempt_id: str,
    call_index: int,
    call_seq: int | None = None,
    complete: bool,
    has_tools: bool,
    constrained: bool,
) -> dict[str, Any]:
    prompt_ids = list(result.prompt_token_ids)
    comp_ids = list(result.completion_token_ids)
    lps = list(result.logprobs)
    if complete and len(comp_ids) != len(lps):
        raise ValueError(
            f"completion_token_ids length ({len(comp_ids)}) != logprobs length ({len(lps)})"
        )
    if not complete and len(comp_ids) != len(lps):
        # Truncated/disconnected stream may have partial token/logprob counts; align for storage
        # while marking complete=False so branches_from_calls always skips it.
        min_len = min(len(comp_ids), len(lps))
        comp_ids = comp_ids[:min_len]
        lps = lps[:min_len]
    attempt_val: int | str = int(attempt_id) if attempt_id.isdigit() else attempt_id
    return {
        "call_index": call_index,
        "call_seq": call_seq if call_seq is not None else call_index + 1,
        "attempt_id": attempt_id,
        "attempt_number": attempt_val,
        "model": result.model or request_payload.get("model"),
        "prompt_token_ids": prompt_ids,
        "completion_token_ids": comp_ids,
        "logprobs": lps,
        "finish_reason": result.finish_reason,
        "complete": bool(complete),
        "has_tools": bool(has_tools),
        "constrained": bool(constrained),
    }


class _CaptureHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True


class PolicyCaptureProxy:
    """In-process OpenAI-compatible proxy that injects ``logprobs`` + ``return_token_ids``
    and records token IDs/logprobs keyed by ``(episode_id, attempt_id)``.
    """

    def __init__(
        self,
        upstream_base_url: str,
        *,
        served_model: str | None = None,
        log_path: str | Path | None = None,
        api_key: str | None = None,
        inbound_api_key: str | None = None,
        public_url: str | None = None,
        timeout: float = 60.0,
        max_request_bytes: int = _MAX_REQUEST_BYTES,
        max_records: int = 10000,
        port: int = 0,
        sampling: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
        default_max_tokens: int = _DEFAULT_MAX_TOKENS_CAP,
    ) -> None:
        target = urlsplit(upstream_base_url.rstrip("/"))
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("upstream_base_url must be an absolute http(s) URL")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("port must be an integer from 0 to 65535 (0 picks a free one)")
        self._bind_port = port
        if max_request_bytes < 1:
            raise ValueError("max_request_bytes must be positive")
        if max_records < 1:
            raise ValueError("max_records must be positive")
        if inbound_api_key is not None and (
            not inbound_api_key.strip()
            or inbound_api_key != inbound_api_key.strip()
            or not inbound_api_key.isascii()
        ):
            raise ValueError(
                "inbound_api_key must be non-empty ASCII without surrounding whitespace when provided"
            )
        if public_url is not None:
            pub = urlsplit(public_url.rstrip("/"))
            if pub.scheme != "https" or not pub.hostname:
                raise ValueError("public_url must be an absolute https:// URL")
            self._public_url: str | None = public_url.rstrip("/")
        else:
            self._public_url = None
        self._target = target
        self._served_model = served_model
        self._log_path = Path(log_path) if log_path is not None else None
        self._api_key = api_key
        self._inbound_api_key = (
            inbound_api_key if inbound_api_key is not None else secrets.token_urlsafe(32)
        )
        self._timeout = timeout
        self._max_request_bytes = max_request_bytes
        self._max_records = max_records
        self._sampling = sampling
        self._default_max_tokens = int(default_max_tokens)
        self._tool_args = ToolArgs()
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._flat_records: deque[dict[str, Any]] = deque(maxlen=max_records)
        self._total_bucket_records = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.start()

    @property
    def inbound_api_key(self) -> str:
        """Bearer token required on inbound requests to this proxy."""
        return self._inbound_api_key

    @property
    def public_url(self) -> str | None:
        """Public ``https://`` tunnel URL for ``POST /runs``, if configured."""
        return self._public_url

    @property
    def _port(self) -> int:
        if self._server is None:
            raise RuntimeError("PolicyCaptureProxy is not running")
        return int(self._server.server_address[1])

    @property
    def port(self) -> int:
        """The loopback port this proxy listens on: the ``port`` you gave, or the free one picked for ``0``."""
        return self._port

    @property
    def base_url(self) -> str:
        """Root HTTP URL (without ``/v1``)."""
        return f"http://127.0.0.1:{self._port}"

    @property
    def path_url(self) -> str:
        """Root URL for ``PolicyRelay(..., url_mode='path')``."""
        return self.base_url

    @property
    def url(self) -> str:
        """OpenAI-compatible ``/v1`` URL (for header mode or direct OpenAI clients)."""
        return f"{self.base_url}{_PREFIX}"

    def start(self) -> PolicyCaptureProxy:
        """Start the local HTTP server if it is not already running."""
        if self._server is not None:
            return self
        try:
            server = _CaptureHTTPServer(("127.0.0.1", self._bind_port), _make_handler(self))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            raise RuntimeError(
                f"PolicyCaptureProxy could not listen on port {self._bind_port}: {exc}. Close the proxy that holds "
                "it (proxy.close()) or pass another port="
            ) from exc
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def close(self) -> None:
        """Stop the local HTTP server."""
        server = self._server
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()

    def __enter__(self) -> PolicyCaptureProxy:
        return self.start()

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _current_sampling_pins(self) -> Mapping[str, Any] | None:
        if self._sampling is None:
            return None
        if callable(self._sampling):
            resolved = self._sampling()
            return dict(resolved) if resolved is not None else None
        return dict(self._sampling)

    def _store_record(
        self,
        episode_id: str,
        attempt_id: str,
        record: dict[str, Any],
        *,
        call_seq: int | None = None,
        original_model: str | None = None,
    ) -> None:
        key = (episode_id, attempt_id)
        with self._lock:
            while self._total_bucket_records >= self._max_records and self._records:
                oldest_key = next(iter(self._records))
                evicted = self._records.pop(oldest_key)
                self._total_bucket_records -= len(evicted)
            bucket = self._records.setdefault(key, [])
            record["call_index"] = len(bucket)
            eff_seq = call_seq if call_seq is not None else len(bucket) + 1
            record["call_seq"] = eff_seq
            if original_model is not None:
                record["original_model"] = original_model
            bucket.append(record)
            self._total_bucket_records += 1
            attempt_val: int | str = int(attempt_id) if attempt_id.isdigit() else attempt_id
            flat_row: dict[str, Any] = {
                "episode_id": episode_id,
                "attempt_id": attempt_id,
                "attempt": attempt_val,
                "call_seq": eff_seq,
                "prompt_token_ids": record["prompt_token_ids"],
                "completion_token_ids": record["completion_token_ids"],
                "logprobs": record["logprobs"],
                "model": record["model"],
                "complete": record.get("complete", True),
                "has_tools": record.get("has_tools", False),
                "constrained": record.get("constrained", False),
                "finish_reason": record.get("finish_reason"),
            }
            if original_model is not None:
                flat_row["original_model"] = original_model
            self._flat_records.append(flat_row)
            if self._log_path is not None:
                self._log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(flat_row) + "\n")

    def _record(
        self,
        episode_id: str,
        attempt_id: str,
        resp: Mapping[str, Any],
        request_payload: Mapping[str, Any],
        *,
        call_seq: int | None = None,
        original_model: str | None = None,
        complete: bool = True,
        has_tools: bool | None = None,
        constrained: bool | None = None,
    ) -> None:
        record = _extract_call_record(
            resp,
            request_payload=request_payload,
            attempt_id=attempt_id,
            call_index=0,
            call_seq=call_seq,
            complete=complete,
            has_tools=has_tools,
            constrained=constrained,
        )
        self._store_record(
            episode_id,
            attempt_id,
            record,
            call_seq=call_seq,
            original_model=original_model,
        )

    def _record_stream_result(
        self,
        episode_id: str,
        attempt_id: str,
        result: ChatResult,
        request_payload: Mapping[str, Any],
        *,
        call_seq: int | None = None,
        original_model: str | None = None,
        complete: bool,
        has_tools: bool,
        constrained: bool,
    ) -> None:
        record = _record_from_chat_result(
            result,
            request_payload=request_payload,
            attempt_id=attempt_id,
            call_index=0,
            call_seq=call_seq,
            complete=complete,
            has_tools=has_tools,
            constrained=constrained,
        )
        self._store_record(
            episode_id,
            attempt_id,
            record,
            call_seq=call_seq,
            original_model=original_model,
        )

    def records(self) -> list[dict[str, Any]]:
        """Return all captured call rows as flat dicts."""
        with self._lock:
            return [dict(row) for row in self._flat_records]

    def calls(self, episode_id: str, attempt: int | str = "1") -> list[dict[str, Any]]:
        """Return captured call records for ``(episode_id, attempt_id)``."""
        with self._lock:
            return list(self._records.get((episode_id, str(attempt)), ()))

    def all_calls(self) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """Return a copy of all captured call records keyed by ``(episode_id, attempt_id)``."""
        with self._lock:
            return {key: list(records) for key, records in self._records.items()}

    def clear(self) -> None:
        """Clear all captured call records."""
        with self._lock:
            self._records.clear()
            self._flat_records.clear()
            self._total_bucket_records = 0


def _make_handler(proxy: PolicyCaptureProxy) -> type[BaseHTTPRequestHandler]:
    target = proxy._target

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:
            return

        def _send_error_json(self, status: int, code: str, message: str) -> None:
            content = json.dumps(
                {"error": {"message": message, "type": "policy_capture", "code": code}}
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(content)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(content)
            self.close_connection = True

        def _require_auth(self) -> bool:
            if not secrets.compare_digest(
                self.headers.get("authorization", "").encode("utf-8", "surrogateescape"),
                f"Bearer {proxy._inbound_api_key}".encode(),
            ):
                self._send_error_json(
                    401, "unauthorized", "missing or invalid bearer token"
                )
                return False
            return True

        def _reject_unsupported_method(self) -> None:
            if not self._require_auth():
                return
            self._send_error_json(
                405, "method_not_allowed", f"method {self.command} is not supported"
            )

        def _handle_get(self) -> None:
            if not self._require_auth():
                return
            parsed = urlsplit(self.path)
            match = _CALLS_GET_RE.match(parsed.path)
            if match is None:
                self._send_error_json(
                    405, "method_not_allowed", f"method {self.command} is not supported"
                )
                return
            episode_id = unquote(match.group(1)).strip()
            attempt_id = unquote(match.group(2)).strip()
            if not episode_id or not _ATTEMPT_ID_RE.fullmatch(attempt_id):
                self._send_error_json(
                    400,
                    "invalid_route",
                    "episode_id must be non-empty and attempt_id must be a positive integer or n.m",
                )
                return
            body = json.dumps(
                {
                    "episode_id": episode_id,
                    "attempt_id": attempt_id,
                    "calls": proxy.calls(episode_id, attempt_id),
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _forward_post(self) -> None:
            if not self._require_auth():
                return
            try:
                episode_id, attempt_id, subpath = _parse_route(self.path, self.headers)
                raw_body = read_request_body(
                    self.headers, self.rfile, max_bytes=proxy._max_request_bytes
                )
            except (_BadRequest, RequestBodyError) as exc:
                self._send_error_json(exc.status, exc.code, str(exc))
                return

            subpath_no_query = subpath.split("?", 1)[0]
            is_responses_endpoint = subpath_no_query == "/v1/responses"
            is_completion_endpoint = subpath_no_query in _MODEL_REWRITE_PATHS
            headers = filter_request_headers(
                self.headers, dropped=_DROPPED_REQUEST_HEADERS
            )
            original_model: str | None = None
            payload: dict[str, Any] | None = None
            responses_wants_stream = False
            responses_custom_tools: frozenset[str] = frozenset()
            has_tools = False
            constrained = False
            upstream_subpath = subpath

            if is_completion_endpoint:
                try:
                    parsed_payload = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_error_json(
                        400, "invalid_json", f"invalid JSON body: {exc}"
                    )
                    return
                if not isinstance(parsed_payload, dict):
                    self._send_error_json(
                        400, "invalid_json", "request JSON body must be an object"
                    )
                    return

                if is_responses_endpoint:
                    try:
                        chat_call = RESPONSES_CODEC.to_chat(
                            parsed_payload, proxy._tool_args
                        )
                    except UnsupportedFeatureError as exc:
                        self._send_error_json(exc.status, exc.code, str(exc))
                        return
                    payload = dict(chat_call.payload)
                    responses_wants_stream = chat_call.wants_stream
                    responses_custom_tools = chat_call.custom_tool_names
                    query_suffix = (
                        "?" + subpath.split("?", 1)[1] if "?" in subpath else ""
                    )
                    upstream_subpath = f"/v1/chat/completions{query_suffix}"
                else:
                    payload = parsed_payload

                original_model = rewrite_model_payload(
                    payload, proxy._served_model, headers
                )
                has_tools = bool(payload.get("tools"))
                constrained = _is_constrained_request(payload)

                pins = proxy._current_sampling_pins()
                if pins is not None:
                    _apply_sampling_pins(
                        payload, pins, default_max_tokens=proxy._default_max_tokens
                    )

                payload["logprobs"] = True
                payload["return_token_ids"] = True
                payload.setdefault("return_tokens_as_token_ids", True)
                forwarded_body = json.dumps(payload).encode("utf-8")
            else:
                forwarded_body = raw_body

            call_seq_raw = (self.headers.get(CALL_SEQ_HEADER) or "").strip()
            try:
                call_seq = int(call_seq_raw) if call_seq_raw else None
            except ValueError:
                call_seq = None

            if proxy._api_key is not None:
                headers["Authorization"] = f"Bearer {proxy._api_key}"
            headers["Content-Length"] = str(len(forwarded_body))

            conn_cls = (
                http.client.HTTPSConnection
                if target.scheme == "https"
                else http.client.HTTPConnection
            )
            upstream = conn_cls(target.hostname, target.port, timeout=proxy._timeout)
            upstream_req_path = _upstream_path(target.path, upstream_subpath)
            try:
                upstream.request(
                    self.command,
                    upstream_req_path,
                    body=forwarded_body,
                    headers=headers,
                )
                answer = upstream.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                upstream.close()
                self._send_error_json(
                    502,
                    "upstream_unreachable",
                    f"upstream policy server error: {exc}",
                )
                return

            try:
                resp_status = answer.status
                resp_reason = answer.reason
                resp_headers = answer.getheaders()
                content_type = (answer.getheader("Content-Type") or "").lower()
                is_streaming = (
                    (payload is not None and bool(payload.get("stream")))
                    or content_type.startswith("text/event-stream")
                )

                if (
                    is_responses_endpoint
                    and 200 <= resp_status < 300
                    and payload is not None
                ):
                    if is_streaming:
                        stream = ChatStream(custom_tool_names=responses_custom_tools)
                        stream_broken = False
                        try:
                            while piece := answer.read1(_PIECE):
                                stream.feed(piece)
                            stream.finish()
                        except (OSError, http.client.HTTPException):
                            stream_broken = True
                        result = stream.result()
                        complete = (not stream_broken) and stream.complete
                        proxy._tool_args.remember_result(result)
                        try:
                            proxy._record_stream_result(
                                episode_id,
                                attempt_id,
                                result,
                                payload,
                                call_seq=call_seq,
                                original_model=original_model,
                                complete=complete,
                                has_tools=has_tools,
                                constrained=constrained,
                            )
                        except ValueError as exc:
                            self._send_error_json(
                                502,
                                "invalid_upstream_response",
                                f"failed to extract token IDs/logprobs: {exc}",
                            )
                            return
                        if stream_broken:
                            self._send_error_json(
                                502,
                                "upstream_unreachable",
                                "upstream stream interrupted during Responses translation",
                            )
                            return
                        resp_model = original_model or str(payload.get("model") or "")
                        if responses_wants_stream:
                            self.send_response(200, "OK")
                            self.send_header("content-type", "text/event-stream")
                            self.send_header("cache-control", "no-cache")
                            self.send_header("connection", "close")
                            self.end_headers()
                            for ev in RESPONSES_CODEC.to_events(result, resp_model):
                                self.wfile.write(ev)
                                self.wfile.flush()
                            self.close_connection = True
                        else:
                            out_bytes = json.dumps(
                                RESPONSES_CODEC.to_json(result, resp_model)
                            ).encode("utf-8")
                            self.send_response(200, "OK")
                            self.send_header("content-type", "application/json")
                            self.send_header("content-length", str(len(out_bytes)))
                            self.send_header("connection", "close")
                            self.end_headers()
                            self.wfile.write(out_bytes)
                            self.close_connection = True
                    else:
                        resp_bytes = answer.read()
                        try:
                            resp_json = json.loads(resp_bytes.decode("utf-8"))
                            if not isinstance(resp_json, Mapping):
                                raise TypeError("upstream response JSON must be an object")
                            proxy._record(
                                episode_id,
                                attempt_id,
                                resp_json,
                                payload,
                                call_seq=call_seq,
                                original_model=original_model,
                                complete=True,
                                has_tools=has_tools,
                                constrained=constrained,
                            )
                            result = chat_result_from_json(
                                resp_json, custom_tool_names=responses_custom_tools
                            )
                        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
                            self._send_error_json(
                                502,
                                "invalid_upstream_response",
                                f"failed to extract token IDs/logprobs: {exc}",
                            )
                            return
                        proxy._tool_args.remember_result(result)
                        resp_model = original_model or str(payload.get("model") or "")
                        out_bytes = json.dumps(
                            RESPONSES_CODEC.to_json(result, resp_model)
                        ).encode("utf-8")
                        self.send_response(200, "OK")
                        self.send_header("content-type", "application/json")
                        self.send_header("content-length", str(len(out_bytes)))
                        self.send_header("connection", "close")
                        self.end_headers()
                        self.wfile.write(out_bytes)
                        self.close_connection = True
                elif (
                    is_completion_endpoint
                    and 200 <= resp_status < 300
                    and payload is not None
                    and not is_streaming
                ):
                    resp_bytes = answer.read()
                    try:
                        resp_json = json.loads(resp_bytes.decode("utf-8"))
                        if not isinstance(resp_json, Mapping):
                            raise ValueError("upstream response JSON must be an object")
                        proxy._record(
                            episode_id,
                            attempt_id,
                            resp_json,
                            payload,
                            call_seq=call_seq,
                            original_model=original_model,
                            complete=True,
                            has_tools=has_tools,
                            constrained=constrained,
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                        self._send_error_json(
                            502,
                            "invalid_upstream_response",
                            f"failed to extract token IDs/logprobs: {exc}",
                        )
                        return

                    self.send_response(resp_status, resp_reason)
                    for key, value in resp_headers:
                        if key.lower() not in _DROPPED_RESPONSE_HEADERS:
                            safe_key = key.replace("\r", "").replace("\n", "")
                            safe_val = value.replace("\r", "").replace("\n", "")
                            self.send_header(safe_key, safe_val)
                    self.send_header("content-length", str(len(resp_bytes)))
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.wfile.write(resp_bytes)
                    self.close_connection = True
                elif (
                    is_completion_endpoint
                    and 200 <= resp_status < 300
                    and payload is not None
                    and is_streaming
                ):
                    stream = ChatStream()
                    disconnected = False
                    self.send_response(resp_status, resp_reason)
                    for key, value in resp_headers:
                        if key.lower() not in _DROPPED_RESPONSE_HEADERS:
                            safe_key = key.replace("\r", "").replace("\n", "")
                            safe_val = value.replace("\r", "").replace("\n", "")
                            self.send_header(safe_key, safe_val)
                    self.send_header("connection", "close")
                    self.end_headers()
                    try:
                        while piece := answer.read1(_PIECE):
                            stream.feed(piece)
                            self.wfile.write(piece)
                            self.wfile.flush()
                        stream.finish()
                    except (OSError, http.client.HTTPException, UnicodeDecodeError):
                        disconnected = True
                    finally:
                        self.close_connection = True
                    result = stream.result()
                    complete = (not disconnected) and stream.complete
                    try:
                        proxy._record_stream_result(
                            episode_id,
                            attempt_id,
                            result,
                            payload,
                            call_seq=call_seq,
                            original_model=original_model,
                            complete=complete,
                            has_tools=has_tools,
                            constrained=constrained,
                        )
                    except ValueError:
                        # Record mismatch as complete=False so the episode is dropped cleanly
                        # rather than silently producing corrupt tokens.
                        proxy._record_stream_result(
                            episode_id,
                            attempt_id,
                            result,
                            payload,
                            call_seq=call_seq,
                            original_model=original_model,
                            complete=False,
                            has_tools=has_tools,
                            constrained=constrained,
                        )
                else:
                    try:
                        stream_upstream_response(self, answer)
                    except OSError:
                        return
                    finally:
                        self.close_connection = True
            except (OSError, http.client.HTTPException) as exc:
                self._send_error_json(
                    502,
                    "upstream_unreachable",
                    f"upstream policy server error: {exc}",
                )
            finally:
                upstream.close()

        do_POST = _forward_post
        do_GET = _handle_get
        do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = (
            _reject_unsupported_method
        )

    return Handler


def _load_capture_rows(
    capture_rows: Iterable[Mapping[str, Any]] | str | Path,
) -> list[dict[str, Any]]:
    if isinstance(capture_rows, (str, Path)):
        path = Path(capture_rows)
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped:
                rows.append(dict(json.loads(stripped)))
        return rows
    return [dict(row) for row in capture_rows]


def _extract_episodes(
    run_episodes: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> Sequence[Mapping[str, Any]]:
    if isinstance(run_episodes, Mapping):
        episodes = run_episodes.get("episodes", [])
        return list(episodes) if isinstance(episodes, Sequence) else []
    return run_episodes


def _episode_attempt_key(ep_or_row: Mapping[str, Any]) -> str:
    return str(
        ep_or_row.get("attempt_id")
        or ep_or_row.get("attempt_number")
        or ep_or_row.get("attempt")
        or ep_or_row.get("scenario_attempt")
        or "1"
    )


def _is_graded_episode(episode: Mapping[str, Any]) -> bool:
    if episode.get("reward") is None:
        return False
    grading = episode.get("grading")
    if isinstance(grading, Mapping):
        return grading.get("graded") is True or grading.get("status") == "graded"
    return True


def build_grpo_batch(
    run_episodes: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    capture_rows: Iterable[Mapping[str, Any]] | str | Path,
) -> dict[str, list[dict[str, Any]]]:
    """Join Path B episode outcomes with captured token IDs and log-probs, grouped by ``task_spec``.

    * Joins on ``(episode_id, attempt_id)``, keeping only the winning attempt reported by the episode
      and ignoring earlier failed/retried attempts.
    * Drops episodes whose ``reward is None`` (or explicitly ungraded) or that have no captured calls.
    * Sorts each episode's calls by ``call_seq`` and keeps each turn's ``(prompt_token_ids,
      completion_token_ids, logprobs)`` separately in ``turns`` without concatenating multi-turn
      completions onto the first prompt.
    """
    calls_by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in _load_capture_rows(capture_rows):
        episode_id = row.get("episode_id")
        if not episode_id:
            continue
        calls_by_key[(str(episode_id), _episode_attempt_key(row))].append(row)

    for key in calls_by_key:
        calls_by_key[key].sort(
            key=lambda item: int(item.get("call_seq") or item.get("call_index") or 0)
        )

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ep in _extract_episodes(run_episodes):
        if not _is_graded_episode(ep):
            continue
        episode_id = ep.get("episode_id") or ep.get("id")
        if not episode_id:
            continue
        attempt_id = _episode_attempt_key(ep)
        calls = calls_by_key.get((str(episode_id), attempt_id), [])
        if not calls:
            continue

        task_spec = str(
            ep.get("task_spec")
            or ep.get("task")
            or ep.get("scenario_key")
            or ep.get("task_id")
            or "default"
        )
        turns: list[dict[str, Any]] = []
        for call in calls:
            p_ids = call.get("prompt_token_ids")
            c_ids = call.get("completion_token_ids")
            lps = call.get("logprobs")
            turns.append(
                {
                    "call_seq": call.get("call_seq") or call.get("call_index"),
                    "prompt_token_ids": [int(t) for t in p_ids]
                    if isinstance(p_ids, list)
                    else None,
                    "completion_token_ids": [int(t) for t in c_ids]
                    if isinstance(c_ids, list)
                    else None,
                    "logprobs": [float(lp) for lp in lps]
                    if isinstance(lps, list)
                    else None,
                }
            )
        first_turn = turns[0]
        attempt_val: int | str = int(attempt_id) if attempt_id.isdigit() else attempt_id
        grouped[task_spec].append(
            {
                "episode_id": str(episode_id),
                "attempt_id": attempt_id,
                "attempt": attempt_val,
                "task_spec": task_spec,
                "reward": float(ep["reward"]),
                "calls": calls,
                "turns": turns,
                "prompt_token_ids": first_turn["prompt_token_ids"],
                "completion_token_ids": first_turn["completion_token_ids"],
                "logprobs": first_turn["logprobs"],
            }
        )

    return dict(grouped)


def _extract_tasks(prompts: Sequence[Any]) -> list[str]:
    tasks: list[str] = []
    for item in prompts:
        if isinstance(item, Mapping):
            task = item.get("task") or item.get("task_spec")
            if task is not None and str(task):
                tasks.append(str(task))
        elif isinstance(item, str) and item:
            tasks.append(item)
    return tasks


def _call_tokens_and_logprobs(
    call: Mapping[str, Any],
) -> tuple[list[int], list[int], list[float]]:
    raw_p = (
        call["prompt_token_ids"]
        if "prompt_token_ids" in call
        else call.get("prompt_ids", [])
    )
    raw_c = (
        call["completion_token_ids"]
        if "completion_token_ids" in call
        else call.get("completion_ids", [])
    )
    raw_lps = call.get("logprobs", [])
    p_ids = [int(x) for x in raw_p]
    c_ids = [int(x) for x in raw_c]
    lps = [float(x) for x in raw_lps]
    if len(c_ids) != len(lps):
        raise ValueError(
            f"completion_token_ids length ({len(c_ids)}) != logprobs length ({len(lps)})"
        )
    return p_ids, c_ids, lps


def _pick_best_branch(rows: Sequence[TokenTrace]) -> TokenTrace | None:
    best: TokenTrace | None = None
    best_key: tuple[int, int] = (0, -1)
    for row in rows:
        trainable = sum(row.mask)
        if trainable <= 0:
            continue
        key = (trainable, len(row.completion_ids))
        if key > best_key:
            best_key = key
            best = row
    return best


def join_path_b_rollouts(
    episodes: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    proxy: PolicyCaptureProxy | None = None,
    *,
    expected_tasks: Sequence[str] | None = None,
    trials: int = 1,
    pad_id: int = 0,
) -> dict[str, list[Any]]:
    """Join Path B episode rewards with captured ``PolicyCaptureProxy`` token/logprob calls.

    * Emits ONE sample per graded episode using :func:`branches_from_calls` (exact prefix-tree
      joining — never partial-prefix splicing). When an episode forks into multiple exact rows,
      emits the row with the most trainable tokens.
    * When ``proxy`` is supplied and the episode reports ``policy_calls``, drops episodes whose
      complete captured call count differs from ``policy_calls`` (``capture_incomplete``).
    * When ``expected_tasks`` is given (e.g. from ``rollout_func``), ungraded or missing episodes
      are emitted as single-token pad rows (``[pad_id]`` / ``[0.0]`` / ``[0]``) with ``reward=None``
      so sample count stays aligned with ``expected_tasks`` and ``trials`` and TRL masks the pad
      rows via ``unscorable_mask``.
    """
    episode_list = list(
        episodes.get("episodes") or () if isinstance(episodes, Mapping) else episodes
    )
    prompt_ids: list[list[int]] = []
    completion_ids: list[list[int]] = []
    logprobs: list[list[float]] = []
    env_mask: list[list[int]] = []
    rewards: list[float | None] = []
    dropped_fractions: list[float] = []

    def _emit_episode(ep: Mapping[str, Any]) -> bool:
        if not _is_graded_episode(ep):
            return False
        reward = float(ep["reward"])
        calls = ep.get("model_calls")
        from_proxy = False
        if not calls and proxy is not None and ep.get("episode_id"):
            calls = proxy.calls(str(ep["episode_id"]), _episode_attempt_key(ep))
            from_proxy = True
        if not calls:
            return False

        complete_calls = [c for c in calls if c.get("complete") is not False]
        expected_policy_calls = ep.get("policy_calls")
        if (
            from_proxy
            and expected_policy_calls is not None
            and len(complete_calls) != int(expected_policy_calls)
        ):
            return False

        rows = branches_from_calls(calls)
        best = _pick_best_branch(rows)
        if best is None:
            return False

        total_trainable = sum(sum(r.mask) for r in rows)
        kept_trainable = sum(best.mask)
        dropped_frac = (
            max(0.0, float(total_trainable - kept_trainable) / float(total_trainable))
            if total_trainable > 0
            else 0.0
        )
        if dropped_frac > 0.10:
            logger.warning(
                "Path B sync rollout dropped %.1f%% of trainable tokens across %d branches "
                "(episode=%s); use FutureAgiAsyncRolloutLoop to train on all branches.",
                dropped_frac * 100.0,
                len(rows),
                ep.get("episode_id"),
            )

        ep_completion_ids = list(best.completion_ids)
        ep_logprobs = list(best.logprobs)
        ep_env_mask = list(best.mask)
        if not (len(ep_completion_ids) == len(ep_logprobs) == len(ep_env_mask)):
            raise ValueError(
                "joined episode length mismatch: "
                f"completion_ids={len(ep_completion_ids)}, "
                f"logprobs={len(ep_logprobs)}, env_mask={len(ep_env_mask)}"
            )
        prompt_ids.append(list(best.prompt_ids))
        completion_ids.append(ep_completion_ids)
        logprobs.append(ep_logprobs)
        env_mask.append(ep_env_mask)
        rewards.append(reward)
        dropped_fractions.append(dropped_frac)
        return True

    if expected_tasks is not None:
        by_task: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        unkeyed: list[Mapping[str, Any]] = []
        for ep in episode_list:
            task = (
                ep.get("task_spec")
                or ep.get("task")
                or ep.get("scenario_key")
                or ep.get("task_id")
            )
            if task is not None:
                by_task[str(task)].append(ep)
            else:
                unkeyed.append(ep)
        task_cursors: Counter[str] = Counter()
        unkeyed_cursor = 0
        for task in expected_tasks:
            task_eps = by_task.get(task)
            for _ in range(trials):
                if task_eps is not None:
                    idx = task_cursors[task]
                    task_cursors[task] = idx + 1
                    ep = task_eps[idx] if idx < len(task_eps) else None
                else:
                    idx = unkeyed_cursor
                    unkeyed_cursor += 1
                    ep = unkeyed[idx] if idx < len(unkeyed) else None
                if ep is None or not _emit_episode(ep):
                    prompt_ids.append([pad_id])
                    completion_ids.append([pad_id])
                    logprobs.append([0.0])
                    env_mask.append([0])
                    rewards.append(None)
    else:
        for ep in episode_list:
            _emit_episode(ep)

    join_path_b_rollouts.last_dropped_token_fraction = (  # type: ignore[attr-defined]
        sum(dropped_fractions) / len(dropped_fractions) if dropped_fractions else 0.0
    )
    return {
        "prompt_ids": prompt_ids,
        "completion_ids": completion_ids,
        "logprobs": logprobs,
        "env_mask": env_mask,
        "rewards": rewards,
    }


def _validate_public_https_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(
            "policy_base_url must be a public https:// URL (e.g. a tunnel URL to the proxy), "
            f"got {url!r}"
        )
    return url.rstrip("/")


class PathBRolloutFunc(Protocol):
    """TRL-compatible rollout callable that tracks started Path B run IDs."""

    run_ids: list[str]
    last_run_id: str | None

    def set_labels(
        self,
        *,
        training_run: str | None = None,
        round: int | None = None,
        checkpoint: str | None = None,
    ) -> None: ...

    def __call__(
        self, prompts: Sequence[Any] = (), trainer: Any = None, **_: Any
    ) -> dict[str, list[Any]]: ...


def make_path_b_rollout_func(
    environment: str,
    *,
    proxy: PolicyCaptureProxy | None = None,
    policy_base_url: str | None = None,
    policy_api_key: str | None = None,
    url_mode: str = "path",
    trials: int = 1,
    poll_interval: float = 2.0,
    timeout: float = 1800.0,
    training_run: str | None = None,
    checkpoint: str | None = None,
    sdk_options: Mapping[str, Any] | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Any = None,
    start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
    run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> PathBRolloutFunc:
    """Build a TRL-compatible ``rollout_func(prompts, trainer)`` for Path B hosted-agent runs.

    Exposes ``run_ids`` (started run IDs in call order) and ``last_run_id`` (most recently
    started run ID, initially ``None``) on the returned callable.

    With ``training_run`` every hosted run it starts carries that label and a ``round`` (the trainer's
    ``state.global_step``, or the number of runs started so far when there is no trainer), so the steps of one
    training show as one run. ``checkpoint`` is sent when set; change any of them between steps with
    ``set_labels(...)`` on the returned callable.
    """
    if url_mode not in ("path", "header"):
        raise ValueError("url_mode must be 'path' or 'header'")
    sdk._check_wait_interval(poll_interval, sleep_fn)
    raw_policy_url = (
        policy_base_url
        if policy_base_url is not None
        else (proxy.public_url if proxy is not None else None)
    )
    if raw_policy_url is None:
        raise ValueError(
            "policy_base_url (or proxy.public_url) must be provided as a public https:// URL; "
            "the proxy's loopback http://127.0.0.1 URL cannot be used for /runs"
        )
    effective_policy_url = _validate_public_https_url(raw_policy_url)
    effective_policy_api_key: str = (
        policy_api_key
        if policy_api_key is not None
        else (proxy.inbound_api_key if proxy is not None else "")
    )
    if not effective_policy_api_key:
        raise ValueError(
            "policy_api_key must be provided when proxy is None"
        )
    options = dict(sdk_options or {})
    effective_base_url = base_url if base_url is not None else options.get("base_url")
    effective_api_key = api_key if api_key is not None else options.get("api_key")
    effective_secret_key = (
        secret_key if secret_key is not None else options.get("secret_key")
    )
    effective_transport = (
        transport if transport is not None else options.get("transport")
    )
    start_run_options = {
        k: v
        for k, v in options.items()
        if k not in {"base_url", "api_key", "secret_key", "transport"}
    }

    class _RolloutFunc:
        # Tells ``trainer_adapters.trl.GRPOTrainer`` this rollout is ours, so it keeps each batch on ``last_rollout``.
        _alk_rollout = True

        def __init__(self) -> None:
            self.run_ids: list[str] = []
            self.last_run_id: str | None = None
            # ``FutureAGILabels`` binds to this, as it does to an environment class's.
            self._label_state = LabelState()
            self.set_labels(training_run=training_run, checkpoint=checkpoint)

        def set_labels(
            self,
            *,
            training_run: str | None = None,
            round: int | None = None,
            checkpoint: str | None = None,
        ) -> None:
            """Change the labels the next hosted run carries; ``None`` leaves one as it is."""
            self._label_state.set_labels(training_run=training_run, round=round, checkpoint=checkpoint)

        def _labels(self, trainer: Any) -> dict[str, Any]:
            """This call's labels: none without a training run; the round defaults to the trainer's step."""
            labels = self._label_state.as_kwargs()
            if "training_run" not in labels:
                return {}
            if "round" not in labels:
                step = getattr(getattr(trainer, "state", None), "global_step", None)
                labels["round"] = step if type(step) is int else len(self.run_ids)
            return labels

        def __call__(
            self, prompts: Sequence[Any] = (), trainer: Any = None, **_: Any
        ) -> dict[str, list[Any]]:
            if proxy is not None:
                proxy.clear()
            prompt_tasks = _extract_tasks(prompts)
            tasks = list(dict.fromkeys(prompt_tasks))
            unique_tasks = tasks or None
            num_generations = getattr(getattr(trainer, "args", None), "num_generations", None)
            if num_generations is not None:
                effective_trials = int(num_generations)
            elif (
                tasks
                and len(prompt_tasks) > len(tasks)
                and len(prompt_tasks) % len(tasks) == 0
            ):
                per_task = len(prompt_tasks) // len(tasks)
                counts = Counter(prompt_tasks)
                effective_trials = (
                    per_task if all(counts[t] == per_task for t in tasks) else trials
                )
            else:
                effective_trials = trials

            labels = self._labels(trainer)
            if start_run_fn is not None:
                run = start_run_fn(
                    environment,
                    policy={
                        "base_url": effective_policy_url,
                        "api_key": effective_policy_api_key,
                        "url_mode": url_mode,
                    },
                    tasks=unique_tasks,
                    trials=effective_trials,
                    **labels,
                )
            else:
                run = sdk.start_run(
                    environment,
                    policy_base_url=effective_policy_url,
                    policy_api_key=effective_policy_api_key,
                    policy_url_mode=url_mode,
                    tasks=unique_tasks,
                    trials=effective_trials,
                    base_url=effective_base_url,
                    api_key=effective_api_key,
                    secret_key=effective_secret_key,
                    transport=effective_transport,
                    **{**start_run_options, **labels},
                )
            run_id = str(run["run_id"])
            self.run_ids.append(run_id)
            self.last_run_id = run_id
            # One poller and one set of end states with ``sdk.wait_for_run``; ``run_episodes_fn`` only swaps the read.
            resp = sdk._poll(
                (lambda: run_episodes_fn(run_id))
                if run_episodes_fn is not None
                else lambda: sdk.run_episodes(
                    run_id,
                    base_url=effective_base_url,
                    api_key=effective_api_key,
                    secret_key=effective_secret_key,
                    transport=effective_transport,
                ),
                lambda state: state in sdk.RUN_TERMINAL_STATES,
                what=f"Path B run {run_id}",
                poll_interval=poll_interval,
                timeout=timeout,
                sleep=sleep_fn or time.sleep,
            )
            join_trials = (
                1
                if (
                    prompt_tasks
                    and effective_trials > 1
                    and len(prompt_tasks) == len(tasks) * effective_trials
                )
                else effective_trials
            )
            tokenizer = getattr(trainer, "_tokenizer", None) or getattr(
                trainer, "processing_class", None
            )
            return join_path_b_rollouts(
                resp,
                proxy,
                expected_tasks=prompt_tasks if prompt_tasks else None,
                trials=join_trials,
                pad_id=resolve_pad_id(tokenizer),
            )

    return _RolloutFunc()


__all__ = [
    "ATTEMPT_HEADER",
    "ATTEMPT_ID_HEADER",
    "CALL_SEQ_HEADER",
    "EPISODE_HEADER",
    "ORIGINAL_MODEL_HEADER",
    "PathBRolloutFunc",
    "PolicyCaptureProxy",
    "build_grpo_batch",
    "join_path_b_rollouts",
    "make_path_b_rollout_func",
]
