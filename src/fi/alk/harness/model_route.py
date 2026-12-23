"""Loopback HTTP forwarder for readings: calls the gateway directly and moves to the backend route
if its key is refused."""

from __future__ import annotations

import http.client
import json
import math
import re
import secrets
import ssl
import threading
import zlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import quote, urlsplit

DIRECT_GATEWAY_URL_ENV = "ALK_READING_DIRECT_GATEWAY_URL"
DIRECT_GATEWAY_API_KEY_ENV = "ALK_READING_DIRECT_GATEWAY_API_KEY"
BUDGET_UNREADABLE_MARKER = "cannot be read"
MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024
CONNECT_TIMEOUT_SECONDS = 10.0
SEND_TIMEOUT_SECONDS = 60.0
READ_TIMEOUT_SECONDS = 600.0
KEY_CHECK_CONNECT_TIMEOUT_SECONDS = 10.0
KEY_CHECK_READ_TIMEOUT_SECONDS = 10.0

_STREAM_PIECE_BYTES = 65536
_SEND_SLICE_BYTES = 65536
_MAX_ERROR_BODY_BYTES = 1024 * 1024
_KEY_CHECK_PATH = "/v1/models"
_MAX_CHUNK_LINE = 65537
_HEX_SIZE = re.compile(rb"[0-9a-fA-F]+")
_ASCII_DIGITS = re.compile(r"[0-9]+")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

_DROPPED_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "host",
        "content-length",
        "expect",
        "accept-encoding",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

_DROPPED_RESPONSE_HEADERS = frozenset(
    {
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "upgrade",
    }
)


@dataclass(frozen=True)
class _RouteTarget:
    scheme: str
    host: str
    port: int | None
    base_path: str
    api_key: str


class _RequestBodyError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _parse_route_target(base_url: str, api_key: str, *, label: str) -> _RouteTarget:
    cleaned_url = (base_url or "").strip().rstrip("/")
    parsed = urlsplit(cleaned_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"{label} base URL must be an absolute http(s) URL without query/fragment"
        )
    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        raise ValueError(f"{label} API key must be non-empty")
    return _RouteTarget(
        scheme=parsed.scheme,
        host=parsed.hostname,
        port=parsed.port,
        base_path=parsed.path.rstrip("/"),
        api_key=cleaned_key,
    )


def _valid_request_path(path: str) -> bool:
    if not path.startswith("/") or path.startswith("//"):
        return False
    return not any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in path)


def _raw_request_target(requestline: str, fallback: str) -> str:
    # BaseHTTPRequestHandler.parse_request collapses leading `//` in self.path (gh-87389) and
    # splits on Unicode whitespace, so extract the wire target using ASCII spaces only.
    parts = requestline.split(" ")
    if len(parts) == 3:
        return parts[1]
    return fallback if not requestline else ""


def _has_valid_bearer(headers: Any, expected_token: str) -> bool:
    if not hasattr(headers, "get_all"):
        return False
    auth_values = headers.get_all("authorization") or []
    if len(auth_values) != 1:
        return False
    scheme, sep, token = auth_values[0].partition(" ")
    if not sep or scheme.lower() != "bearer":
        return False
    return secrets.compare_digest(
        token.encode("utf-8", "surrogateescape"),
        expected_token.encode("utf-8"),
    )


def _valid_header_name(name: str) -> bool:
    return bool(_HEADER_NAME_RE.fullmatch(name))


def _valid_header_value(value: str) -> bool:
    return not any((ord(ch) < 0x20 and ch != "\t") or ord(ch) >= 0x7F for ch in value)


def _validate_request_headers(headers: Any) -> None:
    if hasattr(headers, "defects") and headers.defects:
        raise _RequestBodyError("invalid_header", "malformed request headers")
    if hasattr(headers, "get_payload") and headers.get_payload():
        raise _RequestBodyError("invalid_header", "malformed request headers")
    for key, value in headers.items():
        if not _valid_header_name(key) or not _valid_header_value(value):
            raise _RequestBodyError(
                "invalid_header", "request header contains invalid characters"
            )


def _connection_header_tokens(headers: Any) -> frozenset[str]:
    values = headers.get_all("connection") if hasattr(headers, "get_all") else None
    if not values:
        return frozenset()
    return frozenset(
        token.strip().lower()
        for raw in values
        for token in raw.split(",")
        if token.strip()
    )


def _sanitize_header_text(value: str) -> str:
    return value.replace("\r", "").replace("\n", "")


def _read_chunked_body(rfile: Any, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        line = rfile.readline(_MAX_CHUNK_LINE)
        if not line or not line.endswith(b"\n"):
            raise _RequestBodyError("invalid_body", "malformed chunk size line")
        size_part = line.rstrip(b"\r\n").split(b";", 1)[0].strip()
        if not _HEX_SIZE.fullmatch(size_part):
            raise _RequestBodyError("invalid_body", "invalid chunk size")
        chunk_size = int(size_part, 16)
        if chunk_size == 0:
            while True:
                trailer = rfile.readline(_MAX_CHUNK_LINE)
                if not trailer or not trailer.endswith(b"\n"):
                    raise _RequestBodyError("invalid_body", "malformed chunk trailer")
                if trailer in (b"\r\n", b"\n"):
                    break
            break
        if total + chunk_size > max_bytes:
            raise _RequestBodyError(
                "payload_too_large",
                f"request body exceeds {max_bytes} bytes",
                status=413,
            )
        data = rfile.read(chunk_size)
        if len(data) != chunk_size:
            raise _RequestBodyError("invalid_body", "incomplete chunk data")
        terminator = rfile.readline(3)
        if terminator not in (b"\r\n", b"\n"):
            raise _RequestBodyError("invalid_body", "missing chunk terminator")
        chunks.append(data)
        total += chunk_size
    return b"".join(chunks)


def _validate_request_framing(
    headers: Any, *, max_bytes: int
) -> tuple[str, int | None]:
    raw_te = (
        (headers.get_all("transfer-encoding") or [])
        if hasattr(headers, "get_all")
        else []
    )
    lengths = (
        (headers.get_all("content-length") or []) if hasattr(headers, "get_all") else []
    )
    if raw_te:
        if lengths:
            raise _RequestBodyError(
                "invalid_framing",
                "transfer-encoding and content-length cannot both be set",
            )
        transfer_encodings = [
            token.strip().lower()
            for header_value in raw_te
            for token in header_value.split(",")
            if token.strip()
        ]
        if transfer_encodings != ["chunked"]:
            raise _RequestBodyError(
                "unsupported_transfer_encoding",
                "only chunked transfer-encoding is supported",
            )
        return "chunked", None

    if lengths:
        stripped = [value.strip() for value in lengths]
        if not all(_ASCII_DIGITS.fullmatch(value) for value in stripped):
            raise _RequestBodyError(
                "invalid_content_length",
                "content-length must be a non-negative integer",
            )
        if len(set(stripped)) > 1:
            raise _RequestBodyError(
                "invalid_content_length", "conflicting content-length headers"
            )
        size = int(stripped[0])
        if size > max_bytes:
            raise _RequestBodyError(
                "payload_too_large",
                f"request body exceeds {max_bytes} bytes",
                status=413,
            )
        return "length", size
    return "none", None


def _read_request_body(
    headers: Any, rfile: Any, *, max_bytes: int
) -> tuple[bytes, bool]:
    """Read the full request body up to ``max_bytes``. Returns ``(body, had_framing)``."""
    mode, size = _validate_request_framing(headers, max_bytes=max_bytes)
    if mode == "chunked":
        return _read_chunked_body(rfile, max_bytes=max_bytes), True
    if mode == "length":
        assert size is not None
        body = rfile.read(size) if size else b""
        if len(body) != size:
            raise _RequestBodyError(
                "incomplete_body",
                "request body ended before content-length bytes",
            )
        return body, True
    return b"", False


def _parse_error_fields(raw_body: bytes) -> tuple[str | None, str | None]:
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    error = parsed.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
    )


def _gateway_failover_kind(
    status: int,
    error_code: str | None,
    error_message: str | None,
) -> str | None:
    if status == 401 and error_code == "invalid_api_key":
        return "401"
    if status == 403 and error_code == "model_not_permitted":
        return "403"
    if (
        status == 402
        and error_message is not None
        and BUDGET_UNREADABLE_MARKER in error_message.lower()
        and error_code in (None, "", "agent_key_budget_exhausted")
    ):
        return "402"
    return None


def _should_move_to_backend(reason: str, backend_status: int) -> bool:
    if reason == "401":
        return backend_status != 401
    if reason in ("403", "connect"):
        return backend_status < 400
    return False


def _read_error_body(answer: http.client.HTTPResponse) -> tuple[bytes, bool]:
    """Read an upstream error body up to ``_MAX_ERROR_BODY_BYTES``; return ``(body, decompressed)``."""
    expected = answer.length if not answer.chunked else None
    chunks: list[bytes] = []
    total = 0
    while total < _MAX_ERROR_BODY_BYTES:
        piece = answer.read1(min(_STREAM_PIECE_BYTES, _MAX_ERROR_BODY_BYTES - total))
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
    raw = b"".join(chunks)
    if expected is not None and total < min(expected, _MAX_ERROR_BODY_BYTES):
        raise http.client.IncompleteRead(raw, expected - total)
    enc = str(answer.getheader("content-encoding") or "").strip().lower()
    if enc == "gzip" and raw:
        try:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decompressed = decompressor.decompress(raw, _MAX_ERROR_BODY_BYTES)
            if not decompressor.unconsumed_tail:
                tail = decompressor.flush()
                if tail:
                    decompressed = (decompressed + tail)[:_MAX_ERROR_BODY_BYTES]
            if decompressor.eof or bool(decompressor.unconsumed_tail):
                return decompressed, True
            return raw, False
        except (OSError, EOFError, zlib.error):
            return raw, False
    return raw, False


def _validate_positive_timeout(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return result


def _body_slices(body: bytes) -> Iterator[memoryview]:
    view = memoryview(body)
    for offset in range(0, len(view), _SEND_SLICE_BYTES):
        yield view[offset : offset + _SEND_SLICE_BYTES]


class _UpstreamStepError(Exception):
    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


class _UpstreamSendError(_UpstreamStepError):
    pass


class _UpstreamReplyError(_UpstreamStepError):
    pass


class _RouteHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Suppress default stderr tracebacks so route credentials cannot leak on handler errors.
        return


class ModelRoute:
    """Loopback forwarder starting on the direct gateway route with sticky backend failover."""

    def __init__(
        self,
        gateway_base_url: str,
        gateway_api_key: str,
        backend_base_url: str,
        backend_api_key: str,
        *,
        connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
        send_timeout: float = SEND_TIMEOUT_SECONDS,
        read_timeout: float = READ_TIMEOUT_SECONDS,
        key_check_connect_timeout: float = KEY_CHECK_CONNECT_TIMEOUT_SECONDS,
        key_check_read_timeout: float = KEY_CHECK_READ_TIMEOUT_SECONDS,
        max_request_bytes: int = MAX_REQUEST_BODY_BYTES,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._connect_timeout = _validate_positive_timeout(
            connect_timeout, "connect_timeout"
        )
        self._send_timeout = _validate_positive_timeout(send_timeout, "send_timeout")
        self._read_timeout = _validate_positive_timeout(read_timeout, "read_timeout")
        self._key_check_connect_timeout = _validate_positive_timeout(
            key_check_connect_timeout, "key_check_connect_timeout"
        )
        self._key_check_read_timeout = _validate_positive_timeout(
            key_check_read_timeout, "key_check_read_timeout"
        )
        if isinstance(max_request_bytes, bool) or max_request_bytes < 1:
            raise ValueError("max_request_bytes must be positive")
        self._gateway = _parse_route_target(
            gateway_base_url, gateway_api_key, label="gateway"
        )
        self._backend = _parse_route_target(
            backend_base_url, backend_api_key, label="backend"
        )
        self._max_request_bytes = int(max_request_bytes)
        self._ssl_context = ssl_context
        self._local_token = secrets.token_hex(24)
        self._secrets = self._build_secret_forms()
        self._secret_bytes = tuple(
            sorted(
                (secret.encode("utf-8") for secret in self._secrets),
                key=len,
                reverse=True,
            )
        )
        self._lock = threading.Lock()
        self._use_backend = False
        self._closed = False
        self._check_cond = threading.Condition(self._lock)
        self._gateway_key_refused = False
        self._checks_started = 0
        self._checks_finished = 0
        self._check_in_flight = False
        # Bind synchronously before starting the serving thread so base_url is immediately live.
        self._server = _RouteHTTPServer(("127.0.0.1", 0), _make_handler(self))
        try:
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                kwargs={"poll_interval": 0.05},
                name="alk-model-route",
                daemon=True,
            )
            self._thread.start()
        except BaseException:
            self._server.server_close()
            raise

    def _build_secret_forms(self) -> tuple[str, ...]:
        raw = {
            self._gateway.api_key,
            self._backend.api_key,
            self._local_token,
        }
        forms: set[str] = set()
        for value in raw:
            if not value:
                continue
            forms.add(value)
            encoded = quote(value, safe="")
            if encoded:
                forms.add(encoded)
        return tuple(sorted(forms, key=len, reverse=True))

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def local_token(self) -> str:
        return self._local_token

    @property
    def using_backend(self) -> bool:
        with self._lock:
            return self._use_backend

    def _routing_state(self) -> tuple[bool, bool]:
        with self._lock:
            return self._use_backend, self._gateway_key_refused

    def _move_to_backend(self) -> None:
        with self._check_cond:
            self._use_backend = True
            self._check_cond.notify_all()

    def _scrub(self, text: str) -> str:
        cleaned = text
        for secret in self._secrets:
            if secret in cleaned:
                cleaned = cleaned.replace(secret, "***")
        return cleaned

    def _scrub_bytes(self, body: bytes) -> bytes:
        cleaned = body
        for secret in self._secret_bytes:
            if secret in cleaned:
                cleaned = cleaned.replace(secret, b"***")
        return cleaned

    def _open_upstream(
        self,
        target: _RouteTarget,
        *,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
    ) -> http.client.HTTPConnection:
        c_timeout = (
            self._connect_timeout if connect_timeout is None else connect_timeout
        )
        r_timeout = self._read_timeout if read_timeout is None else read_timeout
        # connect_timeout bounds each socket/TLS connect step, not total DNS or multi-address time.
        if target.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                target.host,
                target.port,
                timeout=c_timeout,
                context=self._ssl_context,
            )
        else:
            conn = http.client.HTTPConnection(
                target.host,
                target.port,
                timeout=c_timeout,
            )
        try:
            conn.connect()
        except BaseException:
            conn.close()
            raise
        conn.timeout = r_timeout
        if conn.sock is not None:
            conn.sock.settimeout(r_timeout)
        return conn

    def _probe_gateway_key(self) -> bool:
        conn: http.client.HTTPConnection | None = None
        answer: http.client.HTTPResponse | None = None
        try:
            conn = self._open_upstream(
                self._gateway,
                connect_timeout=min(
                    self._key_check_connect_timeout, self._connect_timeout
                ),
                read_timeout=min(self._key_check_read_timeout, self._read_timeout),
            )
            upstream_path = f"{self._gateway.base_path}{_KEY_CHECK_PATH}"
            conn.putrequest("GET", upstream_path, skip_accept_encoding=True)
            conn.putheader("Authorization", f"Bearer {self._gateway.api_key}")
            conn.putheader("Accept-Encoding", "identity")
            conn.putheader("Connection", "close")
            conn.endheaders()
            answer = conn.getresponse()
            if answer.status != 401:
                return False
            raw_body, _ = _read_error_body(answer)
            err_code, err_message = _parse_error_fields(raw_body)
            return _gateway_failover_kind(401, err_code, err_message) == "401"
        except (OSError, ssl.SSLError, ValueError, http.client.HTTPException):
            return False
        finally:
            try:
                if answer is not None:
                    answer.close()
            finally:
                if conn is not None:
                    conn.close()

    def _is_gateway_key_refused(self, *, skip_if_moved: bool = False) -> bool:
        with self._check_cond:
            noted = self._checks_started
            while True:
                if self._gateway_key_refused:
                    return True
                # Only a check started after this call failed can clear it without re-checking.
                if self._checks_finished > noted:
                    return False
                if skip_if_moved and self._use_backend:
                    return False
                if not self._check_in_flight:
                    self._check_in_flight = True
                    self._checks_started += 1
                    break
                self._check_cond.wait()

        refused = False
        try:
            refused = self._probe_gateway_key()
        except Exception:
            refused = False
        finally:
            with self._check_cond:
                if refused:
                    self._gateway_key_refused = True
                self._checks_finished += 1
                self._check_in_flight = False
                self._check_cond.notify_all()
        return refused

    def _send_on_connection(
        self,
        conn: http.client.HTTPConnection,
        target: _RouteTarget,
        *,
        method: str,
        path: str,
        headers: list[tuple[str, str]],
        body: bytes,
        has_body: bool,
    ) -> http.client.HTTPResponse:
        upstream_path = f"{target.base_path}{path}"
        send_timeout = min(self._send_timeout, self._read_timeout)
        try:
            if conn.sock is not None:
                conn.sock.settimeout(send_timeout)
            conn.putrequest(method, upstream_path, skip_accept_encoding=True)
            for key, value in headers:
                conn.putheader(key, value)
            conn.putheader("Authorization", f"Bearer {target.api_key}")
            conn.putheader("Accept-Encoding", "identity")
            if has_body:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(_body_slices(body) if body else None)
        except (http.client.HTTPException, OSError) as exc:
            raise _UpstreamSendError(exc) from exc

        try:
            if conn.sock is not None:
                conn.sock.settimeout(self._read_timeout)
            return conn.getresponse()
        except (http.client.HTTPException, OSError) as exc:
            raise _UpstreamReplyError(exc) from exc

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> ModelRoute:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _make_handler(route: ModelRoute) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:
            return

        def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
            encoded = route._scrub(json.dumps(payload, ensure_ascii=False)).encode(
                "utf-8"
            )
            self.send_response_only(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(encoded)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(encoded)
            self.wfile.flush()
            self.close_connection = True

        def handle_expect_100(self) -> bool:
            if not _has_valid_bearer(self.headers, route.local_token):
                self._send_json(
                    401,
                    {
                        "error": {
                            "type": "authentication_error",
                            "code": "invalid_api_key",
                            "message": "unauthorized",
                        }
                    },
                )
                return False
            raw_path = _raw_request_target(self.requestline, self.path)
            if not _valid_request_path(raw_path) or not _valid_request_path(self.path):
                self._send_json(
                    400,
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "code": "invalid_path",
                            "message": "request path must start with a single '/'",
                        }
                    },
                )
                return False
            try:
                _validate_request_headers(self.headers)
                _validate_request_framing(
                    self.headers, max_bytes=route._max_request_bytes
                )
            except _RequestBodyError as exc:
                self._send_json(
                    exc.status,
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "code": exc.code,
                            "message": route._scrub(str(exc)),
                        }
                    },
                )
                return False
            return super().handle_expect_100()

        def _send_upstream_headers(
            self,
            answer: http.client.HTTPResponse,
            *,
            strip_encoding: bool = False,
            extra_headers: Sequence[tuple[str, str]] = (),
        ) -> None:
            reason = _sanitize_header_text(route._scrub(answer.reason or ""))
            self.send_response_only(answer.status, reason or None)
            dropped = _DROPPED_RESPONSE_HEADERS | _connection_header_tokens(
                answer.headers
            )
            for key, value in answer.getheaders():
                lower = key.lower()
                if lower in dropped:
                    continue
                if strip_encoding and lower == "content-encoding":
                    continue
                self.send_header(
                    _sanitize_header_text(key),
                    _sanitize_header_text(route._scrub(value)),
                )
            for key, value in extra_headers:
                self.send_header(key, value)
            self.send_header("connection", "close")
            self.end_headers()
            self.close_connection = True

        def _write_buffered_error(
            self,
            answer: http.client.HTTPResponse,
            body: bytes,
            *,
            strip_encoding: bool,
            no_retry: bool = False,
        ) -> None:
            scrubbed = route._scrub_bytes(body)
            extra: list[tuple[str, str]] = [("content-length", str(len(scrubbed)))]
            if no_retry and answer.getheader("x-should-retry") is None:
                # Both routes refused 401: prevent Anthropic SDK's bearer-auth 401 retry loop.
                extra.append(("x-should-retry", "false"))
            self._send_upstream_headers(
                answer,
                strip_encoding=strip_encoding,
                extra_headers=extra,
            )
            if self.command != "HEAD" and scrubbed:
                self.wfile.write(scrubbed)
                self.wfile.flush()

        def _relay_response(
            self,
            answer: http.client.HTTPResponse,
            *,
            method: str,
            no_retry: bool = False,
        ) -> None:
            self.close_connection = True
            if (
                method == "HEAD"
                or answer.status in (204, 304)
                or 100 <= answer.status < 200
            ):
                extra: list[tuple[str, str]] = []
                if method == "HEAD":
                    raw_len = answer.getheader("content-length")
                    if raw_len is not None:
                        extra.append(("content-length", _sanitize_header_text(raw_len)))
                self._send_upstream_headers(answer, extra_headers=extra)
                self.wfile.flush()
                return

            if answer.status >= 400:
                try:
                    raw_body, decompressed = _read_error_body(answer)
                except (http.client.HTTPException, OSError):
                    return
                self._write_buffered_error(
                    answer,
                    raw_body,
                    strip_encoding=decompressed,
                    no_retry=no_retry,
                )
                return

            # Preserve Content-Length or re-frame as HTTP/1.1 chunked so a cut reply never looks
            # like clean EOF to the client.
            if not answer.chunked and answer.length is not None:
                expected = int(answer.length)
                self._send_upstream_headers(
                    answer,
                    extra_headers=[("content-length", str(expected))],
                )
                if expected == 0:
                    self.wfile.flush()
                    return
                try:
                    while True:
                        piece = answer.read1(_STREAM_PIECE_BYTES)
                        if not piece:
                            break
                        self.wfile.write(piece)
                        self.wfile.flush()
                except (http.client.HTTPException, OSError):
                    return
                return

            self._send_upstream_headers(
                answer,
                extra_headers=[("transfer-encoding", "chunked")],
            )
            try:
                while True:
                    piece = answer.read1(_STREAM_PIECE_BYTES)
                    if not piece:
                        break
                    self.wfile.write(f"{len(piece):x}\r\n".encode("ascii"))
                    self.wfile.write(piece)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (http.client.HTTPException, OSError):
                # Withhold the terminating zero chunk so the client sees an incomplete stream.
                return

        def _forward_to_backend(
            self,
            *,
            method: str,
            path: str,
            headers: list[tuple[str, str]],
            body: bytes,
            has_body: bool,
            failover_reason: str | None,
        ) -> None:
            conn: http.client.HTTPConnection | None = None
            answer: http.client.HTTPResponse | None = None
            try:
                try:
                    conn = route._open_upstream(route._backend)
                except (
                    OSError,
                    ssl.SSLError,
                    ValueError,
                    http.client.HTTPException,
                ) as exc:
                    self._send_json(
                        502,
                        {
                            "error": {
                                "type": "model_route_error",
                                "code": "upstream_connect_error",
                                "message": route._scrub(f"backend unreachable: {exc}"),
                            }
                        },
                    )
                    return

                try:
                    answer = route._send_on_connection(
                        conn,
                        route._backend,
                        method=method,
                        path=path,
                        headers=headers,
                        body=body,
                        has_body=has_body,
                    )
                except _UpstreamStepError as exc:
                    if isinstance(exc.cause, TimeoutError):
                        self._send_json(
                            504,
                            {
                                "error": {
                                    "type": "model_route_error",
                                    "code": "upstream_timeout",
                                    "message": route._scrub(
                                        f"backend timed out: {exc.cause}"
                                    ),
                                }
                            },
                        )
                        return
                    self._send_json(
                        502,
                        {
                            "error": {
                                "type": "model_route_error",
                                "code": "upstream_error",
                                "message": route._scrub(
                                    f"backend connection failed: {exc.cause}"
                                ),
                            }
                        },
                    )
                    return

                if failover_reason is not None and _should_move_to_backend(
                    failover_reason, answer.status
                ):
                    route._move_to_backend()
                self._relay_response(
                    answer,
                    method=method,
                    no_retry=(failover_reason == "401" and answer.status == 401),
                )
            finally:
                try:
                    if answer is not None:
                        answer.close()
                finally:
                    if conn is not None:
                        conn.close()

        def _handle_request(self) -> None:
            self.close_connection = True
            if self.request_version == "HTTP/0.9":
                self.request_version = "HTTP/1.1"
            if not _has_valid_bearer(self.headers, route.local_token):
                self._send_json(
                    401,
                    {
                        "error": {
                            "type": "authentication_error",
                            "code": "invalid_api_key",
                            "message": "unauthorized",
                        }
                    },
                )
                return

            raw_path = _raw_request_target(self.requestline, self.path)
            if not _valid_request_path(raw_path) or not _valid_request_path(self.path):
                self._send_json(
                    400,
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "code": "invalid_path",
                            "message": "request path must start with a single '/'",
                        }
                    },
                )
                return
            path = raw_path

            try:
                _validate_request_headers(self.headers)
                body, had_framing = _read_request_body(
                    self.headers,
                    self.rfile,
                    max_bytes=route._max_request_bytes,
                )
            except _RequestBodyError as exc:
                self._send_json(
                    exc.status,
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "code": exc.code,
                            "message": route._scrub(str(exc)),
                        }
                    },
                )
                return

            method = self.command
            has_body = bool(body) or had_framing or method in {"POST", "PUT", "PATCH"}
            dropped = _DROPPED_REQUEST_HEADERS | _connection_header_tokens(self.headers)
            forward_headers = [
                (_sanitize_header_text(key), _sanitize_header_text(value))
                for key, value in self.headers.items()
                if key.lower() not in dropped
            ]

            using_backend, key_refused = route._routing_state()
            if using_backend:
                self._forward_to_backend(
                    method=method,
                    path=path,
                    headers=forward_headers,
                    body=body,
                    has_body=has_body,
                    failover_reason=None,
                )
                return
            if key_refused:
                self._forward_to_backend(
                    method=method,
                    path=path,
                    headers=forward_headers,
                    body=body,
                    has_body=has_body,
                    failover_reason="401",
                )
                return

            failover_reason: str | None = None
            send_failed_exc: Exception | None = None
            reply_lost_exc: Exception | None = None
            conn: http.client.HTTPConnection | None = None
            answer: http.client.HTTPResponse | None = None
            try:
                try:
                    conn = route._open_upstream(route._gateway)
                except (OSError, ssl.SSLError, ValueError, http.client.HTTPException):
                    failover_reason = "connect"

                if failover_reason is None:
                    assert conn is not None
                    try:
                        answer = route._send_on_connection(
                            conn,
                            route._gateway,
                            method=method,
                            path=path,
                            headers=forward_headers,
                            body=body,
                            has_body=has_body,
                        )
                    except _UpstreamSendError as exc:
                        send_failed_exc = exc.cause
                    except _UpstreamReplyError as exc:
                        reply_lost_exc = exc.cause
                    else:
                        if answer.status in (401, 402, 403):
                            try:
                                raw_body, decompressed = _read_error_body(answer)
                            except (http.client.HTTPException, OSError) as exc:
                                if answer.status == 401:
                                    # A 401 happens before any model call; check the key as on a failed send.
                                    send_failed_exc = exc
                                else:
                                    return
                            else:
                                err_code, err_message = _parse_error_fields(raw_body)
                                failover_reason = _gateway_failover_kind(
                                    answer.status, err_code, err_message
                                )
                                if failover_reason is None:
                                    self._write_buffered_error(
                                        answer, raw_body, strip_encoding=decompressed
                                    )
                                    return
                        else:
                            self._relay_response(answer, method=method)
                            return
            finally:
                try:
                    if answer is not None:
                        answer.close()
                finally:
                    if conn is not None:
                        conn.close()

            if send_failed_exc is not None:
                if route._is_gateway_key_refused(skip_if_moved=False):
                    failover_reason = "401"
                else:
                    self._send_gateway_transport_error(send_failed_exc)
                    return
            elif reply_lost_exc is not None:
                if not isinstance(reply_lost_exc, TimeoutError):
                    route._is_gateway_key_refused(skip_if_moved=True)
                self._send_gateway_transport_error(reply_lost_exc)
                return

            self._forward_to_backend(
                method=method,
                path=path,
                headers=forward_headers,
                body=body,
                has_body=has_body,
                failover_reason=failover_reason,
            )

        def _send_gateway_transport_error(self, exc: Exception) -> None:
            if isinstance(exc, TimeoutError):
                self._send_json(
                    504,
                    {
                        "error": {
                            "type": "model_route_error",
                            "code": "upstream_timeout",
                            "message": route._scrub(f"gateway timed out: {exc}"),
                        }
                    },
                )
                return
            self._send_json(
                502,
                {
                    "error": {
                        "type": "model_route_error",
                        "code": "upstream_error",
                        "message": route._scrub(f"gateway connection failed: {exc}"),
                    }
                },
            )

        do_GET = _handle_request
        do_POST = _handle_request
        do_PUT = _handle_request
        do_PATCH = _handle_request
        do_DELETE = _handle_request
        do_HEAD = _handle_request
        do_OPTIONS = _handle_request

    return Handler
