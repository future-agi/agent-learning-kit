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
from collections.abc import Callable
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
    MAX_REQUEST_BODY_BYTES,
    READ_TIMEOUT_SECONDS,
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
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.load_verify_locations(cafile=str(cert_path))
    return server_ctx, client_ctx


def _self_signed_ssl_context(tmp_path: Path) -> ssl.SSLContext:
    return _self_signed_tls_contexts(tmp_path)[0]


class _EarlyActionServer:
    """Raw TCP/TLS stub that reads only HTTP request headers and never reads the body."""

    def __init__(
        self,
        *,
        mode: str = "reply",
        status: int = 401,
        reason: str = "Unauthorized",
        body: bytes = b'{"error":{"code":"invalid_api_key","message":"revoked"}}',
        close_delay: float = 0.1,
        base_path: str = "",
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.call_count = 0
        self.lock = threading.Lock()
        self.replied = threading.Event()
        self._mode = mode
        self._status = status
        self._reason = reason
        self._body = body
        self._close_delay = close_delay
        self._base_path = base_path.rstrip("/")
        self._ssl_context = ssl_context
        self._scheme = "https" if ssl_context is not None else "http"
        self._closed = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self._workers: list[threading.Thread] = []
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
            worker = threading.Thread(
                target=self._handle_client,
                args=(client_sock,),
                daemon=True,
            )
            self._workers.append(worker)
            worker.start()

    def _handle_client(self, raw_conn: socket.socket) -> None:
        conn: socket.socket = raw_conn
        try:
            conn.settimeout(5.0)
            if self._ssl_context is not None:
                conn = self._ssl_context.wrap_socket(raw_conn, server_side=True)
                conn.settimeout(5.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            with self.lock:
                self.call_count += 1
            if self._mode == "drop_no_reply":
                raw_conn.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                return
            payload = (
                f"HTTP/1.1 {self._status} {self._reason}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(self._body)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii") + self._body
            conn.sendall(payload)
            self.replied.set()
            if self._ssl_context is None:
                try:
                    conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            if self._close_delay > 0:
                time.sleep(self._close_delay)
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

    def close(self) -> None:
        self._closed.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        for worker in self._workers:
            worker.join(timeout=2.0)

    def __enter__(self) -> _EarlyActionServer:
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
    assert READ_TIMEOUT_SECONDS >= 600.0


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
            monkeypatch.delenv(name, raising=False)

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


# -- Early upstream refusal on large bodies, thread-start cleanup, malformed backend host --------


def _large_body(size: int = 5 * 1024 * 1024) -> bytes:
    pattern = b"0123456789abcdef" * 256
    full = (pattern * ((size // len(pattern)) + 1))[:size]
    return b"HEAD" + full[4:-4] + b"TAIL"


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
def test_large_body_early_401_fails_over_to_backend(
    use_tls: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()

    def be_reply(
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

    with (
        _EarlyActionServer(
            mode="reply",
            status=401,
            reason="Unauthorized",
            body=b'{"error":{"code":"invalid_api_key","message":"revoked"}}',
            close_delay=0.1,
            ssl_context=server_ctx,
        ) as gw,
        StubServer(
            be_reply,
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
            parsed = json.loads(data1)
            assert parsed == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is True
            assert gw.call_count == 1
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

    with (
        _EarlyActionServer(
            mode="drop_no_reply",
            ssl_context=server_ctx,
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
            assert len(be.calls) == 0


@pytest.mark.parametrize("use_tls", [False, True], ids=["plain_http", "tls"])
def test_large_body_early_refusal_on_backend_returns_backend_status(
    use_tls: bool,
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = (
        _self_signed_tls_contexts(tmp_path) if use_tls else (None, None)
    )
    payload = _large_body()

    with (
        _EarlyActionServer(
            mode="reply",
            status=401,
            reason="Unauthorized",
            body=b'{"error":{"code":"invalid_api_key","message":"revoked"}}',
            close_delay=0.1,
            ssl_context=server_ctx,
        ) as gw,
        _EarlyActionServer(
            mode="reply",
            status=403,
            reason="Forbidden",
            body=b'{"error":{"code":"permission_denied","message":"backend denied"}}',
            close_delay=0.1,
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
            assert status == 403
            assert json.loads(data)["error"]["message"] == "backend denied"
            assert route.using_backend is True
            assert gw.call_count == 1
            assert be.call_count == 1


def test_large_body_healthy_200_over_tls_completes_under_backpressure(
    tmp_path: Path,
) -> None:
    server_ctx, client_ctx = _self_signed_tls_contexts(tmp_path)
    payload = _large_body()
    expected_sha = hashlib.sha256(payload).hexdigest()

    class SlowBodyServer:
        """TLS server that reads the full 5 MB body slowly in small chunks before replying 200."""

        def __init__(self) -> None:
            self.received_len = 0
            self.received_sha = ""
            self._closed = threading.Event()
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", 0))
            self._sock.listen(4)
            self._sock.settimeout(0.05)
            self._thread = threading.Thread(target=self._serve, daemon=True)
            self._thread.start()

        @property
        def url(self) -> str:
            return f"https://127.0.0.1:{self._sock.getsockname()[1]}"

        def _serve(self) -> None:
            while not self._closed.is_set():
                try:
                    raw, _ = self._sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                conn = server_ctx.wrap_socket(raw, server_side=True)
                try:
                    conn.settimeout(10.0)
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        part = conn.recv(4096)
                        if not part:
                            return
                        buf += part
                    head, _, rest = buf.partition(b"\r\n\r\n")
                    content_length = 0
                    for line in head.decode("ascii").split("\r\n")[1:]:
                        if line.lower().startswith("content-length:"):
                            content_length = int(line.split(":", 1)[1].strip())
                    hasher = hashlib.sha256()
                    hasher.update(rest)
                    read_total = len(rest)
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
                    self.received_len = read_total
                    self.received_sha = hasher.hexdigest()
                    body = json.dumps(
                        {"len": read_total, "sha256": self.received_sha}
                    ).encode("utf-8")
                    conn.sendall(
                        (
                            "HTTP/1.1 200 OK\r\n"
                            "Content-Type: application/json\r\n"
                            f"Content-Length: {len(body)}\r\n"
                            "Connection: close\r\n\r\n"
                        ).encode("ascii")
                        + body
                    )
                finally:
                    conn.close()

        def close(self) -> None:
            self._closed.set()
            self._sock.close()
            self._thread.join(timeout=2.0)

        def __enter__(self) -> SlowBodyServer:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.close()

    with (
        SlowBodyServer() as gw,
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
            assert gw.received_len == len(payload)
            assert gw.received_sha == expected_sha
            assert route.using_backend is False
            assert len(be.calls) == 0


def test_large_body_stalled_upload_times_out_with_504_without_calling_backend() -> None:
    payload = _large_body()
    release = threading.Event()

    class StalledReaderServer:
        def __init__(self) -> None:
            self._closed = threading.Event()
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(("127.0.0.1", 0))
            self._sock.listen(4)
            self._sock.settimeout(0.05)
            self._thread = threading.Thread(target=self._serve, daemon=True)
            self._thread.start()

        @property
        def url(self) -> str:
            return f"http://127.0.0.1:{self._sock.getsockname()[1]}"

        def _serve(self) -> None:
            while not self._closed.is_set():
                try:
                    conn, _ = self._sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(5.0)
                    buf = b""
                    while b"\r\n\r\n" not in buf and len(buf) < 65536:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    release.wait(timeout=5.0)
                except OSError:
                    pass
                finally:
                    conn.close()

        def close(self) -> None:
            release.set()
            self._closed.set()
            self._sock.close()
            self._thread.join(timeout=2.0)

        def __enter__(self) -> StalledReaderServer:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.close()

    with (
        StalledReaderServer() as gw,
        StubServer(base_path="/simulate/api/agent-reading-model") as be,
    ):
        with ModelRoute(
            gw.url,
            GATEWAY_KEY,
            be.url,
            BACKEND_TOKEN,
            connect_timeout=1.0,
            read_timeout=0.2,
        ) as route:
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=10.0,
            )
            assert status == 504
            assert json.loads(data)["error"]["code"] == "upstream_timeout"
            assert route.using_backend is False
            assert len(be.calls) == 0


def test_send_error_recovers_already_buffered_early_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _large_body(128 * 1024)
    expected_sha = hashlib.sha256(payload).hexdigest()

    def be_reply(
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

    orig_send_body = ModelRoute._send_body

    def broken_pipe_on_gateway(
        self: ModelRoute, sock: socket.socket, body: bytes
    ) -> bytes:
        # Force the send-exception recovery path on the gateway once its 401 is sent.
        if sock.getpeername()[1] == gw.port:
            assert gw.replied.wait(timeout=5.0)
            raise BrokenPipeError("simulated broken pipe after early 401")
        return orig_send_body(self, sock, body)

    with (
        _EarlyActionServer(
            mode="reply",
            status=401,
            reason="Unauthorized",
            body=b'{"error":{"code":"invalid_api_key","message":"revoked"}}',
            close_delay=0.2,
        ) as gw,
        StubServer(be_reply, base_path="/simulate/api/agent-reading-model") as be,
    ):
        monkeypatch.setattr(ModelRoute, "_send_body", broken_pipe_on_gateway)
        with ModelRoute(gw.url, GATEWAY_KEY, be.url, BACKEND_TOKEN) as route:
            status, _, data, _ = _request(
                route.base_url,
                token=route.local_token,
                body=payload,
                timeout=10.0,
            )
            assert status == 200
            assert json.loads(data) == {"len": len(payload), "sha256": expected_sha}
            assert route.using_backend is True
            assert gw.call_count == 1
            assert len(be.calls) == 1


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
