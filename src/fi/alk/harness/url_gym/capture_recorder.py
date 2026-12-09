"""Bounded CDP Network capture recorder for URL-to-Gym site exploration.

Listens on an existing ``CdpTransport`` (never creates a new CDP connection),
fetches decoded response bodies on a bounded worker pool without blocking the
transport reader thread, scrubs every header/URL/body via ``ScrubContext``,
writes content-addressed body files under ``body_dir/<sha256>``, and enforces
``ExplorerBudget`` bounds.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urljoin, urlsplit

from ..cdp_transport import CdpTransport, _CdpProtocolError
from .blueprint import Exchange, MutationProbe, Origin
from .scrub import (
    ScrubContext,
    scrub_body_bytes,
    scrub_exchange_headers,
    scrub_url,
    synthesize_cookies_seed,
)

logger = logging.getLogger(__name__)

_HTTP_SCHEMES = frozenset({"http", "https"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_GUARD_BLOCKED_WRITE_BODY = b'{"error":"write_blocked"}'


@dataclass(frozen=True)
class ExplorerBudget:
    """Operator-enforced bounds for autonomous website exploration and capture."""

    max_states: int = 50
    wall_seconds: float = 300
    max_exchanges: int = 5000
    max_body_bytes: int = 5 * 1024 * 1024
    max_archive_bytes: int = 512 * 1024 * 1024
    per_host_rps: float = 2.0

    def __post_init__(self) -> None:
        if self.max_states <= 0:
            raise ValueError("max_states must be positive")
        if self.wall_seconds <= 0:
            raise ValueError("wall_seconds must be positive")
        if self.max_exchanges <= 0:
            raise ValueError("max_exchanges must be positive")
        if self.max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")
        if self.max_archive_bytes <= 0:
            raise ValueError("max_archive_bytes must be positive")
        if self.per_host_rps <= 0:
            raise ValueError("per_host_rps must be positive")


def _origin_parts(url: str) -> tuple[str, Origin] | None:
    """Return ``(normalized_origin_str, Origin)`` for an http(s) URL, or ``None``."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in _HTTP_SCHEMES:
        return None
    host = (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    effective_port = port if port is not None else default_port
    if not (1 <= effective_port <= 65535):
        return None
    host_fmt = f"[{host}]" if ":" in host else host
    origin_str = (
        f"{scheme}://{host_fmt}"
        if effective_port == default_port
        else f"{scheme}://{host_fmt}:{effective_port}"
    )
    return origin_str, Origin(
        host=host,
        scheme="https" if scheme == "https" else "http",
        port=effective_port,
    )


def _header_value(headers: Mapping[str, Any], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if str(k).strip().lower() == target and v is not None:
            return str(v)
    return ""


def _drop_content_encoding(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in headers.items()
        if k.strip().lower() != "content-encoding"
    }


def _is_non_local_non_devtools_ws(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("ws", "wss"):
        return False
    host = (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
    path = (parsed.path or "").lower()
    if path.startswith("/devtools/"):
        return False
    if host in _LOCALHOST_HOSTS or host.endswith(".localhost"):
        return False
    return bool(host)


class CaptureRecorder:
    """CDP Network listener that records bounded, scrubbed ``Exchange`` and ``MutationProbe`` items."""

    def __init__(
        self,
        transport: CdpTransport,
        body_dir: Path,
        *,
        budget: ExplorerBudget | None = None,
        scrub_ctx: ScrubContext | None = None,
        session_id: str | None = None,
        max_workers: int = 4,
    ) -> None:
        self._transport = transport
        self._body_dir = Path(body_dir)
        self._body_dir.mkdir(parents=True, exist_ok=True)
        self._budget = budget if budget is not None else ExplorerBudget()
        self._scrub_ctx = scrub_ctx if scrub_ctx is not None else ScrubContext()
        self._default_session_id = session_id

        self._lock = threading.Lock()
        self._closed = False
        self._attached = False
        self._current_state_id: int | None = None
        self._pending: dict[tuple[str | None, str], dict[str, Any]] = {}
        self._exchanges: list[Exchange] = []
        self._mutations: list[MutationProbe] = []
        self._origins: dict[tuple[str, str, int], Origin] = {}
        self._set_cookies: list[tuple[str, str]] = []
        self._auth_challenges: list[dict[str, Any]] = []
        self._redirects: list[dict[str, Any]] = []
        self._seq_counters: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], int
        ] = {}
        self._written_blobs: set[str] = set()
        self._archive_bytes: int = 0
        self._reserved_exchanges: int = 0
        self._realtime_required: bool = False
        self._truncated: bool = False
        self._futures: list[Future[None]] = []
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="alk-url-gym-cap",
        )

        self._transport.add_listener(self._on_cdp_event)
        self._attached = True

    @property
    def budget(self) -> ExplorerBudget:
        return self._budget

    @property
    def body_dir(self) -> Path:
        return self._body_dir

    @property
    def scrub_ctx(self) -> ScrubContext:
        return self._scrub_ctx

    @property
    def realtime_required(self) -> bool:
        with self._lock:
            return self._realtime_required

    @property
    def truncated(self) -> bool:
        with self._lock:
            return self._truncated

    @property
    def archive_bytes(self) -> int:
        with self._lock:
            return self._archive_bytes

    def body_path(self, ref: str) -> Path:
        return self._body_dir / ref

    def set_current_state(self, state_id: int | None) -> None:
        with self._lock:
            self._current_state_id = state_id

    def exchanges(self) -> tuple[Exchange, ...]:
        with self._lock:
            return tuple(sorted(self._exchanges, key=lambda ex: ex.id))

    def mutations(self) -> tuple[MutationProbe, ...]:
        with self._lock:
            return tuple(self._mutations)

    def origins(self) -> tuple[Origin, ...]:
        with self._lock:
            return tuple(
                self._origins[key] for key in sorted(self._origins.keys())
            )

    def auth_challenges(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._auth_challenges)

    def redirects(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._redirects)

    def cookies_seed(self) -> list[dict[str, Any]]:
        with self._lock:
            entries = list(self._set_cookies)
        by_origin: dict[str, list[str]] = {}
        origin_order: list[str] = []
        for origin, header in entries:
            if origin not in by_origin:
                origin_order.append(origin)
                by_origin[origin] = []
            by_origin[origin].append(header)
        seeds: list[dict[str, Any]] = []
        for origin in origin_order:
            seeds.extend(synthesize_cookies_seed(by_origin[origin], origin))
        return seeds

    def _register_origin_unlocked(self, origin_obj: Origin) -> None:
        key = (origin_obj.scheme, origin_obj.host, origin_obj.port)
        self._origins[key] = origin_obj

    def _write_body_blob(self, data: bytes) -> str | None:
        if not data:
            return None
        if len(data) > self._budget.max_body_bytes:
            with self._lock:
                self._truncated = True
            return None
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            if digest in self._written_blobs:
                return digest
            if self._archive_bytes + len(data) > self._budget.max_archive_bytes:
                self._truncated = True
                return None
            self._written_blobs.add(digest)
            self._archive_bytes += len(data)
        target = self._body_dir / digest
        if not target.exists():
            tmp = self._body_dir / f".{digest}.{threading.get_ident()}.tmp"
            try:
                tmp.write_bytes(data)
                tmp.replace(target)
            except OSError as exc:
                logger.warning("Failed writing capture body blob %s: %s", digest, exc)
                tmp.unlink(missing_ok=True)
                with self._lock:
                    self._written_blobs.discard(digest)
                    self._archive_bytes = max(0, self._archive_bytes - len(data))
                return None
        return digest

    def _on_cdp_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if not isinstance(method, str) or not method.startswith("Network."):
            return
        params = msg.get("params")
        if not isinstance(params, Mapping):
            return
        raw_sid = msg.get("sessionId")
        sid: str | None = (
            str(raw_sid) if isinstance(raw_sid, str) and raw_sid else self._default_session_id
        )

        if method == "Network.webSocketCreated":
            ws_url = str(params.get("url") or "")
            if _is_non_local_non_devtools_ws(ws_url):
                with self._lock:
                    self._realtime_required = True
            return

        req_id = str(params.get("requestId") or "")
        if not req_id:
            return
        key = (sid, req_id)

        if method == "Network.requestWillBeSent":
            self._handle_request_will_be_sent(key, params)
        elif method == "Network.responseReceived":
            self._handle_response_received(key, params)
        elif method == "Network.loadingFinished":
            self._handle_loading_finished(key, sid, req_id)

    def _handle_request_will_be_sent(
        self, key: tuple[str | None, str], params: Mapping[str, Any]
    ) -> None:
        redirect_resp = params.get("redirectResponse")
        if isinstance(redirect_resp, Mapping):
            self._record_redirect_response(redirect_resp, params)

        req = params.get("request")
        if not isinstance(req, Mapping):
            return
        url = str(req.get("url") or "")
        origin_info = _origin_parts(url)
        if origin_info is None:
            return
        origin_str, origin_obj = origin_info
        req_headers = (
            dict(req.get("headers")) if isinstance(req.get("headers"), Mapping) else {}
        )
        post_data = req.get("postData")
        with self._lock:
            self._register_origin_unlocked(origin_obj)
            self._pending[key] = {
                "url": url,
                "origin": origin_str,
                "origin_obj": origin_obj,
                "method": str(req.get("method") or "GET").upper(),
                "req_headers": req_headers,
                "post_data": str(post_data) if isinstance(post_data, str) else None,
                "has_post_data": bool(req.get("hasPostData")),
                "resource_type": str(params.get("type") or ""),
                "state_id": self._current_state_id,
                "status": None,
                "resp_headers": {},
                "mime": "",
            }

    def _record_redirect_response(
        self, redirect_resp: Mapping[str, Any], params: Mapping[str, Any]
    ) -> None:
        from_url = str(redirect_resp.get("url") or "")
        status = int(redirect_resp.get("status") or 0)
        headers = (
            dict(redirect_resp.get("headers"))
            if isinstance(redirect_resp.get("headers"), Mapping)
            else {}
        )
        location = _header_value(headers, "location")
        target_req = params.get("request")
        to_url = (
            str(target_req.get("url") or "")
            if isinstance(target_req, Mapping)
            else ""
        )
        if not to_url and location and from_url:
            to_url = urljoin(from_url, location)
        with self._lock:
            self._redirects.append(
                {
                    "from_url": from_url,
                    "to_url": to_url,
                    "location": location,
                    "status": status,
                }
            )

    def _handle_response_received(
        self, key: tuple[str | None, str], params: Mapping[str, Any]
    ) -> None:
        resp = params.get("response")
        if not isinstance(resp, Mapping):
            return
        url = str(resp.get("url") or "")
        status = int(resp.get("status") or 0)
        resp_headers = (
            dict(resp.get("headers")) if isinstance(resp.get("headers"), Mapping) else {}
        )
        mime = str(resp.get("mimeType") or "")
        resource_type = str(params.get("type") or "")

        if "text/event-stream" in mime.lower():
            with self._lock:
                self._realtime_required = True

        if status == 401:
            www_auth = _header_value(resp_headers, "www-authenticate")
            if www_auth:
                with self._lock:
                    self._auth_challenges.append(
                        {
                            "url": url,
                            "status": status,
                            "www_authenticate": www_auth,
                            "resource_type": resource_type,
                        }
                    )

        with self._lock:
            entry = self._pending.get(key)
            if entry is None:
                origin_info = _origin_parts(url)
                if origin_info is None:
                    return
                origin_str, origin_obj = origin_info
                self._register_origin_unlocked(origin_obj)
                entry = {
                    "url": url,
                    "origin": origin_str,
                    "origin_obj": origin_obj,
                    "method": "GET",
                    "req_headers": {},
                    "post_data": None,
                    "has_post_data": False,
                    "resource_type": resource_type,
                    "state_id": self._current_state_id,
                }
                self._pending[key] = entry
            entry["status"] = status
            entry["resp_headers"] = resp_headers
            entry["mime"] = mime
            if resource_type:
                entry["resource_type"] = resource_type

    def _handle_loading_finished(
        self,
        key: tuple[str | None, str],
        sid: str | None,
        req_id: str,
    ) -> None:
        with self._lock:
            if self._closed:
                return
            entry = self._pending.pop(key, None)
            if entry is None:
                return
            if self._reserved_exchanges >= self._budget.max_exchanges:
                self._truncated = True
                return
            exchange_id = self._reserved_exchanges
            self._reserved_exchanges += 1

        try:
            fut = self._executor.submit(
                self._finalize_exchange, exchange_id, entry, sid, req_id
            )
        except RuntimeError:
            return
        with self._lock:
            # Prune completed futures periodically to keep the tracking list bounded.
            if len(self._futures) > 128:
                self._futures = [f for f in self._futures if not f.done()]
            self._futures.append(fut)

    def _finalize_exchange(
        self,
        exchange_id: int,
        entry: dict[str, Any],
        sid: str | None,
        req_id: str,
    ) -> None:
        raw_url = str(entry.get("url") or "")
        method = str(entry.get("method") or "GET").upper()
        status = entry.get("status")
        if status is None:
            status = 0
        else:
            status = max(0, min(599, int(status)))

        post_data = entry.get("post_data")
        if post_data is None and entry.get("has_post_data") and not self._transport.is_closed:
            try:
                post_res = self._transport.call(
                    "Network.getRequestPostData",
                    {"requestId": req_id},
                    session_id=sid,
                    timeout=3.0,
                )
                fetched_post = post_res.get("postData")
                if isinstance(fetched_post, str):
                    post_data = fetched_post
            except (_CdpProtocolError, RuntimeError, TimeoutError, ConnectionError) as exc:
                logger.debug(
                    "Network.getRequestPostData skipped for %s: %s", req_id, exc
                )

        raw_resp_body = b""
        if not self._transport.is_closed and status not in (204, 304):
            try:
                body_res = self._transport.call(
                    "Network.getResponseBody",
                    {"requestId": req_id},
                    session_id=sid,
                    timeout=5.0,
                )
                body_text = body_res.get("body")
                if isinstance(body_text, str) and body_text:
                    if body_res.get("base64Encoded"):
                        raw_resp_body = base64.b64decode(body_text)
                    else:
                        raw_resp_body = body_text.encode("utf-8")
            except (_CdpProtocolError, RuntimeError, TimeoutError, ConnectionError) as exc:
                logger.debug(
                    "Network.getResponseBody skipped for %s (status=%s): %s",
                    req_id,
                    status,
                    exc,
                )

        # Skip synthetic 403 write_blocked responses emitted by LiveWebFetchGuard
        # because `on_blocked_write` already records the scrubbed MutationProbe.
        if (
            method in _MUTATING_METHODS
            and status == 403
            and raw_resp_body.strip() == _GUARD_BLOCKED_WRITE_BODY
        ):
            return

        scrubbed_url = scrub_url(raw_url, self._scrub_ctx, strip_query=False)
        parsed = urlsplit(scrubbed_url)
        origin_info = _origin_parts(scrubbed_url)
        origin_str = (
            origin_info[0] if origin_info is not None else str(entry.get("origin") or "")
        )
        path = parsed.path or "/"
        query_pairs = tuple(parse_qsl(parsed.query, keep_blank_values=True))

        req_headers = scrub_exchange_headers(
            entry.get("req_headers") or {}, self._scrub_ctx, is_response=False
        )
        raw_resp_headers = _drop_content_encoding(
            {str(k): str(v) for k, v in (entry.get("resp_headers") or {}).items()}
        )
        resp_headers = scrub_exchange_headers(
            raw_resp_headers, self._scrub_ctx, is_response=True
        )

        set_cookie_val = _header_value(resp_headers, "set-cookie")
        if set_cookie_val and origin_str:
            with self._lock:
                self._set_cookies.append((origin_str, set_cookie_val))

        req_ct = _header_value(req_headers, "content-type")
        req_body_ref: str | None = None
        if isinstance(post_data, str) and post_data:
            req_bytes = post_data.encode("utf-8")
            if len(req_bytes) > self._budget.max_body_bytes:
                with self._lock:
                    self._truncated = True
            else:
                scrubbed_req = scrub_body_bytes(req_bytes, req_ct, self._scrub_ctx)
                req_body_ref = self._write_body_blob(scrubbed_req)

        mime = str(entry.get("mime") or "")
        resp_ct = _header_value(resp_headers, "content-type") or mime
        resp_body_ref: str | None = None
        if raw_resp_body:
            if len(raw_resp_body) > self._budget.max_body_bytes:
                with self._lock:
                    self._truncated = True
            else:
                scrubbed_resp = scrub_body_bytes(
                    raw_resp_body, resp_ct, self._scrub_ctx
                )
                resp_body_ref = self._write_body_blob(scrubbed_resp)

        seq_key = (method, origin_str, path, query_pairs)
        with self._lock:
            seq = self._seq_counters.get(seq_key, 0)
            self._seq_counters[seq_key] = seq + 1

        exchange = Exchange(
            id=exchange_id,
            method=method,
            url=scrubbed_url,
            origin=origin_str,
            path=path,
            query=query_pairs,
            req_headers=req_headers,
            req_body_ref=req_body_ref,
            status=status,
            resp_headers=resp_headers,
            resp_body_ref=resp_body_ref,
            mime=mime,
            resource_type=str(entry.get("resource_type") or ""),
            state_id=entry.get("state_id"),
            seq=seq,
        )

        with self._lock:
            self._exchanges.append(exchange)
            if method in _MUTATING_METHODS and status > 0:
                self._mutations.append(
                    MutationProbe(
                        method=method,
                        url=scrubbed_url,
                        origin=origin_str,
                        path=path,
                        req_headers=req_headers,
                        req_body_ref=req_body_ref,
                        content_type=req_ct,
                        response_observed=True,
                        status=status,
                        resp_body_ref=resp_body_ref,
                        state_id=entry.get("state_id"),
                    )
                )

    def on_blocked_write(self, event: Mapping[str, Any]) -> None:
        """Callback registered with ``BrowserSession.set_blocked_write_hook``.

        Stores a scrubbed ``MutationProbe(response_observed=False, ...)`` before
        the live-web guard replies with 403 ``write_blocked``.
        """
        raw_url = str(event.get("url") or "")
        method = str(event.get("method") or "POST").upper()
        origin_info = _origin_parts(raw_url)
        if origin_info is None:
            return
        origin_str, origin_obj = origin_info
        scrubbed_url = scrub_url(raw_url, self._scrub_ctx, strip_query=False)
        parsed = urlsplit(scrubbed_url)
        path = parsed.path or "/"

        raw_headers = (
            event.get("headers") if isinstance(event.get("headers"), Mapping) else {}
        )
        req_headers = scrub_exchange_headers(
            raw_headers, self._scrub_ctx, is_response=False
        )
        content_type = _header_value(req_headers, "content-type")

        post_data = event.get("post_data")
        if post_data is None:
            post_data = event.get("postData")
        req_body_ref: str | None = None
        if isinstance(post_data, bytes):
            raw_bytes = post_data
        elif isinstance(post_data, str):
            raw_bytes = post_data.encode("utf-8")
        elif post_data is not None:
            raw_bytes = json.dumps(post_data, ensure_ascii=False).encode("utf-8")
        else:
            raw_bytes = b""

        if raw_bytes:
            if len(raw_bytes) > self._budget.max_body_bytes:
                with self._lock:
                    self._truncated = True
            else:
                scrubbed_bytes = scrub_body_bytes(
                    raw_bytes, content_type, self._scrub_ctx
                )
                req_body_ref = self._write_body_blob(scrubbed_bytes)

        with self._lock:
            self._register_origin_unlocked(origin_obj)
            state_id = self._current_state_id
            self._mutations.append(
                MutationProbe(
                    method=method,
                    url=scrubbed_url,
                    origin=origin_str,
                    path=path,
                    req_headers=req_headers,
                    req_body_ref=req_body_ref,
                    content_type=content_type,
                    response_observed=False,
                    status=None,
                    resp_body_ref=None,
                    state_id=state_id,
                )
            )

    def flush(self, *, timeout: float = 10.0) -> None:
        """Wait for all in-flight response body captures to finish."""
        with self._lock:
            pending = [f for f in self._futures if not f.done()]
        if pending:
            wait(pending, timeout=timeout)

    def detach(self) -> None:
        """Detach CDP listener and cleanly shut down the worker pool."""
        with self._lock:
            was_closed = self._closed
            self._closed = True
            attached = self._attached
            self._attached = False
        if attached:
            try:
                self._transport.remove_listener(self._on_cdp_event)
            except Exception as exc:  # noqa: BLE001
                logger.debug("CaptureRecorder remove_listener failed: %s", exc)
        if not was_closed:
            self.flush(timeout=5.0)
            self._executor.shutdown(wait=True, cancel_futures=False)

    def close(self) -> None:
        """Alias for ``detach()``."""
        self.detach()


__all__ = [
    "CaptureRecorder",
    "ExplorerBudget",
]
