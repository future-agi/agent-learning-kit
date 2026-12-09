"""In-process OpenAI-compatible HTTP proxy that captures vLLM token IDs and logprobs for Path B RL."""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import trainer as sdk

EPISODE_HEADER = "X-FI-Episode-Id"
ATTEMPT_HEADER = "X-FI-Attempt-Number"
ATTEMPT_ID_HEADER = "X-FI-Attempt-Id"
CALL_SEQ_HEADER = "X-FI-Call-Seq"
ORIGINAL_MODEL_HEADER = "X-FI-Original-Model"

_PREFIX = "/v1"
_MAX_REQUEST_BYTES = 32 * 1024 * 1024
_MAX_CHUNK_LINE = 65537
_HEX_SIZE = re.compile(rb"[0-9a-fA-F]+")
_PATH_MODE_RE = re.compile(r"^(?:/v1)?/(?:fi|policy)/([^/]+)/([^/]+)(/v1(?:/.*)?)$")
_ATTEMPT_ID_RE = re.compile(r"^[1-9]\d*(?:\.[1-9]\d*)?$")
_MODEL_REWRITE_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/responses",
    }
)
_TERMINAL_RUN_STATES = frozenset(
    {"completed", "complete", "failed", "cancelled", "canceled", "stopped", "error"}
)

_DROPPED_REQUEST_HEADERS = frozenset(
    {
        "host",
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
_DROPPED_RESPONSE_HEADERS = frozenset(
    {"content-length", "transfer-encoding", "connection", "keep-alive"}
)


class _BadRequest(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _read_chunked_body(rfile: Any, *, max_bytes: int) -> bytes:
    """Decode an HTTP/1.1 chunked request body up to ``max_bytes``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        line = rfile.readline(_MAX_CHUNK_LINE)
        if not line or not line.endswith(b"\n"):
            raise _BadRequest("invalid_body", "malformed chunk size line")
        size_part = line.rstrip(b"\r\n").split(b";", 1)[0].strip()
        if not _HEX_SIZE.fullmatch(size_part):
            raise _BadRequest("invalid_body", "invalid chunk size")
        chunk_size = int(size_part, 16)
        if chunk_size == 0:
            while True:
                trailer = rfile.readline(_MAX_CHUNK_LINE)
                if not trailer or not trailer.endswith(b"\n"):
                    raise _BadRequest("invalid_body", "malformed chunk trailer")
                if trailer in (b"\r\n", b"\n"):
                    break
            break
        if total + chunk_size > max_bytes:
            raise _BadRequest(
                "payload_too_large",
                f"request body exceeds {max_bytes} bytes",
                status=413,
            )
        data = rfile.read(chunk_size)
        if len(data) != chunk_size:
            raise _BadRequest("invalid_body", "incomplete chunk data")
        terminator = rfile.readline(3)
        if terminator not in (b"\r\n", b"\n"):
            raise _BadRequest("invalid_body", "missing chunk terminator")
        chunks.append(data)
        total += chunk_size
    return b"".join(chunks)


def _read_request_body(headers: Any, rfile: Any, *, max_bytes: int) -> bytes:
    """Read either chunked or Content-Length-framed request body."""
    transfer_encodings = [
        token.strip().lower()
        for header_value in (headers.get_all("transfer-encoding") or [])
        for token in header_value.split(",")
        if token.strip()
    ]
    if transfer_encodings:
        if transfer_encodings != ["chunked"]:
            raise _BadRequest(
                "unsupported_transfer_encoding",
                "only chunked transfer-encoding is supported",
            )
        return _read_chunked_body(rfile, max_bytes=max_bytes)

    lengths = headers.get_all("content-length") or []
    if len({value.strip() for value in lengths}) > 1:
        raise _BadRequest(
            "invalid_content_length", "conflicting content-length headers"
        )
    if lengths:
        try:
            size = int(lengths[0].strip())
        except ValueError as exc:
            raise _BadRequest(
                "invalid_content_length",
                "content-length must be a non-negative integer",
            ) from exc
        if size < 0:
            raise _BadRequest(
                "invalid_content_length",
                "content-length must be a non-negative integer",
            )
        if size > max_bytes:
            raise _BadRequest(
                "payload_too_large",
                f"request body exceeds {max_bytes} bytes",
                status=413,
            )
    else:
        size = 0
    body = rfile.read(size) if size else b""
    if len(body) != size:
        raise _BadRequest(
            "incomplete_body",
            "request body ended before content-length bytes",
        )
    return body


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


def _extract_call_record(
    resp: Mapping[str, Any],
    *,
    request_payload: Mapping[str, Any],
    attempt_id: str,
    call_index: int,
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
    return {
        "call_index": call_index,
        "attempt_id": attempt_id,
        "attempt_number": attempt_val,
        "model": resp.get("model") or request_payload.get("model"),
        "prompt_token_ids": prompt_token_ids,
        "completion_token_ids": completion_token_ids,
        "logprobs": logprobs,
        "finish_reason": choice0.get("finish_reason"),
    }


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
        public_url: str | None = None,
        timeout: float = 60.0,
        max_request_bytes: int = _MAX_REQUEST_BYTES,
        max_records: int = 10000,
    ) -> None:
        target = urlsplit(upstream_base_url.rstrip("/"))
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("upstream_base_url must be an absolute http(s) URL")
        if max_request_bytes < 1:
            raise ValueError("max_request_bytes must be positive")
        if max_records < 1:
            raise ValueError("max_records must be positive")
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
        self._timeout = timeout
        self._max_request_bytes = max_request_bytes
        self._max_records = max_records
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._flat_records: deque[dict[str, Any]] = deque(maxlen=max_records)
        self._total_bucket_records = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.start()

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
        server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        server.daemon_threads = True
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

    def _record(
        self,
        episode_id: str,
        attempt_id: str,
        resp: Mapping[str, Any],
        request_payload: Mapping[str, Any],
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
            record = _extract_call_record(
                resp,
                request_payload=request_payload,
                attempt_id=attempt_id,
                call_index=len(bucket),
            )
            if original_model is not None:
                record["original_model"] = original_model
            bucket.append(record)
            self._total_bucket_records += 1
            attempt_val: int | str = int(attempt_id) if attempt_id.isdigit() else attempt_id
            flat_row: dict[str, Any] = {
                "episode_id": episode_id,
                "attempt_id": attempt_id,
                "attempt": attempt_val,
                "call_seq": call_seq if call_seq is not None else len(bucket),
                "prompt_token_ids": record["prompt_token_ids"],
                "completion_token_ids": record["completion_token_ids"],
                "logprobs": record["logprobs"],
                "model": record["model"],
            }
            if original_model is not None:
                flat_row["original_model"] = original_model
            self._flat_records.append(flat_row)
            if self._log_path is not None:
                self._log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(flat_row) + "\n")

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

        def _forward_post(self) -> None:
            try:
                episode_id, attempt_id, subpath = _parse_route(self.path, self.headers)
                raw_body = _read_request_body(
                    self.headers, self.rfile, max_bytes=proxy._max_request_bytes
                )
            except _BadRequest as exc:
                self._send_error_json(exc.status, exc.code, str(exc))
                return

            subpath_no_query = subpath.split("?", 1)[0]
            is_completion_endpoint = subpath_no_query in _MODEL_REWRITE_PATHS
            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in _DROPPED_REQUEST_HEADERS
            }
            original_model: str | None = None
            payload: dict[str, Any] | None = None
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
                payload = parsed_payload
                if proxy._served_model is not None:
                    raw_model = payload.get("model")
                    if isinstance(raw_model, str) and raw_model:
                        original_model = raw_model
                        headers[ORIGINAL_MODEL_HEADER] = raw_model
                    payload["model"] = proxy._served_model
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
            upstream_req_path = _upstream_path(target.path, subpath)
            try:
                upstream.request(
                    self.command,
                    upstream_req_path,
                    body=forwarded_body,
                    headers=headers,
                )
                answer = upstream.getresponse()
                resp_bytes = answer.read()
                resp_headers = answer.getheaders()
                resp_status = answer.status
                resp_reason = answer.reason
            except (OSError, http.client.HTTPException) as exc:
                self._send_error_json(
                    502,
                    "upstream_unreachable",
                    f"upstream policy server error: {exc}",
                )
                return
            finally:
                upstream.close()

            if is_completion_endpoint and 200 <= resp_status < 300 and payload is not None:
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
                    self.send_header(key, value)
            self.send_header("content-length", str(len(resp_bytes)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(resp_bytes)
            self.close_connection = True

        do_POST = _forward_post  # noqa: N815 - BaseHTTPRequestHandler API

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


def _env_observation_tokens(
    prev_prompt_ids: list[int],
    prev_completion_ids: list[int],
    cur_prompt_ids: list[int],
) -> list[int]:
    prev_prefix = prev_prompt_ids + prev_completion_ids
    if (
        len(cur_prompt_ids) >= len(prev_prefix)
        and cur_prompt_ids[: len(prev_prefix)] == prev_prefix
    ):
        return cur_prompt_ids[len(prev_prefix) :]
    # Fallback when chat templates or tokenization slightly alter the shared prefix:
    # strip only the longest common prefix so we do not duplicate earlier turns.
    lcp = 0
    limit = min(len(prev_prefix), len(cur_prompt_ids))
    while lcp < limit and prev_prefix[lcp] == cur_prompt_ids[lcp]:
        lcp += 1
    return cur_prompt_ids[lcp:]


def join_path_b_rollouts(
    episodes: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    proxy: PolicyCaptureProxy | None = None,
    *,
    expected_tasks: Sequence[str] | None = None,
    trials: int = 1,
) -> dict[str, list[Any]]:
    """Join Path B episode rewards with captured ``PolicyCaptureProxy`` token/logprob calls.

    * Emits ONE sample per graded episode. For multi-turn episodes, turn 0's prompt is kept as
      ``prompt_ids`` and subsequent inter-turn environment observation tokens are spliced into
      ``completion_ids`` with ``0`` in ``env_mask`` and ``0.0`` in ``logprobs``, while model
      completion tokens carry ``1`` in ``env_mask`` and their captured ``logprobs``.
    * When ``expected_tasks`` is given (e.g. from ``rollout_func``), ungraded or missing episodes
      are emitted as empty sequences with ``reward=None`` so sample count stays aligned with
      ``expected_tasks`` and ``trials`` and TRL masks the pad rows via ``unscorable_mask``.
    """
    episode_list = list(
        episodes.get("episodes") or () if isinstance(episodes, Mapping) else episodes
    )
    prompt_ids: list[list[int]] = []
    completion_ids: list[list[int]] = []
    logprobs: list[list[float]] = []
    env_mask: list[list[int]] = []
    rewards: list[float | None] = []

    def _emit_episode(ep: Mapping[str, Any]) -> bool:
        if not _is_graded_episode(ep):
            return False
        reward = float(ep["reward"])
        calls = ep.get("model_calls")
        if not calls and proxy is not None and ep.get("episode_id"):
            calls = proxy.calls(str(ep["episode_id"]), _episode_attempt_key(ep))
        if not calls:
            return False
        sorted_calls = sorted(
            calls,
            key=lambda item: int(item.get("call_seq") or item.get("call_index") or 0),
        )
        p0_ids, c0_ids, c0_lps = _call_tokens_and_logprobs(sorted_calls[0])
        ep_completion_ids: list[int] = list(c0_ids)
        ep_logprobs: list[float] = list(c0_lps)
        ep_env_mask: list[int] = [1] * len(c0_ids)
        prev_p_ids, prev_c_ids = p0_ids, c0_ids

        for call in sorted_calls[1:]:
            pi_ids, ci_ids, ci_lps = _call_tokens_and_logprobs(call)
            obs_ids = _env_observation_tokens(prev_p_ids, prev_c_ids, pi_ids)
            if obs_ids:
                ep_completion_ids.extend(obs_ids)
                ep_logprobs.extend([0.0] * len(obs_ids))
                ep_env_mask.extend([0] * len(obs_ids))
            ep_completion_ids.extend(ci_ids)
            ep_logprobs.extend(ci_lps)
            ep_env_mask.extend([1] * len(ci_ids))
            prev_p_ids, prev_c_ids = pi_ids, ci_ids

        if not (len(ep_completion_ids) == len(ep_logprobs) == len(ep_env_mask)):
            raise ValueError(
                "joined episode length mismatch: "
                f"completion_ids={len(ep_completion_ids)}, "
                f"logprobs={len(ep_logprobs)}, env_mask={len(ep_env_mask)}"
            )
        prompt_ids.append(p0_ids)
        completion_ids.append(ep_completion_ids)
        logprobs.append(ep_logprobs)
        env_mask.append(ep_env_mask)
        rewards.append(reward)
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
                    prompt_ids.append([])
                    completion_ids.append([])
                    logprobs.append([])
                    env_mask.append([])
                    rewards.append(None)
    else:
        for ep in episode_list:
            _emit_episode(ep)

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


def make_path_b_rollout_func(
    environment: str,
    *,
    proxy: PolicyCaptureProxy | None = None,
    policy_base_url: str | None = None,
    policy_api_key: str = "fi-path-b",
    url_mode: str = "path",
    trials: int = 1,
    poll_interval: float = 2.0,
    timeout: float = 1800.0,
    sdk_options: Mapping[str, Any] | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Any = None,
    start_run_fn: Callable[..., Mapping[str, Any]] | None = None,
    run_episodes_fn: Callable[[str], Mapping[str, Any]] | None = None,
) -> Callable[..., dict[str, list[Any]]]:
    """Build a TRL-compatible ``rollout_func(prompts, trainer)`` for Path B hosted-agent runs."""
    if url_mode not in ("path", "header"):
        raise ValueError("url_mode must be 'path' or 'header'")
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
    options = dict(sdk_options or {})

    def rollout_func(
        prompts: Sequence[Any] = (), trainer: Any = None, **_: Any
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

        if start_run_fn is not None:
            run = start_run_fn(
                environment,
                policy={
                    "base_url": effective_policy_url,
                    "api_key": policy_api_key,
                    "url_mode": url_mode,
                },
                tasks=unique_tasks,
                trials=effective_trials,
            )
        else:
            run = sdk.start_run(
                environment,
                policy_base_url=effective_policy_url,
                policy_api_key=policy_api_key,
                policy_url_mode=url_mode,
                tasks=unique_tasks,
                trials=effective_trials,
                base_url=base_url,
                api_key=api_key,
                secret_key=secret_key,
                transport=transport,
                **options,
            )
        run_id = str(run["run_id"])
        deadline = time.monotonic() + timeout
        while True:
            if run_episodes_fn is not None:
                resp = run_episodes_fn(run_id)
            else:
                resp = sdk.run_episodes(
                    run_id,
                    base_url=base_url,
                    api_key=api_key,
                    secret_key=secret_key,
                    transport=transport,
                    **options,
                )
            state = str(resp.get("state") or resp.get("status") or "").lower()
            if state in _TERMINAL_RUN_STATES or resp.get("done") is True:
                join_trials = (
                    1
                    if (
                        prompt_tasks
                        and effective_trials > 1
                        and len(prompt_tasks) == len(tasks) * effective_trials
                    )
                    else effective_trials
                )
                return join_path_b_rollouts(
                    resp,
                    proxy,
                    expected_tasks=prompt_tasks if prompt_tasks else None,
                    trials=join_trials,
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Path B run {run_id!r} did not finish within {timeout}s"
                )
            time.sleep(poll_interval)

    return rollout_func


__all__ = [
    "ATTEMPT_HEADER",
    "ATTEMPT_ID_HEADER",
    "CALL_SEQ_HEADER",
    "EPISODE_HEADER",
    "ORIGINAL_MODEL_HEADER",
    "PolicyCaptureProxy",
    "build_grpo_batch",
    "join_path_b_rollouts",
    "make_path_b_rollout_func",
]
