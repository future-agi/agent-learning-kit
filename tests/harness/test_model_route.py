"""Tests for the loopback model-route forwarder and its entrypoint wiring."""

from __future__ import annotations

import datetime
import gzip
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from fi.alk.harness import hosted_authoring_entrypoint as entrypoint
from fi.alk.harness.model_route import (
    _MAX_ERROR_BODY_BYTES,
    BUDGET_UNREADABLE_MARKER,
    CONNECT_TIMEOUT_SECONDS,
    DIRECT_GATEWAY_API_KEY_ENV,
    DIRECT_GATEWAY_URL_ENV,
    KEY_CHECK_CONNECT_TIMEOUT_SECONDS,
    KEY_CHECK_READ_TIMEOUT_SECONDS,
    MAX_REQUEST_BODY_BYTES,
    READ_TIMEOUT_SECONDS,
    SEND_TIMEOUT_SECONDS,
    ModelRoute,
    _has_valid_bearer,
    _RouteHTTPServer,
)

GATEWAY_KEY = "direct-gateway-placeholder-alpha"
BACKEND_TOKEN = "backend-route-placeholder-beta"


@dataclass
class RecordedCall:
    method: str
    path: str
    headers: dict[str, str]
    raw_headers: list[tuple[str, str]]
    body: bytes


@dataclass
class StubResponse:
    status: int = 200
    reason: str = "OK"
    headers: dict[str, str] = field(
        default_factory=lambda: {"content-type": "application/json"}
    )
    body: bytes = b'{"ok":true}'


class StubServer:
    """Thread-safe HTTP/1.1 stub that records calls and runs a scripted responder."""

    def __init__(
        self,
        responder: Callable[
            [BaseHTTPRequestHandler, RecordedCall, int], StubResponse | None
        ]
        | None = None,
        *,
        base_path: str = "",
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.calls: list[RecordedCall] = []
        self.lock = threading.Lock()
        self.active_connections = 0
        self.events: list[str] = []
        self._responder = responder
        self._base_path = base_path.rstrip("/")
        self._scheme = "https" if ssl_context is not None else "http"
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def _handle(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                call = RecordedCall(
                    method=self.command,
                    path=self.path,
                    headers={k.lower(): v for k, v in self.headers.items()},
                    raw_headers=list(self.headers.items()),
                    body=body,
                )
                with owner.lock:
                    owner.active_connections += 1
                    owner.calls.append(call)
                    call_index = len(owner.calls)
                    owner.events.append(f"start:{call_index}")
                try:
                    if owner._responder is not None:
                        reply = owner._responder(self, call, call_index)
                    else:
                        reply = StubResponse()
                    if reply is None:
                        return
                    self.send_response(reply.status, reply.reason)
                    for key, value in reply.headers.items():
                        self.send_header(key, value)
                    if "content-length" not in {k.lower() for k in reply.headers}:
                        self.send_header("content-length", str(len(reply.body)))
                    self.send_header("connection", "close")
                    self.end_headers()
                    if self.command != "HEAD" and reply.body:
                        self.wfile.write(reply.body)
                        self.wfile.flush()
                    self.close_connection = True
                finally:
                    with owner.lock:
                        owner.active_connections -= 1
                        owner.events.append(f"end:{call_index}")

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle
            do_HEAD = _handle
            do_OPTIONS = _handle

        class Server(ThreadingHTTPServer):
            request_queue_size = 128
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        if ssl_context is not None:
            self._server.socket = ssl_context.wrap_socket(
                self._server.socket, server_side=True
            )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return f"{self._scheme}://127.0.0.1:{self.port}{self._base_path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> StubServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _request(
    base_url: str,
    path: str = "/v1/messages",
    *,
    method: str = "POST",
    token: str | None = None,
    headers: dict[str, str] | None = None,
    body: bytes | None = b'{"model":"test"}',
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], bytes, http.client.HTTPResponse]:
    parsed = urlsplit(base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    req_headers: dict[str, str] = {}
    if token is not None:
        req_headers["Authorization"] = f"Bearer {token}"
    if headers:
        req_headers.update(headers)
    try:
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data, resp
    finally:
        conn.close()


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _self_signed_tls_contexts(
    tmp_path: Path,
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "stub.crt"
    key_path = tmp_path / "stub.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    client_ctx.load_verify_locations(cafile=str(cert_path))
    return server_ctx, client_ctx


def _self_signed_ssl_context(tmp_path: Path) -> ssl.SSLContext:
    return _self_signed_tls_contexts(tmp_path)[0]


@dataclass
class _RawRequestHead:
    method: str
    path: str
    headers: dict[str, str]
    rest: bytes


def _read_http_head(conn: socket.socket) -> _RawRequestHead | None:
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    if b"\r\n\r\n" not in buf:
        return None
    head_bytes, _, rest = buf.partition(b"\r\n\r\n")
    lines = head_bytes.decode("iso-8859-1").split("\r\n")
    parts = lines[0].split(" ")
    method = parts[0] if parts else ""
    path = parts[1] if len(parts) > 1 else ""
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return _RawRequestHead(method=method, path=path, headers=headers, rest=rest)


def _write_raw_response(
    conn: socket.socket,
    status: int,
    reason: str,
    body: bytes,
    *,
    extra_headers: Sequence[tuple[str, str]] = (),
    content_length: int | None = None,
) -> None:
    cl = len(body) if content_length is None else content_length
    header_lines = [
        f"HTTP/1.1 {status} {reason}",
        "Content-Type: application/json",
        f"Content-Length: {cl}",
        *(f"{k}: {v}" for k, v in extra_headers),
        "Connection: close",
        "",
        "",
    ]
    conn.sendall("\r\n".join(header_lines).encode("ascii") + body)


def _read_remaining_body(conn: socket.socket, head: _RawRequestHead) -> bytes:
    cl = int(head.headers.get("content-length") or 0)
    chunks = [head.rest]
    total = len(head.rest)
    while total < cl:
        part = conn.recv(min(65536, cl - total))
        if not part:
            break
        chunks.append(part)
        total += len(part)
    return b"".join(chunks)[:cl]


_GATEWAY_OPENAI_401_BODY = json.dumps(
    {
        "error": {
            "message": (
                "This gateway API key is not recognized: it may be mistyped, "
                "revoked or deleted. Check it on the Gateway API Keys page, "
                "or create a new one there."
            ),
            "type": "authentication_error",
            "param": None,
            "code": "invalid_api_key",
            "metadata": {"reason": "unknown_api_key"},
        }
    }
).encode("utf-8")


class _RawGatewayStub:
    """Raw TCP/TLS stub for controlling framing, early replies, stalls, and key checks."""

    def __init__(
        self,
        *,
        on_request: Callable[[socket.socket, socket.socket, _RawRequestHead, int], None]
        | None = None,
        on_models: Callable[[socket.socket, socket.socket, _RawRequestHead, int], None]
        | None = None,
        on_raw_connection: Callable[[socket.socket, socket.socket, int], None]
        | None = None,
        base_path: str = "",
        ssl_context: ssl.SSLContext | None = None,
        rcvbuf: int | None = None,
        backlog: int = 128,
    ) -> None:
        self.call_count = 0
        self.models_check_count = 0
        self.models_checks: list[_RawRequestHead] = []
        self.request_heads: list[_RawRequestHead] = []
        self.handshake_failures = 0
        self.closed_raw_sockets = 0
        self.lock = threading.Lock()
        self._on_request = on_request
        self._on_models = on_models
        self._on_raw_connection = on_raw_connection
        self._base_path = base_path.rstrip("/")
        self._models_path = f"{self._base_path}/v1/models"
        self._ssl_context = ssl_context
        self._scheme = "https" if ssl_context is not None else "http"
        self._closed = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if rcvbuf is not None:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(backlog)
        self._sock.settimeout(0.05)
        self._workers: list[threading.Thread] = []
        self._conn_seq = 0
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._sock.getsockname()[1])

    @property
    def url(self) -> str:
        return f"{self._scheme}://127.0.0.1:{self.port}{self._base_path}"

    def _accept_loop(self) -> None:
        while not self._closed.is_set():
            try:
                client_sock, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self.lock:
                self._conn_seq += 1
                conn_idx = self._conn_seq
            worker = threading.Thread(
                target=self._handle_client,
                args=(client_sock, conn_idx),
                daemon=True,
            )
            self._workers.append(worker)
            worker.start()

    def _handle_client(self, raw_conn: socket.socket, conn_idx: int) -> None:
        conn: socket.socket = raw_conn
        try:
            conn.settimeout(10.0)
            if self._ssl_context is not None:
                try:
                    conn = self._ssl_context.wrap_socket(raw_conn, server_side=True)
                except OSError:
                    with self.lock:
                        self.handshake_failures += 1
                    return
                conn.settimeout(10.0)
            if self._on_raw_connection is not None:
                self._on_raw_connection(conn, raw_conn, conn_idx)
                return
            head = _read_http_head(conn)
            if head is None:
                return
            if head.method == "GET" and head.path == self._models_path:
                with self.lock:
                    self.models_check_count += 1
                    check_idx = self.models_check_count
                    self.models_checks.append(head)
                if self._on_models is not None:
                    self._on_models(conn, raw_conn, head, check_idx)
                return
            with self.lock:
                self.call_count += 1
                call_idx = self.call_count
                self.request_heads.append(head)
            if self._on_request is not None:
                self._on_request(conn, raw_conn, head, call_idx)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            if conn is not raw_conn:
                try:
                    raw_conn.close()
                except OSError:
                    pass
            if raw_conn.fileno() == -1:
                with self.lock:
                    self.closed_raw_sockets += 1

    def close(self) -> None:
        self._closed.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        for worker in self._workers:
            worker.join(timeout=2.0)

    def __enter__(self) -> _RawGatewayStub:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _error_response(
    status: int, code: str | None, message: str = "refused"
) -> StubResponse:
    err: dict[str, Any] = {"message": message}
    if code is not None:
        err["code"] = code
    return StubResponse(
        status=status,
        body=json.dumps({"error": err}).encode("utf-8"),
    )


# -- Constants and startup -----------------------------------------------------------------------


def test_constants_match_contract() -> None:
    assert DIRECT_GATEWAY_URL_ENV == "ALK_READING_DIRECT_GATEWAY_URL"
    assert DIRECT_GATEWAY_API_KEY_ENV == "ALK_READING_DIRECT_GATEWAY_API_KEY"
    assert BUDGET_UNREADABLE_MARKER == "cannot be read"
    assert MAX_REQUEST_BODY_BYTES == 32 * 1024 * 1024
    assert CONNECT_TIMEOUT_SECONDS == 10.0
    assert SEND_TIMEOUT_SECONDS == 60.0
    assert READ_TIMEOUT_SECONDS >= 600.0
    assert KEY_CHECK_CONNECT_TIMEOUT_SECONDS == 10.0
    assert KEY_CHECK_READ_TIMEOUT_SECONDS == 10.0


def test_binds_loopback_ephemeral_port_synchronously_and_closes_cleanly() -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        route = ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN)
        parsed = urlsplit(route.base_url)
        assert parsed.scheme == "http"
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port and parsed.port > 0
        status, headers, body, resp = _request(route.base_url, token=route.local_token)
        assert status == 200
        assert resp.version == 11
        assert headers.get("connection") == "close"
        assert body == b'{"ok":true}'
        assert len(gw.calls) == 1
        assert len(be.calls) == 0

        port = parsed.port
        route.close()
        route.close()  # idempotent
        with pytest.raises(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass


def test_constructor_rejects_invalid_urls_or_empty_keys() -> None:
    with pytest.raises(ValueError):
        ModelRoute("ftp://example.test", GATEWAY_KEY, "https://be.test", BACKEND_TOKEN)
    with pytest.raises(ValueError):
        ModelRoute("https://gw.test", "", "https://be.test", BACKEND_TOKEN)
    with pytest.raises(ValueError):
        ModelRoute("https://gw.test", GATEWAY_KEY, "https://be.test?x=1", BACKEND_TOKEN)
    with pytest.raises(ValueError):
        ModelRoute("https://gw.test", GATEWAY_KEY, "https://be.test", "   ")


# -- Auth, path validation, headers, body limits, HTTP/1.1 protocol ------------------------------


def test_caller_auth_requires_exact_local_bearer_token() -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            # Missing auth
            status, headers, _, _ = _request(route.base_url, token=None)
            assert status == 401
            assert headers.get("connection") == "close"
            # Wrong bearer token
            status, _, _, _ = _request(route.base_url, token="wrong-token")
            assert status == 401
            # Non-bearer scheme
            status, _, _, _ = _request(
                route.base_url,
                token=None,
                headers={"Authorization": f"Basic {route.local_token}"},
            )
            assert status == 401
            # x-api-key alone is not accepted
            status, _, _, _ = _request(
                route.base_url,
                token=None,
                headers={"x-api-key": route.local_token},
            )
            assert status == 401
            # Upstream saw nothing
            assert len(gw.calls) == 0
            assert len(be.calls) == 0
            # Valid bearer succeeds
            status, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status == 200
            assert len(gw.calls) == 1


def test_path_joining_preserves_v1_and_query_and_forwards_every_path() -> None:
    gw_refuse = False

    def gw_reply(_h, _call, _idx):
        if gw_refuse:
            return _error_response(401, "invalid_api_key")
        return StubResponse(body=b'{"route":"gw"}')

    with (
        StubServer(gw_reply) as gw,
        StubServer(
            lambda _h, _c, _i: StubResponse(body=b'{"route":"be"}'),
            base_path="/simulate/api/agent-reading-model/",
        ) as be,
    ):
        with ModelRoute(
            gw.url + "/", GATEWAY_KEY, be.url + "/", BACKEND_TOKEN
        ) as route:
            for method, path in (
                ("POST", "/v1/messages?beta=true&x=1"),
                ("POST", "/v1/messages/count_tokens"),
                ("GET", "/v1/models?limit=10"),
                ("POST", "/v1beta/models/gemini:generateContent?alt=sse"),
                ("DELETE", "/custom/resource/42"),
            ):
                body = b'{"hello":1}' if method == "POST" else None
                status, _, _, _ = _request(
                    route.base_url,
                    path=path,
                    method=method,
                    token=route.local_token,
                    body=body,
                )
                assert status == 200
            assert [(c.method, c.path) for c in gw.calls] == [
                ("POST", "/v1/messages?beta=true&x=1"),
                ("POST", "/v1/messages/count_tokens"),
                ("GET", "/v1/models?limit=10"),
                ("POST", "/v1beta/models/gemini:generateContent?alt=sse"),
                ("DELETE", "/custom/resource/42"),
            ]

            gw_refuse = True
            status, _, data, _ = _request(
                route.base_url,
                path="/v1/messages?beta=true&x=1",
                method="POST",
                token=route.local_token,
                body=b'{"second":true}',
            )
            assert status == 200
            assert data == b'{"route":"be"}'
            assert (
                be.calls[-1].path
                == "/simulate/api/agent-reading-model/v1/messages?beta=true&x=1"
            )
            assert be.calls[-1].body == b'{"second":true}'

            status, _, _, _ = _request(
                route.base_url,
                path="/v1/messages/count_tokens?foo=bar",
                method="POST",
                token=route.local_token,
                body=b"{}",
            )
            assert status == 200
            assert (
                be.calls[-1].path
                == "/simulate/api/agent-reading-model/v1/messages/count_tokens?foo=bar"
            )


@pytest.mark.parametrize(
    "raw_target",
    [
        "//evil.invalid/v1/messages",
        "///triple",
        "http://evil.invalid/v1/messages",
        "v1/messages",
    ],
)
def test_refuses_paths_not_starting_with_single_slash(raw_target: str) -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            parsed = urlsplit(route.base_url)
            raw_req = (
                f"GET {raw_target} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                f"Authorization: Bearer {route.local_token}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(raw_req)
                response = b""
                while chunk := sock.recv(4096):
                    response += chunk
            status_line = response.split(b"\r\n", 1)[0]
            assert status_line.startswith(b"HTTP/1.1 400"), status_line
            assert len(gw.calls) == 0
            assert len(be.calls) == 0


def test_inbound_headers_stripped_and_identity_and_route_secret_injected() -> None:
    def gw_reply(_h, _c, _idx):
        return _error_response(401, "invalid_api_key")

    with (
        StubServer(gw_reply) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status, _, _, _ = _request(
                route.base_url,
                token=route.local_token,
                headers={
                    "x-api-key": "caller-x-key",
                    "x-goog-api-key": "caller-goog-key",
                    "Accept-Encoding": "gzip, br, deflate",
                    "Expect": "100-continue",
                    "anthropic-version": "2023-06-01",
                    "X-Custom-Header": "keep-this",
                },
                body=b'{"prompt":"hi"}',
            )
            assert status == 200
            assert len(gw.calls) == 1
            assert len(be.calls) == 1

            for stub_call, expected_secret, expected_port in (
                (gw.calls[0], GATEWAY_KEY, gw.port),
                (be.calls[0], BACKEND_TOKEN, be.port),
            ):
                assert stub_call.headers["authorization"] == f"Bearer {expected_secret}"
                assert stub_call.headers["accept-encoding"] == "identity"
                assert stub_call.headers["host"] == f"127.0.0.1:{expected_port}"
                assert "x-api-key" not in stub_call.headers
                assert "x-goog-api-key" not in stub_call.headers
                assert "expect" not in stub_call.headers
                assert stub_call.headers["anthropic-version"] == "2023-06-01"
                assert stub_call.headers["x-custom-header"] == "keep-this"
                assert stub_call.body == b'{"prompt":"hi"}'


def test_request_body_capped_and_chunked_request_replayed_on_failover() -> None:
    with (
        StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            max_request_bytes=64,
        ) as route:
            # Content-Length exceeding cap -> 413 before contacting either route
            status, _, _, _ = _request(
                route.base_url,
                token=route.local_token,
                body=b"x" * 65,
            )
            assert status == 413
            assert len(gw.calls) == 0
            assert len(be.calls) == 0

            # Chunked body exceeding cap -> 413 before contacting either route
            parsed = urlsplit(route.base_url)
            chunked_too_big = (
                f"POST /v1/messages HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                f"Authorization: Bearer {route.local_token}\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n"
                "41\r\n" + ("y" * 65) + "\r\n0\r\n\r\n"
            ).encode("ascii")
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(chunked_too_big)
                raw = sock.recv(4096)
            assert raw.startswith(b"HTTP/1.1 413")
            assert len(gw.calls) == 0
            assert len(be.calls) == 0

            # Chunked body within cap -> buffered whole and replayed identically on failover
            chunked_ok = (
                f"POST /v1/messages HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                f"Authorization: Bearer {route.local_token}\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n"
                "5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
            ).encode("ascii")
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(chunked_ok)
                raw = b""
                while chunk := sock.recv(4096):
                    raw += chunk
            assert raw.startswith(b"HTTP/1.1 200")
            assert gw.calls[0].body == b"hello world"
            assert be.calls[0].body == b"hello world"


def test_http_1_1_and_connection_close_after_every_reply() -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            parsed = urlsplit(route.base_url)
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                req = (
                    f"POST /v1/messages HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{parsed.port}\r\n"
                    f"Authorization: Bearer {route.local_token}\r\n"
                    "Connection: keep-alive\r\n"
                    "Content-Length: 2\r\n\r\n{}"
                ).encode("ascii")
                sock.sendall(req)
                raw = b""
                while chunk := sock.recv(4096):
                    raw += chunk
            head, _, _ = raw.partition(b"\r\n\r\n")
            lines = head.decode("ascii").split("\r\n")
            assert lines[0].startswith("HTTP/1.1 200")
            assert any(line.lower() == "connection: close" for line in lines[1:])


# -- Routing and failover rules table (every row) ------------------------------------------------


def test_401_invalid_api_key_moves_on_any_non_401_backend_answer_and_never_moves_back() -> (
    None
):
    backend_statuses = [200, 401, 500]

    def be_reply(_h, _c, idx):
        st = backend_statuses[min(idx - 1, len(backend_statuses) - 1)]
        return StubResponse(status=st, body=json.dumps({"status": st}).encode())

    with (
        StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status == 200
            assert route.using_backend is True
            assert len(gw.calls) == 1
            assert len(be.calls) == 1

            # Subsequent calls go straight to backend, even when backend returns 401 or 500
            status2, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status2 == 401
            status3, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status3 == 500
            assert route.using_backend is True
            assert len(gw.calls) == 1
            assert len(be.calls) == 3


def test_401_invalid_api_key_also_moves_when_backend_answers_500_not_401() -> None:
    with (
        StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw,
        StubServer(
            lambda _h, _c, idx: StubResponse(status=500 if idx == 1 else 200),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status1, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status1 == 500
            assert route.using_backend is True
            assert len(gw.calls) == 1
            assert len(be.calls) == 1

            status2, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status2 == 200
            assert len(gw.calls) == 1
            assert len(be.calls) == 2


def test_401_invalid_api_key_does_not_move_when_backend_also_returns_401() -> None:
    with (
        StubServer(
            lambda _h, _c, _i: _error_response(401, "invalid_api_key", "gw-401")
        ) as gw,
        StubServer(
            lambda _h, _c, _i: _error_response(401, "invalid_api_key", "be-401"),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status, headers, data, _ = _request(route.base_url, token=route.local_token)
            assert status == 401
            assert b"be-401" in data
            assert headers.get("x-should-retry") == "false"
            assert route.using_backend is False

            # Next call asks gateway first again
            status2, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status2 == 401
            assert len(gw.calls) == 2
            assert len(be.calls) == 2


def test_401_invalid_api_key_does_not_move_when_backend_gives_no_answer() -> None:
    closed_port = _unused_port()
    with StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw:
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            f"http://127.0.0.1:{closed_port}/simulate/api/agent-reading-model",
            BACKEND_TOKEN,
            connect_timeout=1.0,
        ) as route:
            status, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status == 502
            assert route.using_backend is False
            assert len(gw.calls) == 1

            # Next call asks gateway again because it did not move
            status2, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status2 == 502
            assert len(gw.calls) == 2


def test_403_model_not_permitted_moves_only_when_backend_answers_below_400() -> None:
    # First backend returns 403 -> does NOT move; second backend returns 429 -> does NOT move;
    # third backend returns 200 -> moves!
    be_statuses = [403, 429, 200, 200]

    def be_reply(_h, _c, idx):
        return StubResponse(status=be_statuses[idx - 1], body=b'{"from":"be"}')

    with (
        StubServer(
            lambda _h, _c, _i: _error_response(403, "model_not_permitted")
        ) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            s1, _, _, _ = _request(route.base_url, token=route.local_token)
            assert s1 == 403
            assert route.using_backend is False
            assert len(gw.calls) == 1 and len(be.calls) == 1

            s2, _, _, _ = _request(route.base_url, token=route.local_token)
            assert s2 == 429
            assert route.using_backend is False
            assert len(gw.calls) == 2 and len(be.calls) == 2

            s3, _, _, _ = _request(route.base_url, token=route.local_token)
            assert s3 == 200
            assert route.using_backend is True
            assert len(gw.calls) == 3 and len(be.calls) == 3

            # Fourth call skips gateway
            s4, _, _, _ = _request(route.base_url, token=route.local_token)
            assert s4 == 200
            assert len(gw.calls) == 3 and len(be.calls) == 4


@pytest.mark.parametrize("error_code", ["agent_key_budget_exhausted", None])
def test_402_budget_unreadable_asks_backend_for_this_call_only_without_moving(
    error_code: str | None,
) -> None:
    def gw_reply(_h, _c, idx):
        if idx == 1:
            return _error_response(
                402,
                error_code,
                f"Agent key budget {BUDGET_UNREADABLE_MARKER} right now",
            )
        return StubResponse(status=200, body=b'{"route":"gw"}')

    with (
        StubServer(gw_reply) as gw,
        StubServer(
            lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            s1, _, b1, _ = _request(route.base_url, token=route.local_token)
            assert s1 == 200
            assert b1 == b'{"route":"be"}'
            assert route.using_backend is False
            assert len(gw.calls) == 1 and len(be.calls) == 1

            # Next call asks gateway first again and succeeds there
            s2, _, b2, _ = _request(route.base_url, token=route.local_token)
            assert s2 == 200
            assert b2 == b'{"route":"gw"}'
            assert len(gw.calls) == 2 and len(be.calls) == 1


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            401,
            json.dumps(
                {"error": {"code": "provider_401", "message": "upstream auth"}}
            ).encode(),
        ),
        (401, json.dumps({"error": {"message": "no code"}}).encode()),
        (401, b"plain text unauthorized"),
        (
            403,
            json.dumps(
                {"error": {"code": "content_blocked", "message": "policy"}}
            ).encode(),
        ),
        (
            403,
            json.dumps(
                {"error": {"code": "permission_denied", "message": "no"}}
            ).encode(),
        ),
        (
            403,
            json.dumps(
                {"error": {"code": "key_scope_denied", "message": "scope"}}
            ).encode(),
        ),
        (
            402,
            json.dumps(
                {
                    "error": {
                        "code": "agent_key_budget_exhausted",
                        "message": "spend limit reached",
                    }
                }
            ).encode(),
        ),
        (
            402,
            json.dumps(
                {"error": {"code": "billing_error", "message": "cannot be read"}}
            ).encode(),
        ),
        (
            429,
            json.dumps(
                {"error": {"code": "rate_limit", "message": "slow down"}}
            ).encode(),
        ),
        (
            500,
            json.dumps(
                {"error": {"code": "internal_error", "message": "boom"}}
            ).encode(),
        ),
        (502, b"bad gateway"),
        (
            503,
            json.dumps(
                {"error": {"code": "service_unavailable", "message": "down"}}
            ).encode(),
        ),
    ],
)
def test_non_failover_statuses_and_codes_pass_through_without_calling_backend(
    status: int, body: bytes
) -> None:
    with (
        StubServer(lambda _h, _c, _i: StubResponse(status=status, body=body)) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            got_status, _, got_body, _ = _request(
                route.base_url, token=route.local_token
            )
            assert got_status == status
            assert got_body == body
            assert route.using_backend is False
            assert len(gw.calls) == 1
            assert len(be.calls) == 0


def test_unopened_connection_refused_fails_over_and_moves_only_on_below_400() -> None:
    closed_port = _unused_port()
    be_statuses = [500, 200]

    with StubServer(
        lambda _h, _c, idx: StubResponse(status=be_statuses[idx - 1]),
        base_path="/simulate/api/agent-reading-model",
    ) as be:
        with ModelRoute(
            f"http://127.0.0.1:{closed_port}",
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=1.0,
        ) as route:
            s1, _, _, _ = _request(route.base_url, token=route.local_token)
            assert s1 == 500
            assert route.using_backend is False

            s2, _, _, _ = _request(route.base_url, token=route.local_token)
            assert s2 == 200
            assert route.using_backend is True
            assert len(be.calls) == 2


def test_unopened_connection_dns_failure_fails_over_to_backend() -> None:
    with StubServer(
        lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
        base_path="/simulate/api/agent-reading-model",
    ) as be:
        with ModelRoute(
            "http://nonexistent.invalid",
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=1.0,
        ) as route:
            status, _, data, _ = _request(route.base_url, token=route.local_token)
            assert status == 200
            assert data == b'{"route":"be"}'
            assert route.using_backend is True
            assert len(be.calls) == 1


def test_unopened_connection_timeout_fails_over_within_connect_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orig_connect = http.client.HTTPConnection.connect

    with StubServer(
        lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
        base_path="/simulate/api/agent-reading-model",
    ) as be:
        gw_port = _unused_port()

        def _selective_connect(self):
            if self.port == gw_port:
                raise TimeoutError("connect timed out")
            return orig_connect(self)

        monkeypatch.setattr(http.client.HTTPConnection, "connect", _selective_connect)
        with ModelRoute(
            f"http://127.0.0.1:{gw_port}",
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=0.5,
        ) as route:
            status, _, data, _ = _request(route.base_url, token=route.local_token)
            assert status == 200
            assert data == b'{"route":"be"}'
            assert route.using_backend is True
            assert len(be.calls) == 1


def test_tls_handshake_failure_on_gateway_fails_over_to_backend(tmp_path: Path) -> None:
    ctx = _self_signed_ssl_context(tmp_path)
    with (
        StubServer(ssl_context=ctx) as tls_gw,
        StubServer(
            lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(
            tls_gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=2.0,
        ) as route:
            status, _, data, _ = _request(route.base_url, token=route.local_token)
            assert status == 200
            assert data == b'{"route":"be"}'
            assert route.using_backend is True
            assert len(tls_gw.calls) == 0
            assert len(be.calls) == 1


def test_timeout_after_request_sent_does_not_call_backend() -> None:
    release = threading.Event()

    def slow_gw(_h, _c, _i):
        release.wait(timeout=5.0)
        return StubResponse(status=200)

    with (
        StubServer(slow_gw) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=1.0,
            read_timeout=0.25,
        ) as route:
            try:
                status, _, _, _ = _request(
                    route.base_url, token=route.local_token, timeout=5.0
                )
                assert status == 504
                assert route.using_backend is False
                assert len(gw.calls) == 1
                assert len(be.calls) == 0
            finally:
                release.set()


# -- Streaming, slow first piece, and cut-reply failure propagation ------------------------------


def test_slow_first_piece_past_connect_timeout_streams_incrementally_with_600s_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    piece1_arrived = threading.Event()
    observed_read_timeouts: list[float | None] = []
    orig_getresponse = http.client.HTTPConnection.getresponse

    def spy_getresponse(self, *args, **kwargs):
        if self.sock is not None:
            observed_read_timeouts.append(self.sock.gettimeout())
        return orig_getresponse(self, *args, **kwargs)

    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", spy_getresponse)

    def streaming_gw(
        handler: BaseHTTPRequestHandler, _call: RecordedCall, _idx: int
    ) -> None:
        # Delay past connect_timeout (0.25 s) before sending the first piece.
        time.sleep(0.6)
        handler.send_response(200)
        handler.send_header("content-type", "text/event-stream")
        handler.send_header("transfer-encoding", "chunked")
        handler.send_header("connection", "close")
        handler.end_headers()
        first = b"data: piece-one\n\n"
        handler.wfile.write(f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n")
        handler.wfile.flush()
        # Only send the second piece after the caller proves piece one arrived already.
        assert piece1_arrived.wait(timeout=5.0), (
            "first piece was buffered instead of streamed"
        )
        second = b"data: piece-two\n\n"
        handler.wfile.write(f"{len(second):x}\r\n".encode("ascii") + second + b"\r\n")
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
        handler.close_connection = True
        return None

    with (
        StubServer(streaming_gw) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=0.25,
        ) as route:
            parsed = urlsplit(route.base_url)
            conn = http.client.HTTPConnection(
                parsed.hostname, parsed.port, timeout=10.0
            )
            try:
                conn.request(
                    "POST",
                    "/v1/messages",
                    body=b'{"stream":true}',
                    headers={"Authorization": f"Bearer {route.local_token}"},
                )
                resp = conn.getresponse()
                assert resp.status == 200
                chunk1 = resp.read1(4096)
                assert b"piece-one" in chunk1
                piece1_arrived.set()
                rest = resp.read()
                assert b"piece-two" in rest
            finally:
                conn.close()
            assert any(t is not None and t >= 600.0 for t in observed_read_timeouts)
            assert len(be.calls) == 0


@pytest.mark.parametrize("cut_mode", ["chunked", "content_length", "reset"])
def test_reply_cut_partway_reaches_caller_as_failure_without_calling_backend(
    cut_mode: str,
) -> None:
    first_chunk_seen = threading.Event()

    def cut_gw(handler: BaseHTTPRequestHandler, _call: RecordedCall, _idx: int) -> None:
        handler.send_response(200)
        if cut_mode == "chunked":
            handler.send_header("content-type", "text/event-stream")
            handler.send_header("transfer-encoding", "chunked")
            handler.send_header("connection", "close")
            handler.end_headers()
            first = b"data: partial\n\n"
            handler.wfile.write(f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n")
            handler.wfile.flush()
            # Close without sending terminating 0\r\n\r\n chunk.
            handler.close_connection = True
        elif cut_mode == "content_length":
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", "200")
            handler.send_header("connection", "close")
            handler.end_headers()
            handler.wfile.write(b'{"partial":true')
            handler.wfile.flush()
            handler.close_connection = True
        else:
            handler.send_header("content-type", "text/event-stream")
            handler.send_header("connection", "close")
            handler.end_headers()
            handler.wfile.write(b"data: partial\n\n")
            handler.wfile.flush()
            # Wait until the client has read the first piece, then abort with TCP RST directly
            # so ThreadingHTTPServer.shutdown_request does not send a clean FIN first.
            first_chunk_seen.wait(timeout=5.0)
            handler.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            handler.connection.close()
            handler.close_connection = True
        return None

    with (
        StubServer(cut_gw) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            if cut_mode == "reset":
                with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
                    with httpx.stream(
                        "POST",
                        f"{route.base_url}/v1/messages",
                        content=b"{}",
                        headers={"Authorization": f"Bearer {route.local_token}"},
                        timeout=5.0,
                    ) as resp:
                        assert resp.status_code == 200
                        for chunk in resp.iter_bytes():
                            if chunk:
                                first_chunk_seen.set()
            else:
                with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
                    httpx.post(
                        f"{route.base_url}/v1/messages",
                        content=b"{}",
                        headers={"Authorization": f"Bearer {route.local_token}"},
                        timeout=5.0,
                    )
            assert route.using_backend is False
            assert len(gw.calls) == 1
            assert len(be.calls) == 0


# -- Concurrency, connection closing order, and secrets hygiene ----------------------------------


@pytest.mark.parametrize("mode", ["keep_alive", "close_oversized"])
def test_closes_gateway_connection_before_opening_backend(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw_conns: list[http.client.HTTPConnection] = []
    gw_socks: list[socket.socket] = []
    gw_answers: list[http.client.HTTPResponse] = []
    state_at_be_connect: list[dict[str, list[bool]]] = []
    orig_connect = http.client.HTTPConnection.connect
    orig_getresponse = http.client.HTTPConnection.getresponse

    def gw_reply(
        handler: BaseHTTPRequestHandler, _call: RecordedCall, _idx: int
    ) -> None:
        prefix = json.dumps(
            {"error": {"code": "invalid_api_key", "message": "revoked"}}
        ).encode("utf-8")
        if mode == "keep_alive":
            payload = prefix
            handler.connection.settimeout(2.0)
            handler.send_response(401, "Unauthorized")
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.send_header("connection", "keep-alive")
            handler.end_headers()
            handler.wfile.write(payload)
            handler.wfile.flush()
            handler.close_connection = False
            return None

        payload = prefix + (b" " * (_MAX_ERROR_BODY_BYTES + 4096))
        handler.send_response(401, "Unauthorized")
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(payload)))
        handler.send_header("connection", "close")
        handler.end_headers()
        try:
            handler.wfile.write(payload)
            handler.wfile.flush()
        except OSError:
            pass
        handler.close_connection = True
        return None

    with (
        StubServer(gw_reply) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):

        def tracked_connect(self):
            if self.port == be.port:
                state_at_be_connect.append(
                    {
                        "sock_none": [c.sock is None for c in gw_conns],
                        "fd_closed": [s.fileno() == -1 for s in gw_socks],
                        "answer_closed": [a.isclosed() for a in gw_answers],
                        "answer_will_close": [a.will_close for a in gw_answers],
                    }
                )
            res = orig_connect(self)
            if self.port == gw.port:
                gw_conns.append(self)
                assert self.sock is not None
                gw_socks.append(self.sock)
            return res

        def tracked_getresponse(self, *args, **kwargs):
            resp = orig_getresponse(self, *args, **kwargs)
            if self.port == gw.port:
                gw_answers.append(resp)
            return resp

        monkeypatch.setattr(http.client.HTTPConnection, "connect", tracked_connect)
        monkeypatch.setattr(
            http.client.HTTPConnection, "getresponse", tracked_getresponse
        )

        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status, _, _, _ = _request(route.base_url, token=route.local_token)
            assert status == 200

        assert len(state_at_be_connect) == 1
        snap = state_at_be_connect[0]
        assert snap["answer_will_close"] == [mode != "keep_alive"]
        assert snap["sock_none"] == [True]
        assert snap["fd_closed"] == [True]
        assert snap["answer_closed"] == [True]


@pytest.mark.parametrize(
    ("method", "status_code", "target_side"),
    [
        ("HEAD", 200, "gateway"),
        ("GET", 204, "gateway"),
        ("HEAD", 200, "backend"),
        ("GET", 204, "backend"),
    ],
)
def test_head_and_204_with_connection_close_close_upstream_answer(
    method: str,
    status_code: int,
    target_side: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[http.client.HTTPResponse, socket.socket]] = []
    last_sock: dict[int, socket.socket] = {}
    handler_done = threading.Event()
    orig_connect = http.client.HTTPConnection.connect
    orig_getresponse = http.client.HTTPConnection.getresponse
    orig_finish = _RouteHTTPServer.finish_request

    def target_reply(
        handler: BaseHTTPRequestHandler, call: RecordedCall, _idx: int
    ) -> StubResponse | None:
        if call.method == "POST":
            return StubResponse(status=200, body=b'{"primed":true}')
        handler.send_response(status_code)
        if method == "HEAD":
            handler.send_header("content-length", "128")
        handler.send_header("connection", "close")
        handler.end_headers()
        handler.close_connection = True
        return None

    def gw_reply(
        handler: BaseHTTPRequestHandler, call: RecordedCall, idx: int
    ) -> StubResponse | None:
        if target_side == "backend":
            return _error_response(401, "invalid_api_key")
        return target_reply(handler, call, idx)

    with (
        StubServer(gw_reply) as gw,
        StubServer(target_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        target_port = gw.port if target_side == "gateway" else be.port

        def spy_connect(self):
            res = orig_connect(self)
            if self.port == target_port and self.sock is not None:
                last_sock[id(self)] = self.sock
            return res

        def spy_getresponse(self, *args, **kwargs):
            resp = orig_getresponse(self, *args, **kwargs)
            if self.port == target_port and id(self) in last_sock:
                captured.append((resp, last_sock[id(self)]))
            return resp

        def spy_finish(self, request, client_address):
            try:
                return orig_finish(self, request, client_address)
            finally:
                handler_done.set()

        monkeypatch.setattr(http.client.HTTPConnection, "connect", spy_connect)
        monkeypatch.setattr(http.client.HTTPConnection, "getresponse", spy_getresponse)
        monkeypatch.setattr(_RouteHTTPServer, "finish_request", spy_finish)

        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            if target_side == "backend":
                s0, _, _, _ = _request(route.base_url, token=route.local_token)
                assert s0 == 200
                assert route.using_backend is True
                assert handler_done.wait(timeout=5.0)
                captured.clear()
                handler_done.clear()

            status, _, body, _ = _request(
                route.base_url,
                path="/v1/models",
                method=method,
                token=route.local_token,
                body=None,
            )
            assert status == status_code
            assert body == b""
            assert handler_done.wait(timeout=5.0)
            assert len(captured) == 1
            resp, sock = captured[0]
            assert resp.will_close is True
            assert resp.isclosed() is True
            assert sock.fileno() == -1


@pytest.mark.parametrize(
    ("target_side", "framing"),
    [
        ("gateway", "content_length"),
        ("gateway", "chunked"),
        ("backend", "content_length"),
        ("backend", "chunked"),
    ],
)
def test_mid_stream_abort_closes_upstream_answer(
    target_side: str,
    framing: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    captured: list[tuple[http.client.HTTPResponse, socket.socket]] = []
    last_sock: dict[int, socket.socket] = {}
    handler_done = threading.Event()
    orig_connect = http.client.HTTPConnection.connect
    orig_getresponse = http.client.HTTPConnection.getresponse
    orig_finish = _RouteHTTPServer.finish_request

    def stalled_stream(
        handler: BaseHTTPRequestHandler, call: RecordedCall, _idx: int
    ) -> StubResponse | None:
        if call.path.endswith("/prime"):
            return StubResponse(status=200, body=b'{"primed":true}')
        handler.send_response(200)
        if framing == "content_length":
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", "100000")
            handler.send_header("connection", "close")
            handler.end_headers()
            handler.wfile.write(b'{"partial":true')
        else:
            handler.send_header("content-type", "text/event-stream")
            handler.send_header("transfer-encoding", "chunked")
            handler.send_header("connection", "close")
            handler.end_headers()
            piece = b"data: first\n\n"
            handler.wfile.write(f"{len(piece):x}\r\n".encode("ascii") + piece + b"\r\n")
        handler.wfile.flush()
        release.wait(timeout=5.0)
        handler.close_connection = True
        return None

    def gw_reply(
        handler: BaseHTTPRequestHandler, call: RecordedCall, idx: int
    ) -> StubResponse | None:
        if target_side == "backend":
            return _error_response(401, "invalid_api_key")
        return stalled_stream(handler, call, idx)

    with (
        StubServer(gw_reply) as gw,
        StubServer(stalled_stream, base_path="/simulate/api/agent-reading-model") as be,
    ):
        target_port = gw.port if target_side == "gateway" else be.port

        def spy_connect(self):
            res = orig_connect(self)
            if self.port == target_port and self.sock is not None:
                last_sock[id(self)] = self.sock
            return res

        def spy_getresponse(self, *args, **kwargs):
            resp = orig_getresponse(self, *args, **kwargs)
            if self.port == target_port and id(self) in last_sock:
                captured.append((resp, last_sock[id(self)]))
            return resp

        def spy_finish(self, request, client_address):
            try:
                return orig_finish(self, request, client_address)
            finally:
                handler_done.set()

        monkeypatch.setattr(http.client.HTTPConnection, "connect", spy_connect)
        monkeypatch.setattr(http.client.HTTPConnection, "getresponse", spy_getresponse)
        monkeypatch.setattr(_RouteHTTPServer, "finish_request", spy_finish)

        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            read_timeout=0.15,
        ) as route:
            try:
                if target_side == "backend":
                    s0, _, _, _ = _request(
                        route.base_url, path="/v1/prime", token=route.local_token
                    )
                    assert s0 == 200
                    assert route.using_backend is True
                    assert handler_done.wait(timeout=5.0)
                    captured.clear()
                    handler_done.clear()

                with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
                    httpx.post(
                        f"{route.base_url}/v1/messages",
                        content=b"{}",
                        headers={"Authorization": f"Bearer {route.local_token}"},
                        timeout=5.0,
                    )
                assert handler_done.wait(timeout=5.0)
                assert len(captured) == 1
                resp, sock = captured[0]
                assert resp.will_close is True
                assert resp.isclosed() is True
                assert sock.fileno() == -1
            finally:
                release.set()


def test_several_calls_refused_at_once_each_reach_backend_once() -> None:
    count = 6
    barrier = threading.Barrier(count, timeout=10.0)

    def gw_reply(_h, _c, _i):
        barrier.wait()
        return _error_response(401, "invalid_api_key")

    with (
        StubServer(gw_reply) as gw,
        StubServer(
            lambda _h, call, _i: StubResponse(body=call.body),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            results: list[tuple[int, bytes]] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def worker(idx: int) -> None:
                payload = json.dumps({"worker": idx}).encode("utf-8")
                try:
                    status, _, body, _ = _request(
                        route.base_url, token=route.local_token, body=payload
                    )
                    with lock:
                        results.append((status, body))
                except BaseException as exc:  # noqa: BLE001
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)

            assert not errors
            assert len(results) == count
            assert all(status == 200 for status, _ in results)
            assert {json.loads(body)["worker"] for _, body in results} == set(
                range(count)
            )
            assert len(gw.calls) == count
            assert len(be.calls) == count

            # Follow-up call goes straight to backend
            status, _, _, _ = _request(
                route.base_url, token=route.local_token, body=b'{"after":1}'
            )
            assert status == 200
            assert len(gw.calls) == count
            assert len(be.calls) == count + 1


def test_secrets_scrubbed_from_error_bodies_headers_and_logs(
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def gw_reply(_h, _c, idx):
        if idx == 1:
            return StubResponse(
                status=403,
                reason=f"denied {GATEWAY_KEY}",
                headers={
                    "content-type": "application/json",
                    "x-echo-secret": f"saw {GATEWAY_KEY}",
                },
                body=json.dumps(
                    {
                        "error": {
                            "code": "content_blocked",
                            "message": f"bad {GATEWAY_KEY}",
                        }
                    }
                ).encode("utf-8"),
            )
        return _error_response(401, "invalid_api_key")

    def be_reply(_h, _c, _idx):
        return StubResponse(
            status=200,
            headers={
                "content-type": "application/json",
                "x-echo-backend": f"used {BACKEND_TOKEN}",
            },
            body=b'{"ok":true}',
        )

    with (
        StubServer(gw_reply) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            s1, h1, b1, r1 = _request(route.base_url, token=route.local_token)
            assert s1 == 403
            assert GATEWAY_KEY.encode() not in b1
            assert GATEWAY_KEY not in h1.get("x-echo-secret", "")
            assert GATEWAY_KEY not in (r1.reason or "")

            s2, h2, _, _ = _request(route.base_url, token=route.local_token)
            assert s2 == 200
            assert BACKEND_TOKEN not in h2.get("x-echo-backend", "")
            assert "***" in h2.get("x-echo-backend", "")

            captured = capsys.readouterr()
            all_output = captured.out + captured.err + caplog.text
            assert captured.err == ""
            assert GATEWAY_KEY not in all_output
            assert BACKEND_TOKEN not in all_output
            assert route.local_token not in all_output


@pytest.mark.parametrize("error_kind", ["timeout", "oserror"])
def test_gateway_transport_error_messages_scrub_all_route_secrets(
    error_kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Quotes exercise pre-JSON scrubbing because json.dumps escapes them before _send_json runs.
    gateway_key = 'direct-gateway-"placeholder"-alpha'
    backend_key = 'backend-route-"placeholder"-beta'
    orig_getresponse = http.client.HTTPConnection.getresponse
    gw_responses = 0

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _read_remaining_body(conn, head)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, gateway_key, be.url, backend_key) as route:
            leaked_detail = f"gw={gateway_key} be={backend_key} tok={route.local_token}"

            def failing_getresponse(
                self: http.client.HTTPConnection, *args: Any, **kwargs: Any
            ) -> http.client.HTTPResponse:
                nonlocal gw_responses
                if self.port == gw.port:
                    gw_responses += 1
                    if gw_responses == 1:
                        if error_kind == "timeout":
                            raise TimeoutError(leaked_detail)
                        raise OSError(leaked_detail)
                return orig_getresponse(self, *args, **kwargs)

            monkeypatch.setattr(
                http.client.HTTPConnection, "getresponse", failing_getresponse
            )

            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=b'{"call":1}',
            )

            expected_status = 504 if error_kind == "timeout" else 502
            expected_code = (
                "upstream_timeout" if error_kind == "timeout" else "upstream_error"
            )
            assert status == expected_status
            parsed = json.loads(data)
            assert parsed["error"]["code"] == expected_code
            message = parsed["error"]["message"]
            assert "***" in message
            for secret in (gateway_key, backend_key, route.local_token):
                assert secret not in message
                assert secret.encode("utf-8") not in data
            assert route.using_backend is False
            assert len(be.calls) == 0
            assert gw.models_check_count == (0 if error_kind == "timeout" else 1)


# -- Entrypoint wiring tests ---------------------------------------------------------------------


def test_old_entry_passthrough_takes_neither_new_name() -> None:
    assert DIRECT_GATEWAY_URL_ENV not in entrypoint._PASSTHROUGH
    assert DIRECT_GATEWAY_API_KEY_ENV not in entrypoint._PASSTHROUGH


def test_configure_authoring_credentials_strips_direct_names_from_env_and_keeps_tuple_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets_file = tmp_path / "secrets.json"
    sim_secrets_file = tmp_path / "simulator-secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")
    sim_secrets_file.write_text(
        json.dumps(
            {
                DIRECT_GATEWAY_URL_ENV: "https://gateway.example.test",
                DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
                "ALK_CLAUDE_GATEWAY_URL": "https://platform.example.test/simulate/api/agent-reading-model",
                "ALK_CLAUDE_GATEWAY_API_KEY": BACKEND_TOKEN,
                "AGENTCC_BASE_URL": "https://platform.example.test/simulate/api/agent-reading-model",
                "AGENTCC_API_KEY": BACKEND_TOKEN,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
    monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
    monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setenv(DIRECT_GATEWAY_URL_ENV, "https://stale-env.invalid")
    monkeypatch.setenv(DIRECT_GATEWAY_API_KEY_ENV, "stale-env-placeholder")
    for name in ("AGENTCC_BASE_URL", "AGENTCC_API_KEY"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)

    all_values, gateway_values = entrypoint.configure_authoring_credentials()

    assert isinstance(all_values, dict)
    assert gateway_values[DIRECT_GATEWAY_URL_ENV] == "https://gateway.example.test"
    assert gateway_values[DIRECT_GATEWAY_API_KEY_ENV] == GATEWAY_KEY
    assert DIRECT_GATEWAY_URL_ENV not in os.environ
    assert DIRECT_GATEWAY_API_KEY_ENV not in os.environ


def test_start_model_route_noop_when_either_direct_name_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "https://backend.example.test")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", BACKEND_TOKEN)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://backend.example.test")
    monkeypatch.setenv("AGENTCC_API_KEY", BACKEND_TOKEN)

    assert entrypoint.start_model_route({}) is None
    assert (
        entrypoint.start_model_route(
            {DIRECT_GATEWAY_URL_ENV: "https://gw.example.test"}
        )
        is None
    )
    assert (
        entrypoint.start_model_route({DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY}) is None
    )
    assert os.environ["ALK_CLAUDE_GATEWAY_URL"] == "https://backend.example.test"
    assert os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] == BACKEND_TOKEN
    assert os.environ["AGENTCC_BASE_URL"] == "https://backend.example.test"
    assert os.environ["AGENTCC_API_KEY"] == BACKEND_TOKEN


def test_start_model_route_resolves_backend_from_gateway_values_then_env_and_rewrites_four_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        for name in (
            "ALK_CLAUDE_GATEWAY_URL",
            "ALK_CLAUDE_GATEWAY_API_KEY",
            "AGENTCC_BASE_URL",
            "AGENTCC_API_KEY",
            DIRECT_GATEWAY_URL_ENV,
            DIRECT_GATEWAY_API_KEY_ENV,
        ):
            monkeypatch.setenv(name, "")
            monkeypatch.delenv(name)

        # File-only values (os.environ empty)
        route = entrypoint.start_model_route(
            {
                DIRECT_GATEWAY_URL_ENV: gw.url,
                DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
                "ALK_CLAUDE_GATEWAY_URL": be.url,
                "ALK_CLAUDE_GATEWAY_API_KEY": BACKEND_TOKEN,
            }
        )
        assert route is not None
        try:
            assert os.environ["ALK_CLAUDE_GATEWAY_URL"] == route.base_url
            assert os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] == route.local_token
            assert os.environ["AGENTCC_BASE_URL"] == route.base_url
            assert os.environ["AGENTCC_API_KEY"] == route.local_token
            assert DIRECT_GATEWAY_URL_ENV not in os.environ
            assert DIRECT_GATEWAY_API_KEY_ENV not in os.environ
            assert GATEWAY_KEY not in os.environ.values()
            assert BACKEND_TOKEN not in os.environ.values()

            status, _, _, _ = _request(
                os.environ["ALK_CLAUDE_GATEWAY_URL"],
                token=os.environ["ALK_CLAUDE_GATEWAY_API_KEY"],
            )
            assert status == 200
            assert len(gw.calls) == 1
            assert gw.calls[0].headers["authorization"] == f"Bearer {GATEWAY_KEY}"
        finally:
            route.close()

        # Fallback to os.environ when gateway_values holds only the two direct names
        monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", be.url)
        monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", BACKEND_TOKEN)
        route2 = entrypoint.start_model_route(
            {
                DIRECT_GATEWAY_URL_ENV: gw.url,
                DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
            }
        )
        assert route2 is not None
        try:
            assert os.environ["ALK_CLAUDE_GATEWAY_URL"] == route2.base_url
            assert os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] == route2.local_token
            assert os.environ["AGENTCC_BASE_URL"] == route2.base_url
            assert os.environ["AGENTCC_API_KEY"] == route2.local_token
        finally:
            route2.close()


def test_entrypoint_main_starts_and_closes_forwarder_and_calls_disable_dumpable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved_env = dict(os.environ)
    secrets_file = tmp_path / "secrets.json"
    sim_secrets_file = tmp_path / "simulator-secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")

    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        sim_secrets_file.write_text(
            json.dumps(
                {
                    DIRECT_GATEWAY_URL_ENV: gw.url,
                    DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
                    "ALK_CLAUDE_GATEWAY_URL": be.url,
                    "ALK_CLAUDE_GATEWAY_API_KEY": BACKEND_TOKEN,
                    "AGENTCC_BASE_URL": be.url,
                    "AGENTCC_API_KEY": BACKEND_TOKEN,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
        monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
        monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
        dumpable_called: list[bool] = []
        monkeypatch.setattr(
            entrypoint, "disable_dumpable", lambda: dumpable_called.append(True) or True
        )

        observed_url: list[str] = []

        def fake_authoring(_argv, *, validate_runtime):
            url = os.environ["ALK_CLAUDE_GATEWAY_URL"]
            token = os.environ["ALK_CLAUDE_GATEWAY_API_KEY"]
            observed_url.append(url)
            assert DIRECT_GATEWAY_URL_ENV not in os.environ
            assert DIRECT_GATEWAY_API_KEY_ENV not in os.environ
            assert GATEWAY_KEY not in os.environ.values()
            assert BACKEND_TOKEN not in os.environ.values()
            status, _, _, _ = _request(url, token=token)
            assert status == 200
            return 0

        monkeypatch.setattr(entrypoint, "authoring_main", fake_authoring)
        try:
            assert entrypoint.main([]) == 0
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

        assert dumpable_called == [True]
        assert len(gw.calls) == 1
        # Forwarder was closed in finally
        port = int(urlsplit(observed_url[0]).port or 0)
        with pytest.raises(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass


# -- Compressed/binary error bodies & request hardening ------------------------------------------


def test_gzipped_401_fails_over_and_gzipped_403_passes_through_decompressed_and_scrubbed() -> (
    None
):
    def gw_reply(_h, _c, idx):
        if idx == 1:
            body = gzip.compress(
                json.dumps(
                    {
                        "error": {
                            "code": "content_blocked",
                            "message": f"denied {GATEWAY_KEY}",
                        }
                    }
                ).encode("utf-8")
            )
            return StubResponse(
                status=403,
                headers={
                    "content-type": "application/json",
                    "content-encoding": "gzip",
                },
                body=body,
            )
        body = gzip.compress(
            json.dumps(
                {"error": {"code": "invalid_api_key", "message": "revoked"}}
            ).encode("utf-8")
        )
        return StubResponse(
            status=401,
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
            },
            body=body,
        )

    with (
        StubServer(gw_reply) as gw,
        StubServer(
            lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            s1, h1, b1, _ = _request(route.base_url, token=route.local_token)
            assert s1 == 403
            assert "content-encoding" not in h1
            assert GATEWAY_KEY.encode() not in b1
            assert b"***" in b1
            assert json.loads(b1)["error"]["code"] == "content_blocked"
            assert route.using_backend is False
            assert len(be.calls) == 0

            s2, _, b2, _ = _request(route.base_url, token=route.local_token)
            assert s2 == 200
            assert b2 == b'{"route":"be"}'
            assert route.using_backend is True
            assert len(gw.calls) == 2
            assert len(be.calls) == 1


def test_non_utf8_deflate_corrupt_gzip_and_truncated_gzip_pass_through_without_corruption() -> (
    None
):
    deflate_body = zlib.compress(
        b'{"error":{"code":"bad_request","message":"invalid payload"}}'
    )
    corrupt_gzip = b"\xff\xfe\x80\x81not-valid-gzip"
    truncated_header = b"\x1f\x8b\x08"
    truncated_stream = gzip.compress(b'{"error":{"message":"truncated"}}')[:-6]
    cases = [
        ("deflate", deflate_body),
        ("gzip", corrupt_gzip),
        ("gzip", truncated_header),
        ("gzip", truncated_stream),
    ]

    def gw_reply(_h, _c, idx):
        encoding, payload = cases[idx - 1]
        return StubResponse(
            status=400,
            headers={
                "content-type": "application/json",
                "content-encoding": encoding,
            },
            body=payload,
        )

    with (
        StubServer(gw_reply) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            for encoding, expected_body in cases:
                status, headers, got_body, _ = _request(
                    route.base_url, token=route.local_token
                )
                assert status == 400
                assert headers.get("content-encoding") == encoding
                assert got_body == expected_body
            assert zlib.decompress(deflate_body).startswith(b'{"error":')
            assert len(be.calls) == 0


@pytest.mark.parametrize(
    "raw_target",
    [
        b"/v1/\x80",
        b"/v1/\x00",
        b"/v1/\x01",
        b"/v1/\x1f",
        b"/v1/\x7f",
    ],
)
def test_refuses_non_ascii_and_control_char_paths(
    raw_target: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect_calls: list[int] = []
    orig_connect = http.client.HTTPConnection.connect

    def spy_connect(self):
        connect_calls.append(self.port)
        return orig_connect(self)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", spy_connect)

    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            parsed = urlsplit(route.base_url)
            raw_req = (
                b"GET "
                + raw_target
                + b" HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{parsed.port}\r\n".encode("ascii")
                + f"Authorization: Bearer {route.local_token}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
            )
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(raw_req)
                response = b""
                while chunk := sock.recv(4096):
                    response += chunk
            status_line = response.split(b"\r\n", 1)[0]
            assert status_line.startswith(b"HTTP/1.1 400"), status_line
            assert connect_calls == []
            assert len(gw.calls) == 0
            assert len(be.calls) == 0


def test_http_0_9_request_returns_401_instead_of_dropping() -> None:
    # Plain dict matches BaseHTTPRequestHandler's HTTP/0.9 headers on Python 3.12+.
    assert _has_valid_bearer({}, "expected-token") is False

    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            parsed = urlsplit(route.base_url)
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(b"GET /v1/messages\r\n")
                sock.shutdown(socket.SHUT_WR)
                response = b""
                while chunk := sock.recv(4096):
                    response += chunk
            status_line = response.split(b"\r\n", 1)[0]
            assert status_line.startswith(b"HTTP/1.1 401"), status_line
            assert len(gw.calls) == 0
            assert len(be.calls) == 0


@pytest.mark.parametrize(
    ("header_lines", "body_bytes"),
    [
        (("Transfer-Encoding: chunked", "Content-Length: 2"), b"2\r\nhi\r\n0\r\n\r\n"),
        (("Transfer-Encoding:",), b""),
        (("Transfer-Encoding: ,",), b""),
        (("Transfer-Encoding: gzip",), b""),
        (("Transfer-Encoding: gzip, chunked",), b"0\r\n\r\n"),
        (("Content-Length: +5",), b"hello"),
        (("Content-Length: 1_000",), b""),
        (("Content-Length: -1",), b""),
        (("Content-Length: abc",), b""),
        (("Content-Length: 5", "Content-Length: 6"), b"hello"),
    ],
)
def test_rejects_ambiguous_or_malformed_framing_headers(
    header_lines: tuple[str, ...],
    body_bytes: bytes,
) -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            parsed = urlsplit(route.base_url)
            extra = "".join(f"{line}\r\n" for line in header_lines).encode("ascii")
            raw_req = (
                b"POST /v1/messages HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{parsed.port}\r\n".encode("ascii")
                + f"Authorization: Bearer {route.local_token}\r\n".encode("ascii")
                + extra
                + b"Connection: close\r\n\r\n"
                + body_bytes
            )
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(raw_req)
                response = b""
                while chunk := sock.recv(4096):
                    response += chunk
            status_line = response.split(b"\r\n", 1)[0]
            assert status_line.startswith(b"HTTP/1.1 400"), status_line
            assert len(gw.calls) == 0
            assert len(be.calls) == 0


@pytest.mark.parametrize(
    "bad_header_line",
    [
        b"Bad Header: value\r\n",
        b"X-\x80: value\r\n",
        b"X-Test: val\x00ue\r\n",
        b"X-Test: val\x80ue\r\n",
    ],
)
def test_rejects_invalid_client_headers_with_400_before_opening_upstream(
    bad_header_line: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect_calls: list[int] = []
    orig_connect = http.client.HTTPConnection.connect

    def spy_connect(self):
        connect_calls.append(self.port)
        return orig_connect(self)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", spy_connect)

    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            parsed = urlsplit(route.base_url)
            raw_req = (
                b"GET /v1/messages HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{parsed.port}\r\n".encode("ascii")
                + f"Authorization: Bearer {route.local_token}\r\n".encode("ascii")
                + bad_header_line
                + b"Connection: close\r\n\r\n"
            )
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(raw_req)
                response = b""
                while chunk := sock.recv(4096):
                    response += chunk
            status_line = response.split(b"\r\n", 1)[0]
            assert status_line.startswith(b"HTTP/1.1 400"), status_line
            assert connect_calls == []
            assert len(gw.calls) == 0
            assert len(be.calls) == 0


def test_expect_100_continue_rejected_on_bad_auth_and_oversized_body() -> None:
    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN, max_request_bytes=64
        ) as route:
            parsed = urlsplit(route.base_url)
            # Unauthorized Expect: 100-continue -> 401 without 100 Continue
            req_401 = (
                f"POST /v1/messages HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                "Authorization: Bearer wrong-token\r\n"
                "Expect: 100-continue\r\n"
                "Content-Length: 10\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(req_401)
                resp_401 = b""
                while chunk := sock.recv(4096):
                    resp_401 += chunk
            assert b"100 Continue" not in resp_401
            assert resp_401.startswith(b"HTTP/1.1 401"), resp_401

            # Oversized Expect: 100-continue -> 413 without 100 Continue
            req_413 = (
                f"POST /v1/messages HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                f"Authorization: Bearer {route.local_token}\r\n"
                "Expect: 100-continue\r\n"
                "Content-Length: 65\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            with socket.create_connection(
                ("127.0.0.1", parsed.port), timeout=5.0
            ) as sock:
                sock.sendall(req_413)
                resp_413 = b""
                while chunk := sock.recv(4096):
                    resp_413 += chunk
            assert b"100 Continue" not in resp_413
            assert resp_413.startswith(b"HTTP/1.1 413"), resp_413
            assert len(gw.calls) == 0
            assert len(be.calls) == 0


# -- Entrypoint fallback, cleanup, and span secret propagation -----------------------------------


@pytest.mark.parametrize(
    "bad_direct_url",
    [
        "gateway.example.test",
        "https://gateway.example.test:notaport",
        "https://gateway.example.test:99999",
    ],
)
def test_start_model_route_malformed_url_falls_back_to_backend_without_leaking_keys(
    bad_direct_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend_url = "https://backend.example.test/simulate/api/agent-reading-model"
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", backend_url)
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", BACKEND_TOKEN)
    monkeypatch.setenv("AGENTCC_BASE_URL", backend_url)
    monkeypatch.setenv("AGENTCC_API_KEY", BACKEND_TOKEN)

    caplog.set_level(
        logging.WARNING, logger="fi.alk.harness.hosted_authoring_entrypoint"
    )
    result = entrypoint.start_model_route(
        {
            DIRECT_GATEWAY_URL_ENV: bad_direct_url,
            DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
        }
    )
    assert result is None
    assert os.environ["ALK_CLAUDE_GATEWAY_URL"] == backend_url
    assert os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] == BACKEND_TOKEN
    assert os.environ["AGENTCC_BASE_URL"] == backend_url
    assert os.environ["AGENTCC_API_KEY"] == BACKEND_TOKEN
    assert "ValueError" in caplog.text
    assert GATEWAY_KEY not in caplog.text
    assert BACKEND_TOKEN not in caplog.text

    # Also verify main() does not crash and keeps running on backend route.
    saved_env = dict(os.environ)
    secrets_file = tmp_path / "secrets.json"
    sim_secrets_file = tmp_path / "simulator-secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")
    sim_secrets_file.write_text(
        json.dumps(
            {
                DIRECT_GATEWAY_URL_ENV: bad_direct_url,
                DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
                "ALK_CLAUDE_GATEWAY_URL": backend_url,
                "ALK_CLAUDE_GATEWAY_API_KEY": BACKEND_TOKEN,
                "AGENTCC_BASE_URL": backend_url,
                "AGENTCC_API_KEY": BACKEND_TOKEN,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
    monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
    monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(entrypoint, "disable_dumpable", lambda: True)

    seen_backend: list[tuple[str, str]] = []

    def fake_authoring(_argv, *, validate_runtime):
        seen_backend.append(
            (os.environ["AGENTCC_BASE_URL"], os.environ["AGENTCC_API_KEY"])
        )
        return 0

    monkeypatch.setattr(entrypoint, "authoring_main", fake_authoring)
    try:
        assert entrypoint.main([]) == 0
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
    assert seen_backend == [(backend_url, BACKEND_TOKEN)]


@pytest.mark.parametrize(
    "bad_direct_url",
    [
        "http://a..b:8080",
        "http://bad host:8080",
        f"http://{'a' * 64}.example:8080",
    ],
)
def test_unconnectable_malformed_gateway_host_fails_over_to_backend_via_main(
    bad_direct_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def backend_handler(
        _handler: BaseHTTPRequestHandler, _call: RecordedCall, _index: int
    ) -> StubResponse:
        return StubResponse(body=b'{"ok":true,"via":"backend"}')

    saved_env = dict(os.environ)
    with StubServer(
        backend_handler, base_path="/simulate/api/agent-reading-model"
    ) as be:
        backend_url = be.url
        secrets_file = tmp_path / "secrets.json"
        sim_secrets_file = tmp_path / "simulator-secrets.json"
        secrets_file.write_text("{}", encoding="utf-8")
        sim_secrets_file.write_text(
            json.dumps(
                {
                    DIRECT_GATEWAY_URL_ENV: bad_direct_url,
                    DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
                    "ALK_CLAUDE_GATEWAY_URL": backend_url,
                    "ALK_CLAUDE_GATEWAY_API_KEY": BACKEND_TOKEN,
                    "AGENTCC_BASE_URL": backend_url,
                    "AGENTCC_API_KEY": BACKEND_TOKEN,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
        monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
        monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
        monkeypatch.setattr(entrypoint, "disable_dumpable", lambda: True)

        observed: list[tuple[int, bytes]] = []

        def fake_authoring(_argv, *, validate_runtime):
            base = os.environ["AGENTCC_BASE_URL"]
            tok = os.environ["AGENTCC_API_KEY"]
            for _ in range(2):
                status, _, body, _ = _request(base, token=tok)
                observed.append((status, body))
            return 0

        monkeypatch.setattr(entrypoint, "authoring_main", fake_authoring)
        try:
            assert entrypoint.main([]) == 0
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

        assert observed == [
            (200, b'{"ok":true,"via":"backend"}'),
            (200, b'{"ok":true,"via":"backend"}'),
        ]
        assert len(be.calls) == 2
        assert all(
            c.path == "/simulate/api/agent-reading-model/v1/messages" for c in be.calls
        )
        assert all(
            c.headers.get("authorization") == f"Bearer {BACKEND_TOKEN}"
            for c in be.calls
        )


def test_start_model_route_bind_oserror_falls_back_to_backend(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend_url = "https://backend.example.test/simulate/api/agent-reading-model"
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", backend_url)
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", BACKEND_TOKEN)
    monkeypatch.setenv("AGENTCC_BASE_URL", backend_url)
    monkeypatch.setenv("AGENTCC_API_KEY", BACKEND_TOKEN)

    def broken_route(*_args, **_kwargs):
        raise OSError("address unavailable")

    monkeypatch.setattr(entrypoint, "ModelRoute", broken_route)
    caplog.set_level(
        logging.WARNING, logger="fi.alk.harness.hosted_authoring_entrypoint"
    )
    assert (
        entrypoint.start_model_route(
            {
                DIRECT_GATEWAY_URL_ENV: "https://gateway.example.test",
                DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
            }
        )
        is None
    )
    assert os.environ["ALK_CLAUDE_GATEWAY_URL"] == backend_url
    assert os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] == BACKEND_TOKEN
    assert os.environ["AGENTCC_BASE_URL"] == backend_url
    assert os.environ["AGENTCC_API_KEY"] == BACKEND_TOKEN
    assert "OSError" in caplog.text
    assert GATEWAY_KEY not in caplog.text
    assert BACKEND_TOKEN not in caplog.text


def test_entrypoint_main_unlinks_adc_when_start_model_route_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved_env = dict(os.environ)
    secrets_file = tmp_path / "secrets.json"
    sim_secrets_file = tmp_path / "simulator-secrets.json"
    adc_file = tmp_path / "creds" / "google.json"
    secrets_file.write_text(
        json.dumps(
            {
                "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": json.dumps(
                    {"project_id": "test-placeholder"}
                )
            }
        ),
        encoding="utf-8",
    )
    sim_secrets_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
    monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
    monkeypatch.setattr(entrypoint, "_ADC_PATH", adc_file)
    monkeypatch.setattr(entrypoint, "disable_dumpable", lambda: True)

    adc_existed_before_raise: list[bool] = []

    def boom(_gateway_values):
        adc_existed_before_raise.append(adc_file.is_file())
        raise RuntimeError("unexpected startup error")

    monkeypatch.setattr(entrypoint, "start_model_route", boom)
    try:
        with pytest.raises(RuntimeError, match="unexpected startup error"):
            entrypoint.main([])
    finally:
        os.environ.clear()
        os.environ.update(saved_env)

    assert adc_existed_before_raise == [True]
    assert not adc_file.exists()


def test_entrypoint_main_passes_local_token_and_route_keys_to_observability_begin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved_env = dict(os.environ)
    secrets_file = tmp_path / "secrets.json"
    sim_secrets_file = tmp_path / "simulator-secrets.json"
    job_file = tmp_path / "job.json"
    secrets_file.write_text("{}", encoding="utf-8")
    job_file.write_text(
        json.dumps(
            {
                "job_id": "job-span-token",
                "run_id": "run-span-token",
                "agent": {"connector": "auto"},
            }
        ),
        encoding="utf-8",
    )

    with (
        StubServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        sim_secrets_file.write_text(
            json.dumps(
                {
                    DIRECT_GATEWAY_URL_ENV: gw.url,
                    DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
                    "ALK_CLAUDE_GATEWAY_URL": be.url,
                    "ALK_CLAUDE_GATEWAY_API_KEY": BACKEND_TOKEN,
                    "AGENTCC_BASE_URL": be.url,
                    "AGENTCC_API_KEY": BACKEND_TOKEN,
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
        monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
        monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
        monkeypatch.setattr(entrypoint, "disable_dumpable", lambda: True)

        begin_calls: list[dict[str, Any]] = []
        observed_tokens: list[str] = []

        def fake_begin(job_id, run_id, telemetry, *, secret_values=()):
            begin_calls.append(
                {
                    "job_id": job_id,
                    "run_id": run_id,
                    "secret_values": tuple(secret_values),
                }
            )

        def fake_authoring(_argv, *, validate_runtime):
            observed_tokens.append(os.environ["ALK_CLAUDE_GATEWAY_API_KEY"])
            return 0

        monkeypatch.setattr(entrypoint.observability, "begin", fake_begin)
        monkeypatch.setattr(entrypoint.observability, "stage", lambda *_a, **_k: None)
        monkeypatch.setattr(entrypoint.observability, "end", lambda *_a, **_k: None)
        monkeypatch.setattr(entrypoint, "authoring_main", fake_authoring)

        try:
            assert entrypoint.main([str(job_file)]) == 0
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    assert len(begin_calls) == 1
    assert begin_calls[0]["job_id"] == "job-span-token"
    assert len(observed_tokens) == 1
    local_token = observed_tokens[0]
    assert local_token not in ("", GATEWAY_KEY, BACKEND_TOKEN)
    secret_values = begin_calls[0]["secret_values"]
    assert local_token in secret_values
    assert GATEWAY_KEY in secret_values
    assert BACKEND_TOKEN in secret_values


# -- Key-check failover on failed sends/lost replies, send timeout, and startup hardening --------


def _large_body(size: int = 5 * 1024 * 1024) -> bytes:
    pattern = b"0123456789abcdef" * 256
    full = (pattern * ((size // len(pattern)) + 1))[:size]
    return b"HEAD" + full[4:-4] + b"TAIL"


def _sha_backend_reply(
    _handler: BaseHTTPRequestHandler, call: RecordedCall, _idx: int
) -> StubResponse:
    return StubResponse(
        status=200,
        body=json.dumps(
            {
                "len": len(call.body),
                "sha256": hashlib.sha256(call.body).hexdigest(),
            }
        ).encode("utf-8"),
    )


def _rst_drop(raw_conn: socket.socket) -> None:
    raw_conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
@pytest.mark.parametrize(
    "close_delay", [0.0, 0.1], ids=["close_at_once", "close_after_delay"]
)
def test_large_body_early_401_fails_over_to_backend(
    use_tls: bool,
    close_delay: float,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        assert head.headers.get("content-length") == str(len(payload))
        assert "transfer-encoding" not in head.headers
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)
        if not use_tls:
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        if close_delay > 0:
            time.sleep(close_delay)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        assert head.headers.get("authorization") == f"Bearer {GATEWAY_KEY}"
        assert head.headers.get("accept-encoding") == "identity"
        assert head.headers.get("connection", "").lower() == "close"
        _write_raw_response(
            conn,
            401,
            "Unauthorized",
            _GATEWAY_OPENAI_401_BODY,
            extra_headers=(("WWW-Authenticate", 'Bearer realm="agentcc-gateway"'),),
        )

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            ssl_context=server_ctx,
            rcvbuf=32768,
        ) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            ssl_context=client_ctx,
        ) as route:
            status1, _, data1, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=15.0,
            )
            assert status1 == 200
            assert json.loads(data1) == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is True
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 1

            status2, _, data2, _ = _request(
                route.base_url,
                token=route.local_token,
                body=b'{"follow_up":true}',
                timeout=10.0,
            )
            assert status2 == 200
            assert json.loads(data2)["len"] == len(b'{"follow_up":true}')
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 2


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
def test_large_body_mid_send_drop_without_reply_returns_502_and_never_calls_backend(
    use_tls: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            ssl_context=server_ctx,
            rcvbuf=32768,
        ) as gw,
        StubServer(
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            ssl_context=client_ctx,
        ) as route:
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=15.0,
            )
            assert status == 502
            assert json.loads(data)["error"]["code"] == "upstream_error"
            assert route.using_backend is False
            assert gw.models_check_count == 1
            assert len(be.calls) == 0


def test_lost_reply_after_full_send_with_good_key_returns_502_and_next_call_asks_gateway() -> (
    None
):
    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        idx: int,
    ) -> None:
        body = _read_remaining_body(conn, head)
        if idx == 1:
            return
        _write_raw_response(
            conn,
            200,
            "OK",
            json.dumps({"route": "gw", "len": len(body)}).encode("utf-8"),
        )

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status1, _, data1, _ = _request(
                route.base_url, token=route.local_token, body=b'{"call":1}'
            )
            assert status1 == 502
            assert json.loads(data1)["error"]["code"] == "upstream_error"
            assert route.using_backend is False
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 0

            status2, _, data2, _ = _request(
                route.base_url, token=route.local_token, body=b'{"call":2}'
            )
            assert status2 == 200
            assert json.loads(data2)["route"] == "gw"
            assert gw.call_count == 2
            assert len(be.calls) == 0


def test_lost_reply_after_full_send_with_refused_key_routes_next_call_to_backend() -> (
    None
):
    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _read_remaining_body(conn, head)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(
            lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status1, _, _, _ = _request(
                route.base_url, token=route.local_token, body=b'{"call":1}'
            )
            assert status1 == 502
            assert len(be.calls) == 0
            assert route.using_backend is False
            assert gw.call_count == 1
            assert gw.models_check_count == 1

            # Next call skips gateway completely and moves on backend's answer.
            status2, _, data2, _ = _request(
                route.base_url, token=route.local_token, body=b'{"call":2}'
            )
            assert status2 == 200
            assert data2 == b'{"route":"be"}'
            assert route.using_backend is True
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 1


def test_reply_timeout_after_full_send_returns_504_without_key_check() -> None:
    release = threading.Event()

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        idx: int,
    ) -> None:
        _read_remaining_body(conn, head)
        if idx == 1:
            release.wait(timeout=5.0)
            return
        _write_raw_response(conn, 200, "OK", b'{"route":"gw"}')

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            read_timeout=0.25,
        ) as route:
            try:
                status1, _, data1, _ = _request(
                    route.base_url, token=route.local_token, body=b'{"call":1}'
                )
                assert status1 == 504
                assert json.loads(data1)["error"]["code"] == "upstream_timeout"
                assert gw.call_count == 1
                assert gw.models_check_count == 0
                assert len(be.calls) == 0
                assert route.using_backend is False

                status2, _, data2, _ = _request(
                    route.base_url, token=route.local_token, body=b'{"call":2}'
                )
                assert status2 == 200
                assert data2 == b'{"route":"gw"}'
                assert gw.call_count == 2
                assert gw.models_check_count == 0
                assert len(be.calls) == 0
            finally:
                release.set()


def test_send_failed_refused_and_backend_401_returns_no_retry_401_without_moving() -> (
    None
):
    payload = _large_body()
    be_statuses = [401, 200]

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    def be_reply(_h, _c, idx: int) -> StubResponse:
        status = be_statuses[min(idx - 1, len(be_statuses) - 1)]
        if status == 401:
            return _error_response(401, "invalid_api_key", "be-401")
        return StubResponse(status=200, body=b'{"route":"be"}')

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status1, headers1, data1, _ = _request(
                route.base_url, token=route.local_token, body=payload, timeout=15.0
            )
            assert status1 == 401
            assert headers1.get("x-should-retry") == "false"
            assert b"be-401" in data1
            assert route.using_backend is False
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 1

            # Refusal flag is sticky: next call skips gateway and moves when backend accepts.
            status2, _, data2, _ = _request(
                route.base_url, token=route.local_token, body=b'{"next":true}'
            )
            assert status2 == 200
            assert data2 == b'{"route":"be"}'
            assert route.using_backend is True
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 2


def test_moved_reading_after_refused_key_check_does_not_mark_later_backend_401_no_retry() -> (
    None
):
    payload = _large_body()
    be_statuses = [200, 401]

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    def be_reply(_h: Any, _c: Any, idx: int) -> StubResponse:
        status = be_statuses[min(idx - 1, len(be_statuses) - 1)]
        if status == 401:
            return _error_response(401, "invalid_api_key", "be-401")
        return StubResponse(status=200, body=b'{"route":"be"}')

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status1, _, data1, _ = _request(
                route.base_url, token=route.local_token, body=payload, timeout=15.0
            )
            assert status1 == 200
            assert data1 == b'{"route":"be"}'
            assert route.using_backend is True
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 1

            status2, headers2, data2, _ = _request(
                route.base_url, token=route.local_token, body=b'{"follow_up":true}'
            )
            assert status2 == 401
            assert b"be-401" in data2
            assert "x-should-retry" not in headers2
            assert route.using_backend is True
            assert gw.call_count == 1
            assert gw.models_check_count == 1
            assert len(be.calls) == 2


@pytest.mark.parametrize(
    "check_case",
    [
        "status_503",
        "status_403_scope",
        "status_403_model",
        "status_402_budget_unreadable",
        "status_429",
        "status_401_other_code",
        "status_401_no_code",
        "status_401_malformed_json",
        "status_401_truncated_body",
        "timeout",
        "cannot_connect",
    ],
)
def test_key_check_non_refusal_outcomes_return_502_without_calling_backend(
    check_case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _large_body()
    release = threading.Event()
    connect_attempts = 0
    orig_connect = http.client.HTTPConnection.connect

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        if check_case == "status_503":
            _write_raw_response(
                conn,
                503,
                "Service Unavailable",
                b'{"error":{"code":"gateway_starting","message":"starting"}}',
            )
        elif check_case == "status_403_scope":
            _write_raw_response(
                conn,
                403,
                "Forbidden",
                b'{"error":{"code":"key_scope_denied","message":"scope"}}',
            )
        elif check_case == "status_403_model":
            _write_raw_response(
                conn,
                403,
                "Forbidden",
                b'{"error":{"code":"model_not_permitted","message":"model"}}',
            )
        elif check_case == "status_402_budget_unreadable":
            _write_raw_response(
                conn,
                402,
                "Payment Required",
                json.dumps(
                    {
                        "error": {
                            "code": "agent_key_budget_exhausted",
                            "message": f"budget {BUDGET_UNREADABLE_MARKER}",
                        }
                    }
                ).encode("utf-8"),
            )
        elif check_case == "status_429":
            _write_raw_response(
                conn,
                429,
                "Too Many Requests",
                b'{"error":{"code":"rate_limit_exceeded","message":"slow down"}}',
            )
        elif check_case == "status_401_other_code":
            _write_raw_response(
                conn,
                401,
                "Unauthorized",
                b'{"error":{"code":"provider_401","message":"upstream"}}',
            )
        elif check_case == "status_401_no_code":
            _write_raw_response(
                conn,
                401,
                "Unauthorized",
                b'{"error":{"message":"unauthorized"}}',
            )
        elif check_case == "status_401_malformed_json":
            _write_raw_response(conn, 401, "Unauthorized", b"not-json")
        elif check_case == "status_401_truncated_body":
            _write_raw_response(
                conn,
                401,
                "Unauthorized",
                b'{"error":{"code":"invalid_',
                content_length=200,
            )
        elif check_case == "timeout":
            release.wait(timeout=5.0)

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        if check_case == "cannot_connect":

            def fail_check_connect(self):
                nonlocal connect_attempts
                if self.port == gw.port:
                    connect_attempts += 1
                    if connect_attempts >= 2:
                        raise ConnectionRefusedError("check connection refused")
                return orig_connect(self)

            monkeypatch.setattr(
                http.client.HTTPConnection, "connect", fail_check_connect
            )

        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            key_check_connect_timeout=0.5,
            key_check_read_timeout=0.2 if check_case == "timeout" else 5.0,
        ) as route:
            try:
                status, _, data, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=15.0,
                )
                assert status == 502
                assert json.loads(data)["error"]["code"] == "upstream_error"
                assert route.using_backend is False
                assert len(be.calls) == 0
                if check_case == "cannot_connect":
                    assert connect_attempts == 2
                else:
                    assert gw.models_check_count == 1
            finally:
                release.set()


def test_key_check_recognizes_gateway_openai_401_shape_and_joins_base_path() -> None:
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(
            conn,
            401,
            "Unauthorized",
            _GATEWAY_OPENAI_401_BODY,
            extra_headers=(("WWW-Authenticate", 'Bearer realm="agentcc-gateway"'),),
        )

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            base_path="/gw-prefix",
            rcvbuf=32768,
        ) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(
            gw.url + "/",
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
        ) as route:
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=15.0,
            )
            assert status == 200
            assert json.loads(data) == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is True
            assert gw.models_check_count == 1
            assert gw.models_checks[0].path == "/gw-prefix/v1/models"
            assert gw.models_checks[0].headers["authorization"] == (
                f"Bearer {GATEWAY_KEY}"
            )
            assert gw.models_checks[0].headers["accept-encoding"] == "identity"


def test_forty_concurrent_failed_uploads_share_one_key_check_within_time_bound() -> (
    None
):
    count = 40
    barrier = threading.Barrier(count, timeout=15.0)
    # 4 MiB exceeds loopback send+receive socket buffers so all 40 block inside endheaders.
    payload_base = _large_body(4 * 1024 * 1024)
    key_check_connect = 2.0
    key_check_read = 2.0
    backend_durations: list[float] = []
    backend_lock = threading.Lock()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        barrier.wait()
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        time.sleep(0.15)
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    def be_on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        t0 = time.monotonic()
        cl = int(head.headers.get("content-length") or 0)
        hasher = hashlib.sha256()
        hasher.update(head.rest)
        read_total = len(head.rest)
        while read_total < cl:
            part = conn.recv(min(65536, cl - read_total))
            if not part:
                break
            hasher.update(part)
            read_total += len(part)
        _write_raw_response(
            conn,
            200,
            "OK",
            json.dumps({"len": read_total, "sha256": hasher.hexdigest()}).encode(
                "utf-8"
            ),
        )
        with backend_lock:
            backend_durations.append(time.monotonic() - t0)

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
            backlog=128,
        ) as gw,
        _RawGatewayStub(
            on_request=be_on_request,
            base_path="/simulate/api/agent-reading-model",
            backlog=128,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            key_check_connect_timeout=key_check_connect,
            key_check_read_timeout=key_check_read,
        ) as route:
            results: list[tuple[int, dict[str, Any], str, float]] = []
            errors: list[BaseException] = []
            res_lock = threading.Lock()

            def worker(idx: int) -> None:
                marker = f"w{idx:02d}".encode("ascii")
                body = marker + payload_base[len(marker) :]
                expected_sha = hashlib.sha256(body).hexdigest()
                started = time.monotonic()
                try:
                    status, _, data, _ = _request(
                        route.base_url,
                        token=route.local_token,
                        body=body,
                        timeout=15.0,
                    )
                    elapsed = time.monotonic() - started
                    with res_lock:
                        results.append(
                            (status, json.loads(data), expected_sha, elapsed)
                        )
                except BaseException as exc:  # noqa: BLE001
                    with res_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20.0)

            assert not errors
            assert len(results) == count
            non_200 = [(s, p) for s, p, _, _ in results if s != 200]
            assert not non_200, non_200[:5]
            assert all(
                parsed["sha256"] == expected_sha
                for _, parsed, expected_sha, _ in results
            )
            assert gw.models_check_count == 1
            assert be.call_count == count
            assert route.using_backend is True
            max_backend = max(backend_durations) if backend_durations else 0.0
            bound = 2 * (key_check_connect + key_check_read) + max_backend
            assert all(elapsed <= bound for _, _, _, elapsed in results), (
                max(e for _, _, _, e in results),
                bound,
            )


def test_forty_concurrent_failed_uploads_not_refused_share_one_check_without_persisting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    count = 40
    barrier = threading.Barrier(count, timeout=15.0)
    payload = _large_body(4 * 1024 * 1024)
    key_check_connect = 2.0
    key_check_read = 2.0
    all_waiting = threading.Event()
    wait_entries = 0

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        idx: int,
    ) -> None:
        if idx <= count:
            barrier.wait()
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        idx: int,
    ) -> None:
        if idx == 1:
            all_waiting.wait(timeout=15.0)
        _write_raw_response(
            conn,
            503,
            "Service Unavailable",
            b'{"error":{"code":"gateway_starting","message":"starting"}}',
        )

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
            backlog=128,
        ) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            key_check_connect_timeout=key_check_connect,
            key_check_read_timeout=key_check_read,
        ) as route:
            orig_wait = route._check_cond.wait
            orig_check = route._is_gateway_key_refused
            check_elapsed: list[float] = []
            elapsed_lock = threading.Lock()

            def tracked_wait(*args: Any, **kwargs: Any) -> bool:
                # Caller holds route._lock via `with route._check_cond:`.
                nonlocal wait_entries
                wait_entries += 1
                if wait_entries == count - 1:
                    all_waiting.set()
                return orig_wait(*args, **kwargs)

            def tracked_check(*, skip_if_moved: bool = False) -> bool:
                started = time.monotonic()
                try:
                    return orig_check(skip_if_moved=skip_if_moved)
                finally:
                    with elapsed_lock:
                        check_elapsed.append(time.monotonic() - started)

            monkeypatch.setattr(route._check_cond, "wait", tracked_wait)
            monkeypatch.setattr(route, "_is_gateway_key_refused", tracked_check)

            statuses: list[int] = []
            errors: list[BaseException] = []
            res_lock = threading.Lock()

            def worker() -> None:
                try:
                    status, _, _, _ = _request(
                        route.base_url,
                        token=route.local_token,
                        body=payload,
                        timeout=15.0,
                    )
                    with res_lock:
                        statuses.append(status)
                except BaseException as exc:  # noqa: BLE001
                    with res_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(count)]
            try:
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20.0)
            finally:
                all_waiting.set()

            assert not errors
            assert statuses == [502] * count
            checks_during_burst = gw.models_check_count
            assert 1 <= checks_during_burst <= 2
            assert len(be.calls) == 0
            assert route.using_backend is False
            assert len(check_elapsed) == count
            assert max(check_elapsed) <= 2 * (key_check_connect + key_check_read)

            # Not-refused is not persisted: a later failure runs a fresh check.
            status_after, _, _, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=15.0,
            )
            assert status_after == 502
            assert gw.models_check_count == checks_during_burst + 1
            assert len(be.calls) == 0


def test_stale_check_answer_not_shared_with_later_wave_of_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _large_body(4 * 1024 * 1024)
    expected_sha = hashlib.sha256(payload).hexdigest()
    wave_count = 5
    check1_started = threading.Event()
    wave_entered_check = threading.Event()
    release_check1 = threading.Event()
    entered_count = 0
    enter_lock = threading.Lock()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        idx: int,
    ) -> None:
        if idx == 1:
            check1_started.set()
            release_check1.wait(timeout=5.0)
            _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')
            return
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            orig_check = route._is_gateway_key_refused

            def tracked_check(*, skip_if_moved: bool = False) -> bool:
                nonlocal entered_count
                with enter_lock:
                    entered_count += 1
                    if entered_count == 1 + wave_count:
                        wave_entered_check.set()
                return orig_check(skip_if_moved=skip_if_moved)

            monkeypatch.setattr(route, "_is_gateway_key_refused", tracked_check)

            res1: list[int] = []
            wave_results: list[tuple[int, bytes]] = []
            res_lock = threading.Lock()

            def run_call1() -> None:
                s, _, _, _ = _request(
                    route.base_url, token=route.local_token, body=payload, timeout=15.0
                )
                res1.append(s)

            def run_wave_call() -> None:
                s, _, body, _ = _request(
                    route.base_url, token=route.local_token, body=payload, timeout=15.0
                )
                with res_lock:
                    wave_results.append((s, body))

            t1 = threading.Thread(target=run_call1)
            wave_threads = [
                threading.Thread(target=run_wave_call) for _ in range(wave_count)
            ]
            try:
                t1.start()
                assert check1_started.wait(timeout=5.0)

                for t in wave_threads:
                    t.start()
                assert wave_entered_check.wait(timeout=10.0)
                time.sleep(0.05)
            finally:
                release_check1.set()

            t1.join(timeout=15.0)
            for t in wave_threads:
                t.join(timeout=15.0)

            assert res1 == [502]
            assert len(wave_results) == wave_count
            assert all(s == 200 for s, _ in wave_results)
            assert all(
                json.loads(body) == {"len": len(payload), "sha256": expected_sha}
                for _, body in wave_results
            )
            assert gw.models_check_count == 2
            assert route.using_backend is True
            assert len(be.calls) == wave_count


def test_waiter_never_waits_for_more_than_two_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _large_body(4 * 1024 * 1024)
    check_started = {i: threading.Event() for i in (1, 2, 3)}
    release_check = {i: threading.Event() for i in (1, 2, 3)}
    waited_at: dict[int, threading.Event] = {
        2: threading.Event(),
        3: threading.Event(),
        5: threading.Event(),
    }
    wait_entries = 0

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        idx: int,
    ) -> None:
        if idx in check_started:
            check_started[idx].set()
            release_check[idx].wait(timeout=10.0)
        _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            orig_wait = route._check_cond.wait

            def tracked_wait(*args: Any, **kwargs: Any) -> bool:
                # Caller holds route._lock via `with route._check_cond:`.
                nonlocal wait_entries
                wait_entries += 1
                if wait_entries in waited_at:
                    waited_at[wait_entries].set()
                return orig_wait(*args, **kwargs)

            monkeypatch.setattr(route._check_cond, "wait", tracked_wait)

            outcomes: dict[str, int] = {}
            out_lock = threading.Lock()

            def run_named(name: str) -> None:
                s, _, _, _ = _request(
                    route.base_url, token=route.local_token, body=payload, timeout=15.0
                )
                with out_lock:
                    outcomes[name] = s

            t1 = threading.Thread(target=run_named, args=("call1",))
            ta = threading.Thread(target=run_named, args=("waiter_a",))
            tb = threading.Thread(target=run_named, args=("waiter_b",))
            t3 = threading.Thread(target=run_named, args=("call3",))
            t4 = threading.Thread(target=run_named, args=("call4",))
            try:
                t1.start()
                assert check_started[1].wait(timeout=5.0)

                # Waiters A and B both enter _check_cond.wait() while check 1 is held (noted = 1).
                ta.start()
                tb.start()
                assert waited_at[2].wait(timeout=10.0)

                release_check[1].set()
                assert check_started[2].wait(timeout=5.0)
                assert waited_at[3].wait(timeout=5.0)

                # Calls 3 and 4 both enter _check_cond.wait() while check 2 is held (noted = 2).
                t3.start()
                t4.start()
                assert waited_at[5].wait(timeout=10.0)

                release_check[2].set()
                assert check_started[3].wait(timeout=5.0)

                # Waiters A and B must both finish when check 2 ends, while check 3 is still held.
                ta.join(timeout=3.0)
                tb.join(timeout=3.0)
                assert not ta.is_alive()
                assert not tb.is_alive()
                assert not release_check[3].is_set()
                assert outcomes["waiter_a"] == 502
                assert outcomes["waiter_b"] == 502
            finally:
                for ev in release_check.values():
                    ev.set()

            t1.join(timeout=5.0)
            t3.join(timeout=5.0)
            t4.join(timeout=5.0)
            assert gw.models_check_count == 3
            assert len(be.calls) == 0


def test_using_backend_and_close_return_promptly_while_check_is_held_open() -> None:
    payload = _large_body(4 * 1024 * 1024)
    check_started = threading.Event()
    release_check = threading.Event()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        check_started.set()
        release_check.wait(timeout=5.0)
        _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        route = ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN)
        t = threading.Thread(
            target=lambda: _request(
                route.base_url, token=route.local_token, body=payload, timeout=15.0
            ),
            daemon=True,
        )
        try:
            t.start()
            assert check_started.wait(timeout=5.0)

            t0 = time.monotonic()
            assert route.using_backend is False
            assert time.monotonic() - t0 < 0.5

            t1 = time.monotonic()
            route.close()
            assert time.monotonic() - t1 < 1.0
        finally:
            release_check.set()
            route.close()
            t.join(timeout=5.0)


def test_mixed_sizes_in_flight_large_call_checks_key_after_small_401_moves_reading() -> (
    None
):
    large_payload = _large_body()
    expected_sha = hashlib.sha256(large_payload).hexdigest()
    large_started = threading.Event()
    release_large = threading.Event()

    def on_request(
        conn: socket.socket,
        raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        cl = int(head.headers.get("content-length") or 0)
        if cl >= len(large_payload):
            large_started.set()
            release_large.wait(timeout=10.0)
            _rst_drop(raw)
            return
        _read_remaining_body(conn, head)
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            large_res: list[tuple[int, bytes]] = []

            def run_large() -> None:
                s, _, body, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=large_payload,
                    timeout=15.0,
                )
                large_res.append((s, body))

            t_large = threading.Thread(target=run_large)
            try:
                t_large.start()
                assert large_started.wait(timeout=5.0)

                # Small call gets a readable 401 and moves the reading without setting the check flag.
                s_small, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"small":true}',
                    timeout=10.0,
                )
                assert s_small == 200
                assert route.using_backend is True
                assert gw.models_check_count == 0
            finally:
                release_large.set()

            t_large.join(timeout=15.0)
            assert len(large_res) == 1
            assert large_res[0][0] == 200
            assert json.loads(large_res[0][1]) == {
                "len": len(large_payload),
                "sha256": expected_sha,
            }
            assert gw.models_check_count == 1
            assert len(be.calls) == 2


def test_in_flight_send_failed_after_flag_and_move_uses_backend_without_rechecking() -> (
    None
):
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()
    held_started = threading.Event()
    release_held = threading.Event()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        idx: int,
    ) -> None:
        if idx == 1:
            held_started.set()
            release_held.wait(timeout=10.0)
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            held_res: list[tuple[int, bytes]] = []

            def run_held() -> None:
                s, _, body, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=15.0,
                )
                held_res.append((s, body))

            t_held = threading.Thread(target=run_held)
            try:
                # Hold call 1 in flight on gateway before call 2 sets the flag and moves the reading.
                t_held.start()
                assert held_started.wait(timeout=5.0)

                s2, _, body2, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=15.0,
                )
                assert s2 == 200
                assert json.loads(body2) == {
                    "len": len(payload),
                    "sha256": expected_sha,
                }
                assert route.using_backend is True
                assert gw.models_check_count == 1
            finally:
                release_held.set()

            t_held.join(timeout=15.0)
            assert len(held_res) == 1
            assert held_res[0][0] == 200
            assert json.loads(held_res[0][1]) == {
                "len": len(payload),
                "sha256": expected_sha,
            }
            assert gw.models_check_count == 1
            assert len(be.calls) == 2


def test_key_check_exception_counts_as_not_refused_without_wedging_later_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()
    probe_calls = 0

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    with (
        _RawGatewayStub(on_request=on_request, rcvbuf=32768) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:

            def flaky_probe() -> bool:
                nonlocal probe_calls
                probe_calls += 1
                if probe_calls == 1:
                    raise RuntimeError("unexpected check failure")
                return True

            monkeypatch.setattr(route, "_probe_gateway_key", flaky_probe)

            s1, _, _, _ = _request(
                route.base_url, token=route.local_token, body=payload, timeout=15.0
            )
            assert s1 == 502
            assert route.using_backend is False
            assert len(be.calls) == 0

            s2, _, data2, _ = _request(
                route.base_url, token=route.local_token, body=payload, timeout=15.0
            )
            assert s2 == 200
            assert json.loads(data2) == {"len": len(payload), "sha256": expected_sha}
            assert probe_calls == 2
            assert route.using_backend is True
            assert len(be.calls) == 1


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
@pytest.mark.parametrize("key_refused", [True, False], ids=["key_refused", "key_good"])
def test_stalled_peer_gives_up_at_send_timeout_then_checks_key(
    use_tls: bool,
    key_refused: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()
    release = threading.Event()
    models_checked = 0
    check_lock = threading.Lock()

    def on_raw(conn: socket.socket, _raw: socket.socket, conn_idx: int) -> None:
        nonlocal models_checked
        if conn_idx == 1:
            # Accept and never read or close.
            release.wait(timeout=10.0)
            return
        head = _read_http_head(conn)
        if head is not None and head.method == "GET" and head.path == "/v1/models":
            with check_lock:
                models_checked += 1
            if key_refused:
                _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)
            else:
                _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(
            on_raw_connection=on_raw,
            ssl_context=server_ctx,
            rcvbuf=32768,
        ) as gw,
        StubServer(
            _sha_backend_reply,
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=2.0,
            send_timeout=0.3,
            read_timeout=5.0,
            ssl_context=client_ctx,
        ) as route:
            try:
                started = time.monotonic()
                status, _, data, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=15.0,
                )
                elapsed = time.monotonic() - started
                assert elapsed < 4.0
                assert models_checked == 1
                if key_refused:
                    assert status == 200
                    assert json.loads(data) == {
                        "len": len(payload),
                        "sha256": expected_sha,
                    }
                    assert route.using_backend is True
                    assert len(be.calls) == 1
                else:
                    assert status == 504
                    assert json.loads(data)["error"]["code"] == "upstream_timeout"
                    assert route.using_backend is False
                    assert len(be.calls) == 0
            finally:
                release.set()


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
def test_stalled_backend_peer_returns_504_at_send_timeout_without_key_check(
    use_tls: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()
    release = threading.Event()

    def stalled_backend(
        _conn: socket.socket, _raw: socket.socket, _conn_idx: int
    ) -> None:
        release.wait(timeout=10.0)

    with (
        StubServer(
            lambda _h, _c, _i: _error_response(401, "invalid_api_key"),
            ssl_context=server_ctx,
        ) as gw,
        _RawGatewayStub(
            on_raw_connection=stalled_backend,
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
            rcvbuf=32768,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=2.0,
            send_timeout=0.3,
            read_timeout=5.0,
            ssl_context=client_ctx,
        ) as route:
            try:
                started = time.monotonic()
                status, _, data, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=15.0,
                )
                elapsed = time.monotonic() - started
                assert elapsed < 4.0
                assert status == 504
                parsed = json.loads(data)
                assert parsed["error"]["code"] == "upstream_timeout"
                assert "backend timed out" in parsed["error"]["message"]
                assert [c.path for c in gw.calls] == ["/v1/messages"]
            finally:
                release.set()


def test_large_body_stalled_upload_times_out_with_504_without_calling_backend() -> None:
    payload = _large_body()
    release = threading.Event()

    def on_raw(conn: socket.socket, _raw: socket.socket, conn_idx: int) -> None:
        if conn_idx == 1:
            release.wait(timeout=10.0)
            return
        head = _read_http_head(conn)
        if head is not None and head.method == "GET" and head.path == "/v1/models":
            _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(on_raw_connection=on_raw, rcvbuf=32768) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        # Default send_timeout is 60s, but read_timeout=0.2s clamps the send timeout to 0.2s.
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=1.0,
            read_timeout=0.2,
        ) as route:
            try:
                started = time.monotonic()
                status, _, data, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=10.0,
                )
                elapsed = time.monotonic() - started
                assert elapsed < 3.0
                assert status == 504
                assert json.loads(data)["error"]["code"] == "upstream_timeout"
                assert route.using_backend is False
                assert len(be.calls) == 0
            finally:
                release.set()


def test_key_check_timeouts_clamp_to_shorter_route_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    observed_open_args: list[tuple[float | None, float | None]] = []
    observed_conn_timeouts: list[float | None] = []
    connect_calls = 0
    orig_connect = http.client.HTTPConnection.connect

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _read_remaining_body(conn, head)

    def on_models(
        _conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        release.wait(timeout=5.0)

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):

        def spy_connect(self):
            nonlocal connect_calls
            if self.port == gw.port:
                connect_calls += 1
                observed_conn_timeouts.append(self.timeout)
            return orig_connect(self)

        monkeypatch.setattr(http.client.HTTPConnection, "connect", spy_connect)

        # Shorter route connect_timeout (0.25 s) and read_timeout (0.25 s) clamp the default 10 s check limits.
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=0.25,
            read_timeout=0.25,
        ) as route:
            orig_open = route._open_upstream

            def spy_open(
                target: Any,
                *,
                connect_timeout: float | None = None,
                read_timeout: float | None = None,
            ) -> http.client.HTTPConnection:
                if connect_timeout is not None or read_timeout is not None:
                    observed_open_args.append((connect_timeout, read_timeout))
                return orig_open(
                    target,
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                )

            monkeypatch.setattr(route, "_open_upstream", spy_open)
            try:
                started = time.monotonic()
                status, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"call":1}',
                    timeout=10.0,
                )
                elapsed = time.monotonic() - started
                assert status == 502
                assert elapsed < 2.0
                assert gw.models_check_count == 1
                assert len(be.calls) == 0
                assert observed_open_args == [(0.25, 0.25)]
                assert connect_calls == 2
                assert observed_conn_timeouts == [0.25, 0.25]
            finally:
                release.set()


def test_key_check_own_read_timeout_bounds_hanging_check_below_route_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    observed_open_args: list[tuple[float | None, float | None]] = []

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _read_remaining_body(conn, head)

    def on_models(
        _conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        release.wait(timeout=10.0)

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=5.0,
            read_timeout=5.0,
            key_check_connect_timeout=5.0,
            key_check_read_timeout=0.25,
        ) as route:
            orig_open = route._open_upstream

            def spy_open(
                target: Any,
                *,
                connect_timeout: float | None = None,
                read_timeout: float | None = None,
            ) -> http.client.HTTPConnection:
                if connect_timeout is not None or read_timeout is not None:
                    observed_open_args.append((connect_timeout, read_timeout))
                return orig_open(
                    target,
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                )

            monkeypatch.setattr(route, "_open_upstream", spy_open)
            try:
                started = time.monotonic()
                status, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"call":1}',
                    timeout=10.0,
                )
                elapsed = time.monotonic() - started
                assert status == 502
                assert elapsed < 2.0
                assert gw.models_check_count == 1
                assert len(be.calls) == 0
                assert route.using_backend is False
                assert observed_open_args == [(5.0, 0.25)]
            finally:
                release.set()


def test_key_check_own_connect_timeout_bounds_hanging_check_below_route_connect_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_ctx, client_ctx = _self_signed_tls_contexts(tmp_path)
    release = threading.Event()
    connect_lock = threading.Lock()
    check_connects = 0
    observed_conn_timeouts: list[float | None] = []
    orig_connect = http.client.HTTPSConnection.connect

    def on_raw(
        _conn: socket.socket,
        raw_conn: socket.socket,
        conn_idx: int,
    ) -> None:
        nonlocal check_connects
        if conn_idx == 1:
            tls_conn = server_ctx.wrap_socket(raw_conn, server_side=True)
            try:
                tls_conn.settimeout(5.0)
                head = _read_http_head(tls_conn)
                if head is not None:
                    _read_remaining_body(tls_conn, head)
            finally:
                tls_conn.close()
            return
        with connect_lock:
            check_connects += 1
        release.wait(timeout=10.0)

    with (
        _RawGatewayStub(on_raw_connection=on_raw) as gw,
        StubServer(
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
        ) as be,
    ):

        def spy_connect(self: http.client.HTTPSConnection) -> None:
            if self.port == gw.port:
                observed_conn_timeouts.append(self.timeout)
            return orig_connect(self)

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", spy_connect)

        with ModelRoute(
            f"https://127.0.0.1:{gw.port}",
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=5.0,
            read_timeout=5.0,
            key_check_connect_timeout=0.25,
            key_check_read_timeout=5.0,
            ssl_context=client_ctx,
        ) as route:
            try:
                started = time.monotonic()
                status, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"call":1}',
                    timeout=10.0,
                )
                elapsed = time.monotonic() - started
                assert status == 502
                assert elapsed < 2.0
                assert check_connects == 1
                assert len(be.calls) == 0
                assert route.using_backend is False
                assert observed_conn_timeouts == [5.0, 0.25]
            finally:
                release.set()


def test_key_check_200_with_huge_body_returns_promptly_without_reading_body() -> None:
    payload = _large_body()
    release = threading.Event()

    def on_request(
        _conn: socket.socket,
        raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _rst_drop(raw)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        # Advertise 50 MiB and stall before sending the body; check must close after headers.
        conn.sendall(
            (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: 52428800\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
        )
        release.wait(timeout=5.0)

    with (
        _RawGatewayStub(
            on_request=on_request,
            on_models=on_models,
            rcvbuf=32768,
        ) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            key_check_read_timeout=5.0,
        ) as route:
            try:
                started = time.monotonic()
                status, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=payload,
                    timeout=15.0,
                )
                elapsed = time.monotonic() - started
                assert status == 502
                assert elapsed < 2.0
                assert gw.models_check_count == 1
                assert len(be.calls) == 0
            finally:
                release.set()


def test_large_body_healthy_200_over_tls_completes_under_backpressure(
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = _self_signed_tls_contexts(tmp_path)
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()
    received: dict[str, Any] = {}

    def slow_reader(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        assert head.headers.get("content-length") == str(len(payload))
        assert "transfer-encoding" not in head.headers
        content_length = int(head.headers["content-length"])
        hasher = hashlib.sha256()
        hasher.update(head.rest)
        read_total = len(head.rest)
        chunks = 0
        while read_total < content_length:
            piece = conn.recv(min(16384, content_length - read_total))
            if not piece:
                break
            hasher.update(piece)
            read_total += len(piece)
            chunks += 1
            if chunks % 16 == 0:
                time.sleep(0.005)
        received["len"] = read_total
        received["sha256"] = hasher.hexdigest()
        _write_raw_response(
            conn,
            200,
            "OK",
            json.dumps(received).encode("utf-8"),
        )

    with (
        _RawGatewayStub(on_request=slow_reader, ssl_context=server_ctx) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            ssl_context=client_ctx,
        ) as route:
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=20.0,
            )
            assert status == 200
            assert json.loads(data) == {"len": len(payload), "sha256": expected_sha}
            assert received == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is False
            assert len(be.calls) == 0


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
def test_slow_healthy_upload_exceeding_send_timeout_completes_via_sliced_writes(
    use_tls: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()
    received: dict[str, Any] = {}

    def slow_reader(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        content_length = int(head.headers["content-length"])
        hasher = hashlib.sha256()
        hasher.update(head.rest)
        read_total = len(head.rest)
        next_pause_at = 65536
        while read_total < content_length:
            piece = conn.recv(min(16384, content_length - read_total))
            if not piece:
                return
            hasher.update(piece)
            read_total += len(piece)
            if read_total >= next_pause_at and read_total < content_length:
                time.sleep(0.025)
                next_pause_at = ((read_total // 65536) + 1) * 65536
        received["len"] = read_total
        received["sha256"] = hasher.hexdigest()
        _write_raw_response(
            conn,
            200,
            "OK",
            json.dumps(received).encode("utf-8"),
        )

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    with (
        _RawGatewayStub(
            on_request=slow_reader,
            on_models=on_models,
            ssl_context=server_ctx,
            rcvbuf=16384,
        ) as gw,
        StubServer(
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            send_timeout=0.5,
            read_timeout=15.0,
            ssl_context=client_ctx,
        ) as route:
            started = time.monotonic()
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=20.0,
            )
            elapsed = time.monotonic() - started
            assert elapsed > 0.5
            assert status == 200
            assert json.loads(data) == {"len": len(payload), "sha256": expected_sha}
            assert received == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is False
            assert gw.models_check_count == 0
            assert len(be.calls) == 0


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
def test_unasked_100_continue_during_large_upload_completes_with_200(
    use_tls: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        assert "expect" not in head.headers
        assert head.headers.get("content-length") == str(len(payload))
        conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        body = _read_remaining_body(conn, head)
        _write_raw_response(
            conn,
            200,
            "OK",
            json.dumps(
                {"len": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            ).encode("utf-8"),
        )

    with (
        _RawGatewayStub(on_request=on_request, ssl_context=server_ctx) as gw,
        StubServer(
            base_path="/simulate/api/agent-reading-model",
            ssl_context=server_ctx,
        ) as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            ssl_context=client_ctx,
        ) as route:
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=20.0,
            )
            assert status == 200
            assert json.loads(data) == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is False
            assert gw.models_check_count == 0
            assert len(be.calls) == 0


def test_no_key_check_after_reading_has_moved_or_on_backend_failure() -> None:
    payload = _large_body()

    def be_on_request(
        conn: socket.socket,
        raw: socket.socket,
        head: _RawRequestHead,
        idx: int,
    ) -> None:
        if idx == 1:
            _read_remaining_body(conn, head)
            _write_raw_response(conn, 200, "OK", b'{"moved":true}')
            return
        _rst_drop(raw)

    with (
        StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw,
        _RawGatewayStub(
            on_request=be_on_request,
            base_path="/simulate/api/agent-reading-model",
            rcvbuf=32768,
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            # First call moves the reading to backend.
            s1, _, _, _ = _request(
                route.base_url, token=route.local_token, body=b'{"init":1}'
            )
            assert s1 == 200
            assert route.using_backend is True
            assert [c.path for c in gw.calls] == ["/v1/messages"]

            # Second call fails mid-send on backend: 502 and no /v1/models check on gateway.
            s2, _, data2, _ = _request(
                route.base_url, token=route.local_token, body=payload, timeout=15.0
            )
            assert s2 == 502
            assert json.loads(data2)["error"]["code"] == "upstream_error"
            assert [c.path for c in gw.calls] == ["/v1/messages"]

    # Also verify a backend failure before the reading has moved triggers no key check.
    with (
        StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw2,
        _RawGatewayStub(
            on_request=lambda _c, raw, _h, _i: _rst_drop(raw),
            base_path="/simulate/api/agent-reading-model",
            rcvbuf=32768,
        ) as be2,
    ):
        with ModelRoute(gw2.url, GATEWAY_KEY, be2.url, BACKEND_TOKEN) as route2:
            s3, _, data3, _ = _request(
                route2.base_url, token=route2.local_token, body=payload, timeout=15.0
            )
            assert s3 == 502
            assert json.loads(data3)["error"]["code"] == "upstream_error"
            assert route2.using_backend is False
            assert [c.path for c in gw2.calls] == ["/v1/messages"]


def test_lost_reply_after_reading_has_moved_starts_no_key_check() -> None:
    call1_sent = threading.Event()
    release_call1 = threading.Event()

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        idx: int,
    ) -> None:
        _read_remaining_body(conn, head)
        if idx == 1:
            call1_sent.set()
            release_call1.wait(timeout=10.0)
            # Close without sending any reply so call 1 hits Reply lost after call 2 moved the reading.
            return
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(
            lambda _h, _c, _i: StubResponse(status=200, body=b'{"route":"be"}'),
            base_path="/simulate/api/agent-reading-model",
        ) as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            res1: list[int] = []

            def run_call1() -> None:
                s, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"call":1}',
                    timeout=10.0,
                )
                res1.append(s)

            t1 = threading.Thread(target=run_call1)
            try:
                t1.start()
                assert call1_sent.wait(timeout=5.0)

                s2, _, _, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"call":2}',
                    timeout=10.0,
                )
                assert s2 == 200
                assert route.using_backend is True
                assert gw.models_check_count == 0
            finally:
                release_call1.set()

            t1.join(timeout=10.0)
            assert res1 == [502]
            assert gw.models_check_count == 0
            assert len(be.calls) == 1


@pytest.mark.parametrize("target_side", ["gateway", "backend"])
def test_reply_slower_than_connect_and_send_timeouts_still_arrives(
    target_side: str,
) -> None:
    def slow_reply(_h, call: RecordedCall, _idx: int) -> StubResponse:
        if call.path.endswith("/prime"):
            return StubResponse(status=200, body=b'{"primed":true}')
        # Exceed both connect_timeout (0.2 s) and send_timeout (0.25 s).
        time.sleep(0.6)
        return StubResponse(status=200, body=b'{"slow":"ok"}')

    def gw_reply(handler, call: RecordedCall, idx: int) -> StubResponse:
        if target_side == "backend":
            return _error_response(401, "invalid_api_key")
        return slow_reply(handler, call, idx)

    with (
        StubServer(gw_reply) as gw,
        StubServer(slow_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=0.2,
            send_timeout=0.25,
            read_timeout=5.0,
        ) as route:
            if target_side == "backend":
                s0, _, _, _ = _request(
                    route.base_url, path="/v1/prime", token=route.local_token
                )
                assert s0 == 200
                assert route.using_backend is True

            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=b'{"payload":"non-empty"}',
                timeout=10.0,
            )
            assert status == 200
            assert data == b'{"slow":"ok"}'


def test_tls_stub_closes_raw_socket_when_handshake_fails(tmp_path: Path) -> None:
    server_ctx, _ = _self_signed_tls_contexts(tmp_path)
    with _RawGatewayStub(ssl_context=server_ctx) as tls_stub:
        with socket.create_connection(
            ("127.0.0.1", tls_stub.port), timeout=5.0
        ) as sock:
            # Send plain HTTP bytes to a TLS listener to force a handshake failure.
            sock.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            try:
                sock.recv(1024)
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and tls_stub.closed_raw_sockets < 1:
            time.sleep(0.01)
        assert tls_stub.handshake_failures == 1
        assert tls_stub.closed_raw_sockets == 1


@pytest.mark.parametrize(
    ("cut_mode", "key_refused", "backend_status", "expected_status", "expected_moved"),
    [
        ("eof", True, 200, 200, True),
        ("eof", True, 401, 401, False),
        ("eof", False, 200, 502, False),
        ("timeout", True, 200, 200, True),
        ("timeout", False, 200, 504, False),
    ],
    ids=[
        "eof_refused_be_ok",
        "eof_refused_be_401",
        "eof_good_key_502",
        "timeout_refused_be_ok",
        "timeout_good_key_504",
    ],
)
def test_gateway_401_with_truncated_body_checks_key_and_routes_per_result(
    cut_mode: str,
    key_refused: bool,
    backend_status: int,
    expected_status: int,
    expected_moved: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    gw_socks: list[socket.socket] = []
    gw_answers: list[http.client.HTTPResponse] = []
    closed_before_check: list[tuple[bool, bool]] = []
    orig_connect = http.client.HTTPConnection.connect
    orig_getresponse = http.client.HTTPConnection.getresponse

    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _read_remaining_body(conn, head)
        _write_raw_response(
            conn,
            401,
            "Unauthorized",
            b'{"error":{"code":"invalid_',
            content_length=200,
        )
        if cut_mode == "timeout":
            release.wait(timeout=5.0)

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        if key_refused:
            _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)
        else:
            _write_raw_response(conn, 200, "OK", b'{"object":"list","data":[]}')

    def be_reply(_h, _c, _idx: int) -> StubResponse:
        if backend_status == 401:
            return _error_response(401, "invalid_api_key", "be-401")
        return StubResponse(status=200, body=b'{"route":"be"}')

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):

        def tracked_connect(self):
            if self.port == gw.port and gw_socks:
                closed_before_check.append(
                    (
                        all(s.fileno() == -1 for s in gw_socks),
                        all(a.isclosed() for a in gw_answers),
                    )
                )
            res = orig_connect(self)
            if self.port == gw.port and self.sock is not None:
                gw_socks.append(self.sock)
            return res

        def tracked_getresponse(self, *args, **kwargs):
            resp = orig_getresponse(self, *args, **kwargs)
            if self.port == gw.port:
                gw_answers.append(resp)
            return resp

        monkeypatch.setattr(http.client.HTTPConnection, "connect", tracked_connect)
        monkeypatch.setattr(
            http.client.HTTPConnection, "getresponse", tracked_getresponse
        )

        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            read_timeout=0.25 if cut_mode == "timeout" else READ_TIMEOUT_SECONDS,
        ) as route:
            try:
                status, headers, data, _ = _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"prompt":"hello"}',
                )
                assert status == expected_status
                assert route.using_backend is expected_moved
                assert gw.models_check_count == 1
                assert closed_before_check == [(True, True)]
                if key_refused:
                    assert len(be.calls) == 1
                    assert be.calls[0].body == b'{"prompt":"hello"}'
                    if backend_status == 401:
                        assert headers.get("x-should-retry") == "false"
                else:
                    assert len(be.calls) == 0
                    expected_code = (
                        "upstream_timeout"
                        if cut_mode == "timeout"
                        else "upstream_error"
                    )
                    assert json.loads(data)["error"]["code"] == expected_code
            finally:
                release.set()


def test_gateway_403_with_truncated_body_does_not_check_key_or_call_backend() -> None:
    def on_request(
        conn: socket.socket,
        _raw: socket.socket,
        head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _read_remaining_body(conn, head)
        _write_raw_response(
            conn,
            403,
            "Forbidden",
            b'{"error":{"code":"model_',
            content_length=200,
        )

    def on_models(
        conn: socket.socket,
        _raw: socket.socket,
        _head: _RawRequestHead,
        _idx: int,
    ) -> None:
        _write_raw_response(conn, 401, "Unauthorized", _GATEWAY_OPENAI_401_BODY)

    with (
        _RawGatewayStub(on_request=on_request, on_models=on_models) as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            with pytest.raises((http.client.HTTPException, OSError)):
                _request(
                    route.base_url,
                    token=route.local_token,
                    body=b'{"prompt":"hello"}',
                )
            assert gw.models_check_count == 0
            assert len(be.calls) == 0
            assert route.using_backend is False


@pytest.mark.parametrize(
    "param_name",
    [
        "connect_timeout",
        "send_timeout",
        "read_timeout",
        "key_check_connect_timeout",
        "key_check_read_timeout",
    ],
)
@pytest.mark.parametrize(
    "bad_value",
    [0.0, -1.0, float("inf"), float("-inf"), float("nan"), True],
)
def test_constructor_rejects_non_finite_or_non_positive_timeouts(
    param_name: str,
    bad_value: Any,
) -> None:
    with pytest.raises(ValueError):
        ModelRoute(
            "https://gw.test",
            GATEWAY_KEY,
            "https://be.test",
            BACKEND_TOKEN,
            **{param_name: bad_value},
        )


def test_thread_creation_error_closes_bound_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound_ports: list[int] = []
    closed_ports: list[int] = []
    orig_bind = _RouteHTTPServer.server_bind
    orig_close = _RouteHTTPServer.server_close

    def spy_bind(self):
        orig_bind(self)
        bound_ports.append(int(self.server_address[1]))

    def spy_close(self):
        closed_ports.append(int(self.server_address[1]))
        orig_close(self)

    def fail_thread(*_args, **_kwargs):
        raise RuntimeError("thread allocation failed")

    monkeypatch.setattr(_RouteHTTPServer, "server_bind", spy_bind)
    monkeypatch.setattr(_RouteHTTPServer, "server_close", spy_close)
    monkeypatch.setattr(threading, "Thread", fail_thread)

    with pytest.raises(RuntimeError, match="thread allocation failed"):
        ModelRoute(
            "https://gateway.example.test",
            GATEWAY_KEY,
            "https://backend.example.test/simulate/api/agent-reading-model",
            BACKEND_TOKEN,
        )

    assert len(bound_ports) == 1
    assert closed_ports == bound_ports
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", bound_ports[0]), timeout=1.0):
            pass


def test_thread_start_runtime_error_closes_bound_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound_ports: list[int] = []
    closed_ports: list[int] = []
    orig_bind = _RouteHTTPServer.server_bind
    orig_close = _RouteHTTPServer.server_close

    def spy_bind(self):
        orig_bind(self)
        bound_ports.append(int(self.server_address[1]))

    def spy_close(self):
        closed_ports.append(int(self.server_address[1]))
        orig_close(self)

    def fail_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(_RouteHTTPServer, "server_bind", spy_bind)
    monkeypatch.setattr(_RouteHTTPServer, "server_close", spy_close)
    monkeypatch.setattr(threading.Thread, "start", fail_start)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        ModelRoute(
            "https://gateway.example.test",
            GATEWAY_KEY,
            "https://backend.example.test/simulate/api/agent-reading-model",
            BACKEND_TOKEN,
        )

    assert len(bound_ports) == 1
    assert closed_ports == bound_ports
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", bound_ports[0]), timeout=1.0):
            pass


def test_start_model_route_thread_start_runtime_error_falls_back_to_backend(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend_url = "https://backend.example.test/simulate/api/agent-reading-model"
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", backend_url)
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", BACKEND_TOKEN)
    monkeypatch.setenv("AGENTCC_BASE_URL", backend_url)
    monkeypatch.setenv("AGENTCC_API_KEY", BACKEND_TOKEN)

    closed_count = 0
    orig_close = _RouteHTTPServer.server_close

    def spy_close(self):
        nonlocal closed_count
        closed_count += 1
        orig_close(self)

    def fail_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(_RouteHTTPServer, "server_close", spy_close)
    monkeypatch.setattr(threading.Thread, "start", fail_start)
    caplog.set_level(
        logging.WARNING, logger="fi.alk.harness.hosted_authoring_entrypoint"
    )

    result = entrypoint.start_model_route(
        {
            DIRECT_GATEWAY_URL_ENV: "https://gateway.example.test",
            DIRECT_GATEWAY_API_KEY_ENV: GATEWAY_KEY,
        }
    )
    assert result is None
    assert closed_count == 1
    assert os.environ["ALK_CLAUDE_GATEWAY_URL"] == backend_url
    assert os.environ["ALK_CLAUDE_GATEWAY_API_KEY"] == BACKEND_TOKEN
    assert os.environ["AGENTCC_BASE_URL"] == backend_url
    assert os.environ["AGENTCC_API_KEY"] == BACKEND_TOKEN
    assert "RuntimeError" in caplog.text
    assert GATEWAY_KEY not in caplog.text
    assert BACKEND_TOKEN not in caplog.text


@pytest.mark.parametrize(
    "bad_backend_url",
    [
        "http://a..b:8080/simulate/api/agent-reading-model",
        "http://bad host:8080/simulate/api/agent-reading-model",
        f"http://{'a' * 64}.example:8080/simulate/api/agent-reading-model",
    ],
)
def test_unconnectable_malformed_backend_host_returns_502_json(
    bad_backend_url: str,
) -> None:
    with StubServer(lambda _h, _c, _i: _error_response(401, "invalid_api_key")) as gw:
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            bad_backend_url,
            BACKEND_TOKEN,
        ) as route:
            status, headers, data, _ = _request(route.base_url, token=route.local_token)
            assert status == 502
            assert headers.get("content-type") == "application/json"
            payload = json.loads(data)
            assert payload["error"]["code"] == "upstream_connect_error"
            assert route.using_backend is False
            assert GATEWAY_KEY.encode() not in data
            assert BACKEND_TOKEN.encode() not in data
