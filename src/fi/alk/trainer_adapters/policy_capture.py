"""In-process OpenAI-compatible HTTP proxy that captures vLLM token IDs and logprobs for Path B RL."""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import trainer as sdk

EPISODE_HEADER = "X-FI-Episode-Id"
ATTEMPT_HEADER = "X-FI-Attempt-Number"
CALL_SEQ_HEADER = "X-FI-Call-Seq"
ATTEMPT_ID_HEADER = "X-FI-Attempt-Id"

_PREFIX = "/v1"
_MAX_REQUEST_BYTES = 32 * 1024 * 1024
_MAX_CHUNK_LINE = 65537
_HEX_SIZE = re.compile(rb"[0-9a-fA-F]+")
_PATH_MODE_RE = re.compile(r"^(?:/v1)?/(?:fi|policy)/([^/]+)/(\d+)(/v1(?:/.*)?)$")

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


def _parse_route(raw_path: str, headers: Any) -> tuple[str, int, str]:
    """Parse either path-mode ``/fi/<ep>/<att>/v1/...`` or header-mode ``/v1/...``."""
    parsed = urlsplit(raw_path)
    match = _PATH_MODE_RE.match(parsed.path)
    if match is not None:
        episode_id = unquote(match.group(1)).strip()
        attempt = int(match.group(2))
        if not episode_id or attempt < 1:
            raise _BadRequest(
                "invalid_route", "episode_id must be non-empty and attempt >= 1"
            )
        subpath = match.group(3)
    else:
        if parsed.path != _PREFIX and not parsed.path.startswith(_PREFIX + "/"):
            raise _BadRequest(
                "not_found",
                f"proxy serves {_PREFIX}/... or /fi/<episode_id>/<attempt>{_PREFIX}/...",
                status=404,
            )
        episode_id = (headers.get(EPISODE_HEADER) or "").strip()
        if not episode_id:
            raise _BadRequest(
                "missing_episode_id",
                f"missing {EPISODE_HEADER} header",
            )
        attempt_raw = (headers.get(ATTEMPT_HEADER) or "").strip()
        if attempt_raw:
            try:
                attempt = int(attempt_raw)
            except ValueError as exc:
                raise _BadRequest(
                    "invalid_attempt",
                    f"{ATTEMPT_HEADER} must be a positive integer",
                ) from exc
            if attempt < 1:
                raise _BadRequest(
                    "invalid_attempt",
                    f"{ATTEMPT_HEADER} must be >= 1",
                )
        else:
            attempt = 1
        subpath = parsed.path

    if parsed.query:
        subpath = f"{subpath}?{parsed.query}"
    return episode_id, attempt, subpath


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
    attempt: int,
    call_index: int,
    attempt_id: str | None = None,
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
    record = {
        "call_index": call_index,
        "attempt_number": attempt,
        "model": resp.get("model") or request_payload.get("model"),
        "prompt_token_ids": prompt_token_ids,
        "completion_token_ids": completion_token_ids,
        "logprobs": logprobs,
        "finish_reason": choice0.get("finish_reason"),
    }
    if attempt_id is not None:
        record["attempt_id"] = attempt_id
    return record


class PolicyCaptureProxy:
    """In-process OpenAI-compatible proxy that injects ``logprobs`` + ``return_token_ids``
    and records token IDs/logprobs keyed by ``(episode_id, attempt_number)``.
    """

    def __init__(
        self,
        upstream_base_url: str,
        *,
        served_model: str | None = None,
        log_path: str | Path | None = None,
        api_key: str | None = None,
        timeout: float = 60.0,
        max_request_bytes: int = _MAX_REQUEST_BYTES,
    ) -> None:
        target = urlsplit(upstream_base_url.rstrip("/"))
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("upstream_base_url must be an absolute http(s) URL")
        if max_request_bytes < 1:
            raise ValueError("max_request_bytes must be positive")
        self._target = target
        self._served_model = served_model
        self._log_path = Path(log_path) if log_path is not None else None
        self._api_key = api_key
        self._timeout = timeout
        self._max_request_bytes = max_request_bytes
        self._lock = threading.Lock()
        self._records: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._flat_records: list[dict[str, Any]] = []
        self._records_by_attempt_id: dict[str, list[dict[str, Any]]] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.start()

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
        attempt: int,
        resp: Mapping[str, Any],
        request_payload: Mapping[str, Any],
        *,
        call_seq: int | None = None,
        attempt_id: str | None = None,
    ) -> None:
        key = (episode_id, attempt)
        with self._lock:
            bucket = self._records.setdefault(key, [])
            record = _extract_call_record(
                resp,
                request_payload=request_payload,
                attempt=attempt,
                call_index=len(bucket),
                attempt_id=attempt_id,
            )
            bucket.append(record)
            flat_row = {
                "episode_id": episode_id,
                "attempt": attempt,
                "call_seq": call_seq if call_seq is not None else len(bucket),
                "prompt_token_ids": record["prompt_token_ids"],
                "completion_token_ids": record["completion_token_ids"],
                "logprobs": record["logprobs"],
                "model": record["model"],
            }
            if attempt_id is not None:
                flat_row["attempt_id"] = attempt_id
            self._flat_records.append(flat_row)
            if attempt_id is not None:
                self._records_by_attempt_id.setdefault(attempt_id, []).append(record)
            if self._log_path is not None:
                self._log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(flat_row) + "\n")

    def records(self) -> list[dict[str, Any]]:
        """Return all captured call rows as flat dicts."""
        with self._lock:
            return [dict(row) for row in self._flat_records]

    def calls(self, episode_id: str, attempt: int = 1) -> list[dict[str, Any]]:
        """Return captured call records for ``(episode_id, attempt)``."""
        with self._lock:
            return list(self._records.get((episode_id, int(attempt)), ()))

    def calls_for_attempt_id(self, attempt_id: str) -> list[dict[str, Any]]:
        """Return captured call records for ``X-FI-Attempt-Id``."""
        with self._lock:
            return list(self._records_by_attempt_id.get(attempt_id, ()))

    def all_calls(self) -> dict[tuple[str, int], list[dict[str, Any]]]:
        """Return a copy of all captured call records keyed by ``(episode_id, attempt)``."""
        with self._lock:
            return {key: list(records) for key, records in self._records.items()}

    def clear(self) -> None:
        """Clear all captured call records."""
        with self._lock:
            self._records.clear()
            self._flat_records.clear()
            self._records_by_attempt_id.clear()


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
                episode_id, attempt, subpath = _parse_route(self.path, self.headers)
                attempt_id = (self.headers.get(ATTEMPT_ID_HEADER) or "").strip() or None
                raw_body = _read_request_body(
                    self.headers, self.rfile, max_bytes=proxy._max_request_bytes
                )
            except _BadRequest as exc:
                self._send_error_json(exc.status, exc.code, str(exc))
                return

            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_error_json(400, "invalid_json", f"invalid JSON body: {exc}")
                return
            if not isinstance(payload, dict):
                self._send_error_json(
                    400, "invalid_json", "request JSON body must be an object"
                )
                return

            if proxy._served_model is not None:
                payload["model"] = proxy._served_model
            payload["logprobs"] = True
            payload["return_token_ids"] = True
            payload.setdefault("return_tokens_as_token_ids", True)
            forwarded_body = json.dumps(payload).encode("utf-8")
            call_seq_raw = (self.headers.get(CALL_SEQ_HEADER) or "").strip()
            try:
                call_seq = int(call_seq_raw) if call_seq_raw else None
            except ValueError:
                call_seq = None

            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in _DROPPED_REQUEST_HEADERS
            }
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

            if 200 <= resp_status < 300:
                try:
                    resp_json = json.loads(resp_bytes.decode("utf-8"))
                    if not isinstance(resp_json, Mapping):
                        raise ValueError("upstream response JSON must be an object")
                    proxy._record(
                        episode_id,
                        attempt,
                        resp_json,
                        payload,
                        call_seq=call_seq,
                        attempt_id=attempt_id,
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


def build_grpo_batch(
    run_episodes: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    capture_rows: Iterable[Mapping[str, Any]] | str | Path,
) -> dict[str, list[dict[str, Any]]]:
    """Join Path B episode outcomes with captured token IDs and log-probs, grouped by ``task_spec``.

    * Joins on ``(episode_id, attempt)``, keeping only the winning attempt reported by the episode
      and ignoring earlier failed/retried attempts.
    * Drops episodes whose ``reward is None`` (never turns ungraded episodes into ``0.0``) or that
      have no captured calls.
    * Sorts each episode's calls by ``call_seq`` and groups aligned samples by ``task_spec``.
    """
    calls_by_key: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for row in _load_capture_rows(capture_rows):
        episode_id = row.get("episode_id")
        if not episode_id:
            continue
        attempt = int(row.get("attempt") or row.get("attempt_number") or 1)
        calls_by_key[(str(episode_id), attempt)].append(row)

    for key in calls_by_key:
        calls_by_key[key].sort(
            key=lambda item: int(item.get("call_seq") or item.get("call_index") or 0)
        )

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ep in _extract_episodes(run_episodes):
        reward = ep.get("reward")
        if reward is None:
            continue
        episode_id = ep.get("episode_id") or ep.get("id")
        if not episode_id:
            continue
        attempt = int(
            ep.get("attempt_number")
            or ep.get("attempt")
            or ep.get("scenario_attempt")
            or 1
        )
        calls = calls_by_key.get((str(episode_id), attempt), [])
        if not calls:
            continue

        task_spec = str(
            ep.get("task_spec")
            or ep.get("task")
            or ep.get("scenario_key")
            or ep.get("task_id")
            or "default"
        )
        first_prompt = calls[0].get("prompt_token_ids")
        flat_completion: list[int] = []
        flat_logprobs: list[float] = []
        has_completion = False
        has_logprobs = True
        for call in calls:
            c_ids = call.get("completion_token_ids")
            lps = call.get("logprobs")
            if isinstance(c_ids, list):
                has_completion = True
                flat_completion.extend(int(t) for t in c_ids)
            if isinstance(lps, list):
                flat_logprobs.extend(float(lp) for lp in lps)
            else:
                has_logprobs = False

        grouped[task_spec].append(
            {
                "episode_id": str(episode_id),
                "attempt": attempt,
                "task_spec": task_spec,
                "reward": float(reward),
                "calls": calls,
                "prompt_token_ids": list(first_prompt)
                if isinstance(first_prompt, list)
                else None,
                "completion_token_ids": flat_completion if has_completion else None,
                "logprobs": flat_logprobs
                if (has_completion and has_logprobs)
                else None,
            }
        )

    return dict(grouped)


def make_path_b_rollout_func(
    environment: str,
    *,
    proxy: PolicyCaptureProxy,
    policy_base_url: str,
    policy_api_key: str = "local-policy-token",
    trials: int = 4,
    poll_interval: float = 5.0,
    timeout: float = 3600.0,
    sdk_options: Mapping[str, Any] | None = None,
) -> Callable[[list[str], Any], dict[str, list[Any]]]:
    """Build a TRL-compatible ``rollout_func(prompts, trainer)`` for Path B hosted-agent runs."""
    options = dict(sdk_options or {})

    def rollout_func(prompts: list[str], trainer: Any = None) -> dict[str, list[Any]]:
        del trainer
        proxy.clear()
        task_specs = list(dict.fromkeys(str(p) for p in prompts))
        run = sdk.start_run(
            environment,
            policy_base_url=policy_base_url,
            policy_api_key=policy_api_key,
            tasks=task_specs,
            trials=trials,
            **options,
        )
        run_id = str(run["run_id"])
        deadline = time.monotonic() + timeout
        episodes_payload: dict[str, Any] = run
        while True:
            episodes_payload = sdk.run_episodes(run_id, **options)
            state = str(episodes_payload.get("state") or "")
            if state in {"completed", "failed", "canceled", "cancelled"}:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Path B run {run_id} did not finish within {timeout}s"
                )
            time.sleep(poll_interval)

        batch = build_grpo_batch(episodes_payload, proxy.records())
        prompt_ids: list[list[int]] = []
        completion_ids: list[list[int]] = []
        logprobs: list[list[float]] = []
        rewards: list[float] = []
        for task_spec in task_specs:
            for sample in batch.get(task_spec, []):
                if (
                    sample["prompt_token_ids"] is None
                    or sample["completion_token_ids"] is None
                    or sample["logprobs"] is None
                ):
                    continue
                prompt_ids.append(sample["prompt_token_ids"])
                completion_ids.append(sample["completion_token_ids"])
                logprobs.append(sample["logprobs"])
                rewards.append(sample["reward"])
        return {
            "prompt_ids": prompt_ids,
            "completion_ids": completion_ids,
            "logprobs": logprobs,
            "rewards": rewards,
        }

    return rollout_func


__all__ = [
    "ATTEMPT_HEADER",
    "ATTEMPT_ID_HEADER",
    "CALL_SEQ_HEADER",
    "EPISODE_HEADER",
    "PolicyCaptureProxy",
    "build_grpo_batch",
    "make_path_b_rollout_func",
]
