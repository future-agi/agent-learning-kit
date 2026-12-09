"""Tests for HTTP/1.1 keep-alive, framed response relay, original-origin headers,
http-only refusal logging, and semaphore slot overflow on ``EgressProxy`` / ``BrowserProxy``."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from fi.alk.harness import egress_proxy
from fi.alk.harness.egress_proxy import (
    KEEPALIVE_IDLE_TIMEOUT_S,
    KEEPALIVE_MAX_REQUESTS,
    EgressProxy,
)
from fi.alk.harness.kit_browser import BrowserProxy
from fi.alk.harness.releases import (
    ORIGINAL_HOST_HEADER,
    ORIGINAL_SCHEME_HEADER,
    SITE_KEY_HEADER,
)
from fi.alk.harness.site_tls import SiteTls
from fi.alk.harness.world_door import MemoryLog


class _MultiModeUpstream:
    """Loopback upstream server supporting Content-Length, chunked, HEAD, 204, large, and EOF responses."""

    def __init__(self, expected_key: str) -> None:
        self.expected_key = expected_key
        self.seen: list[dict[str, Any]] = []
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def _record(self) -> tuple[dict[str, str], bytes]:
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length > 0 else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                owner.seen.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": headers,
                        "body": body.decode("utf-8", errors="replace"),
                    }
                )
                return headers, body

            def _check_key(self, headers: dict[str, str]) -> bool:
                if (
                    owner.expected_key
                    and headers.get(SITE_KEY_HEADER) != owner.expected_key
                ):
                    payload = b'{"error": "forbidden"}'
                    self.send_response(403)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(payload)))
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    return False
                return True

            def do_HEAD(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                headers, _ = self._record()
                if not self._check_key(headers):
                    return
                self.send_response(200)
                self.send_header("content-type", "text/plain")
                self.send_header("content-length", "4096")
                self.send_header("connection", "close")
                self.end_headers()

            def _handle(self) -> None:
                headers, body = self._record()
                if not self._check_key(headers):
                    return
                if self.path == "/chunked":
                    self.send_response(200)
                    self.send_header("content-type", "text/plain")
                    self.send_header("transfer-encoding", "chunked")
                    self.send_header("connection", "close")
                    self.end_headers()
                    for part in (b"alpha-", b"beta-", b"gamma"):
                        self.wfile.write(f"{len(part):x}\r\n".encode("ascii"))
                        self.wfile.write(part + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    return
                if self.path == "/empty":
                    self.send_response(204)
                    self.send_header("connection", "close")
                    self.end_headers()
                    return
                if self.path == "/large":
                    payload = b"0123456789abcdef" * 4096  # 64 KiB
                    self.send_response(200)
                    self.send_header("content-type", "application/octet-stream")
                    self.send_header("content-length", str(len(payload)))
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/unframed":
                    self.send_response(200)
                    self.send_header("content-type", "text/plain")
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.wfile.write(b"eof-delimited-body")
                    self.close_connection = True
                    return
                payload = json.dumps(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": headers,
                        "body": body.decode("utf-8", errors="replace"),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.send_header("connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _handle  # noqa: N815 - BaseHTTPRequestHandler API

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        ).start()

    @property
    def port(self) -> int:
        return int(self._server.server_port)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _open_tls_tunnel(
    proxy_url: str,
    host: str,
    *,
    ca_cert_pem: bytes,
    timeout: float = 5.0,
) -> ssl.SSLSocket:
    """Open a CONNECT ``host:443`` tunnel through ``proxy_url`` and complete TLS handshake."""
    proxy_port = int(proxy_url.rsplit(":", 1)[1])
    raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=timeout)
    raw.settimeout(timeout)
    raw.sendall(
        f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii")
    )
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = raw.recv(4096)
        if not chunk:
            raw.close()
            raise EOFError("proxy closed before CONNECT reply")
        head += chunk
    status_code = int(head.split(b"\r\n", 1)[0].split()[1])
    if status_code != 200:
        raw.close()
        raise RuntimeError(f"CONNECT refused with status {status_code}: {head!r}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=ca_cert_pem.decode("ascii"))
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx.wrap_socket(raw, server_hostname=host)


def _send_and_read(
    tls_sock: ssl.SSLSocket,
    method: str,
    path: str,
    host: str,
    *,
    version: str = "HTTP/1.1",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    """Send one HTTP request over an already-open TLS socket and parse its framed response."""
    lines = [f"{method} {path} {version}", f"Host: {host}"]
    if body:
        lines.append(f"Content-Length: {len(body)}")
    for key, value in (headers or {}).items():
        lines.append(f"{key}: {value}")
    tls_sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
    resp = http.client.HTTPResponse(tls_sock, method=method)
    resp.begin()
    data = resp.read()
    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    return resp.status, resp_headers, data


def _assert_socket_closed(sock: socket.socket, *, timeout: float = 2.0) -> None:
    sock.settimeout(timeout)
    try:
        trailing = sock.recv(16)
    except (ssl.SSLError, ConnectionResetError, BrokenPipeError, OSError):
        return
    assert trailing == b""


def test_keepalive_constants_match_spec() -> None:
    assert KEEPALIVE_IDLE_TIMEOUT_S == 15.0
    assert KEEPALIVE_MAX_REQUESTS == 100
    assert ORIGINAL_HOST_HEADER == "x-alk-original-host"
    assert ORIGINAL_SCHEME_HEADER == "x-alk-original-scheme"


def test_tls_keepalive_reuses_tunnel_for_framed_chunked_head_and_large() -> None:
    upstream = _MultiModeUpstream("keepalive-key-1")
    site_tls = SiteTls.create()
    proxy = BrowserProxy(
        [],
        MemoryLog(),
        routes={"acme-docs.test": (upstream.port, "keepalive-key-1")},
        host_aliases={"docs.acme.com": "acme-docs.test"},
        site_tls=site_tls,
    )
    try:
        with _open_tls_tunnel(
            proxy.url, "docs.acme.com", ca_cert_pem=site_tls.ca_cert_pem
        ) as tls_sock:
            # 1. Standard Content-Length GET
            status1, hdrs1, body1 = _send_and_read(
                tls_sock, "GET", "/page-1", "docs.acme.com"
            )
            assert status1 == 200
            assert hdrs1.get("connection") == "keep-alive"
            data1 = json.loads(body1)
            assert data1["path"] == "/page-1"
            assert data1["headers"]["host"] == "acme-docs.test"
            assert data1["headers"][SITE_KEY_HEADER] == "keepalive-key-1"
            assert data1["headers"][ORIGINAL_HOST_HEADER] == "docs.acme.com"
            assert data1["headers"][ORIGINAL_SCHEME_HEADER] == "https"

            # 2. Transfer-Encoding: chunked response on the SAME TLS tunnel
            status2, hdrs2, body2 = _send_and_read(
                tls_sock, "GET", "/chunked", "docs.acme.com"
            )
            assert status2 == 200
            assert hdrs2.get("connection") == "keep-alive"
            assert body2 == b"alpha-beta-gamma"

            # 3. POST with body on the SAME TLS tunnel (proves zero chunked desync)
            status3, hdrs3, body3 = _send_and_read(
                tls_sock, "POST", "/submit", "docs.acme.com", body=b'{"x":1}'
            )
            assert status3 == 200
            assert hdrs3.get("connection") == "keep-alive"
            assert json.loads(body3)["body"] == '{"x":1}'

            # 4. HEAD with Content-Length header and 204 No Content on the SAME TLS tunnel
            status4, hdrs4, body4 = _send_and_read(
                tls_sock, "HEAD", "/asset.bin", "docs.acme.com"
            )
            assert status4 == 200
            assert hdrs4.get("content-length") == "4096"
            assert hdrs4.get("connection") == "keep-alive"
            assert body4 == b""

            status5, hdrs5, body5 = _send_and_read(
                tls_sock, "GET", "/empty", "docs.acme.com"
            )
            assert status5 == 204
            assert hdrs5.get("connection") == "keep-alive"
            assert body5 == b""

            # 5. Large 64 KiB payload (> TLS record size) followed by a final GET
            status6, hdrs6, body6 = _send_and_read(
                tls_sock, "GET", "/large", "docs.acme.com"
            )
            assert status6 == 200
            assert hdrs6.get("connection") == "keep-alive"
            assert len(body6) == 65536
            assert body6 == b"0123456789abcdef" * 4096

            status7, hdrs7, body7 = _send_and_read(
                tls_sock,
                "GET",
                "/final",
                "docs.acme.com",
                headers={"Connection": "close"},
            )
            assert status7 == 200
            assert hdrs7.get("connection") == "close"
            assert json.loads(body7)["path"] == "/final"
            _assert_socket_closed(tls_sock)

        # Only one CONNECT tunnel was opened for all 7 HTTP requests.
        connect_events = [
            row for row in proxy.requests_log() if row["method"] == "CONNECT"
        ]
        assert len(connect_events) == 1
        assert len(upstream.seen) == 7
    finally:
        proxy.close()
        upstream.close()


def test_tls_keepalive_enforces_max_request_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(egress_proxy, "KEEPALIVE_MAX_REQUESTS", 3)
    upstream = _MultiModeUpstream("cap-key")
    site_tls = SiteTls.create()
    proxy = BrowserProxy(
        [],
        MemoryLog(),
        routes={"acme-docs.test": (upstream.port, "cap-key")},
        site_tls=site_tls,
    )
    try:
        with _open_tls_tunnel(
            proxy.url, "acme-docs.test", ca_cert_pem=site_tls.ca_cert_pem
        ) as tls_sock:
            for idx in range(1, 4):
                status, hdrs, body = _send_and_read(
                    tls_sock, "GET", f"/r{idx}", "acme-docs.test"
                )
                assert status == 200
                assert json.loads(body)["path"] == f"/r{idx}"
                expected_conn = "keep-alive" if idx < 3 else "close"
                assert hdrs.get("connection") == expected_conn
            _assert_socket_closed(tls_sock)
    finally:
        proxy.close()
        upstream.close()


def test_tls_keepalive_closes_on_http_1_0_unframed_response_and_idle_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(egress_proxy, "KEEPALIVE_IDLE_TIMEOUT_S", 0.25)
    upstream = _MultiModeUpstream("term-key")
    site_tls = SiteTls.create()
    proxy = BrowserProxy(
        [],
        MemoryLog(),
        routes={"acme-docs.test": (upstream.port, "term-key")},
        site_tls=site_tls,
    )
    try:
        # 1. HTTP/1.0 terminates after one request.
        with _open_tls_tunnel(
            proxy.url, "acme-docs.test", ca_cert_pem=site_tls.ca_cert_pem
        ) as tls_sock:
            status, hdrs, _ = _send_and_read(
                tls_sock, "GET", "/v10", "acme-docs.test", version="HTTP/1.0"
            )
            assert status == 200
            assert hdrs.get("connection") == "close"
            _assert_socket_closed(tls_sock)

        # 2. Unframed (EOF-delimited) upstream response relays body and closes tunnel.
        with _open_tls_tunnel(
            proxy.url, "acme-docs.test", ca_cert_pem=site_tls.ca_cert_pem
        ) as tls_sock:
            status, hdrs, body = _send_and_read(
                tls_sock, "GET", "/unframed", "acme-docs.test"
            )
            assert status == 200
            assert hdrs.get("connection") == "close"
            assert body == b"eof-delimited-body"
            _assert_socket_closed(tls_sock)

        # 3. Idle timeout closes an otherwise keep-alive tunnel cleanly.
        with _open_tls_tunnel(
            proxy.url, "acme-docs.test", ca_cert_pem=site_tls.ca_cert_pem
        ) as tls_sock:
            status, hdrs, _ = _send_and_read(
                tls_sock, "GET", "/idle-check", "acme-docs.test"
            )
            assert status == 200
            assert hdrs.get("connection") == "keep-alive"
            time.sleep(0.4)
            _assert_socket_closed(tls_sock)
    finally:
        proxy.close()
        upstream.close()


def test_original_host_and_scheme_injected_and_spoofed_client_values_stripped() -> None:
    upstream = _MultiModeUpstream("origin-key")
    external = _MultiModeUpstream("")
    site_tls = SiteTls.create()
    proxy = BrowserProxy(
        ["live.example.com"],
        MemoryLog(),
        routes={"acme-docs.test": (upstream.port, "origin-key")},
        host_aliases={"api.acme.com": "acme-docs.test"},
        site_tls=site_tls,
        connect=lambda host, port: socket.create_connection(
            ("127.0.0.1", external.port), timeout=5
        ),
    )
    try:
        # 1. HTTPS (TLS-terminated) strips spoofed headers and injects authoritative https origin.
        with _open_tls_tunnel(
            proxy.url, "api.acme.com", ca_cert_pem=site_tls.ca_cert_pem
        ) as tls_sock:
            status, _, body = _send_and_read(
                tls_sock,
                "GET",
                "/v1/items",
                "api.acme.com",
                headers={
                    "X-ALK-Original-Host": "spoofed.evil.com",
                    "X-ALK-Original-Scheme": "ftp",
                    "X-ALK-Site-Key": "spoofed-key",
                    "Connection": "close, x-alk-original-host, x-alk-original-scheme",
                    "X-Custom": "ok",
                },
            )
            assert status == 200
            hdrs = json.loads(body)["headers"]
            assert hdrs["host"] == "acme-docs.test"
            assert hdrs[SITE_KEY_HEADER] == "origin-key"
            assert hdrs[ORIGINAL_HOST_HEADER] == "api.acme.com"
            assert hdrs[ORIGINAL_SCHEME_HEADER] == "https"
            assert hdrs["x-custom"] == "ok"

        # 2. Plain HTTP to routed host strips spoofed values and injects scheme=http.
        proxy_port = int(proxy.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as sock:
            req = (
                "GET http://API.ACME.COM./v1/http HTTP/1.1\r\n"
                "Host: API.ACME.COM.\r\n"
                "X-ALK-Original-Host: attacker.test\r\n"
                "X-ALK-Original-Scheme: https\r\n"
                "Connection: close\r\n\r\n"
            )
            sock.sendall(req.encode("latin-1"))
            resp = http.client.HTTPResponse(sock)
            resp.begin()
            payload = json.loads(resp.read())
            assert resp.status == 200
            assert payload["headers"][ORIGINAL_HOST_HEADER] == "api.acme.com"
            assert payload["headers"][ORIGINAL_SCHEME_HEADER] == "http"
            assert payload["headers"]["host"] == "acme-docs.test"

        # 3. Non-routed allowed live host strips spoofed original-origin headers and never injects them.
        with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as sock:
            req = (
                "GET http://live.example.com/public HTTP/1.1\r\n"
                "Host: live.example.com\r\n"
                "X-ALK-Original-Host: leak.acme.com\r\n"
                "X-ALK-Original-Scheme: https\r\n"
                "X-ALK-Site-Key: leak-key\r\n"
                "Connection: close\r\n\r\n"
            )
            sock.sendall(req.encode("latin-1"))
            resp = http.client.HTTPResponse(sock)
            resp.begin()
            payload = json.loads(resp.read())
            assert resp.status == 200
            assert ORIGINAL_HOST_HEADER not in payload["headers"]
            assert ORIGINAL_SCHEME_HEADER not in payload["headers"]
            assert SITE_KEY_HEADER not in payload["headers"]
    finally:
        proxy.close()
        upstream.close()
        external.close()


def test_non_443_http_only_connect_refusal_is_logged_as_audit_row() -> None:
    upstream = _MultiModeUpstream("audit-key")
    site_tls = SiteTls.create()
    log = MemoryLog()
    proxy = BrowserProxy(
        [],
        log,
        routes={"acme-docs.test": (upstream.port, "audit-key")},
        host_aliases={"api.acme.com": "acme-docs.test"},
        site_tls=site_tls,
    )
    try:
        proxy_port = int(proxy.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as sock:
            sock.sendall(
                b"CONNECT api.acme.com:8443 HTTP/1.1\r\nHost: api.acme.com:8443\r\n\r\n"
            )
            chunks: list[bytes] = []
            while chunk := sock.recv(4096):
                chunks.append(chunk)
        reply = b"".join(chunks)
        assert reply.startswith(b"HTTP/1.0 403") or reply.startswith(b"HTTP/1.1 403")
        assert b"http only" in reply
        [row] = log.rows()
        assert (row["outcome"], row["refusal_code"]) == ("refused", "egress_blocked")
        assert row["arguments"]["host"] == "api.acme.com"
        assert row["arguments"]["method"] == "CONNECT"
    finally:
        proxy.close()
        upstream.close()


@pytest.mark.parametrize("proxy_cls", [BrowserProxy, EgressProxy])
def test_semaphore_slot_overflow_closes_extra_connection_non_blockingly(
    monkeypatch: pytest.MonkeyPatch,
    proxy_cls: type[EgressProxy],
) -> None:
    """K7: when all semaphore slots are held by live keep-alive tunnels, an overflow
    connection is closed straight away without hanging, and freed slots recover cleanly."""
    monkeypatch.setattr(egress_proxy, "_max_clients", lambda: 2)
    upstream = _MultiModeUpstream("slot-key")
    site_tls = SiteTls.create()
    proxy = proxy_cls(
        [],
        MemoryLog(),
        routes={"acme-docs.test": (upstream.port, "slot-key")},
        site_tls=site_tls,
    )
    held: list[ssl.SSLSocket] = []
    try:
        # Fill both semaphore slots with active keep-alive TLS tunnels.
        for idx in range(2):
            tls_sock = _open_tls_tunnel(
                proxy.url, "acme-docs.test", ca_cert_pem=site_tls.ca_cert_pem
            )
            held.append(tls_sock)
            status, hdrs, _ = _send_and_read(
                tls_sock, "GET", f"/hold-{idx}", "acme-docs.test"
            )
            assert status == 200
            assert hdrs.get("connection") == "keep-alive"

        # 3rd concurrent connection exceeds the semaphore capacity: must close immediately.
        proxy_port = int(proxy.url.rsplit(":", 1)[1])
        started = time.monotonic()
        with socket.create_connection(("127.0.0.1", proxy_port), timeout=2.0) as extra:
            extra.settimeout(2.0)
            try:
                extra.sendall(
                    b"CONNECT acme-docs.test:443 HTTP/1.1\r\n"
                    b"Host: acme-docs.test:443\r\n\r\n"
                )
                overflow_reply = extra.recv(4096)
            except (ConnectionResetError, BrokenPipeError, OSError):
                overflow_reply = b""
        elapsed = time.monotonic() - started
        assert overflow_reply == b""
        assert elapsed < 2.0

        # Release one slot and confirm a fresh connection succeeds cleanly.
        held.pop().close()
        recovered = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                with _open_tls_tunnel(
                    proxy.url,
                    "acme-docs.test",
                    ca_cert_pem=site_tls.ca_cert_pem,
                    timeout=2.0,
                ) as fresh:
                    status, _, _ = _send_and_read(
                        fresh,
                        "GET",
                        "/recovered",
                        "acme-docs.test",
                        headers={"Connection": "close"},
                    )
                    if status == 200:
                        recovered = True
                        break
            except (EOFError, OSError, ssl.SSLError):
                time.sleep(0.05)
        assert recovered is True
    finally:
        for sock in held:
            try:
                sock.close()
            except OSError:
                pass
        proxy.close()
        upstream.close()
