"""Fast deterministic unit and loopback tests for WS-A (Network, Site Access, TLS & Lifecycle).

Covers Master Plan classes:
- A1 (Class 1a): Atomic SITE_KEY route refresh in EgressProxy, process_runtime._egress_environment,
  and browser_runtime._world_desktop_environment.
- A2 (Class 1a'): Node --import ESM loader hook (module.register) + structured
  ALK_ADOPTED_BROWSER_FALLBACK marker on CDP adoption failure.
- A3 (Class 1b): Agent-owned loopback listeners in BrowserProxy via injectable listener_uid.
- A4 (Class 5b): Per-world ephemeral ECDSA SiteTls termination on CONNECT :443 for
  routes ∪ host_aliases only + Chromium SPKI pinning without blanket --ignore-certificate-errors.
- A5 (Class 5a): playwright-mcp lifecycle (Linux PR_SET_PDEATHSIG preexec_fn, ALK_OWNER_PID,
  orphan-only procfs reconciliation, restart on cdp_url change, fixed-port multi-world guard).
- A6 (Class 3 URL): canonical_site_url host-alias rewriting for BROWSER_FIRST_PAGE.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib import error, request

import pytest

from fi.alk.harness import browser_door, desktop_door, kit_browser
from fi.alk.harness.adopted_browser_shim import (
    ADOPTED_FALLBACK_MARKER,
    ADOPTED_NODE_ESM_HOOK_ENV,
    ADOPTED_NODE_HOOK_ENV,
    AdoptedBrowserShim,
    node_supports_esm_import,
    parse_node_version,
    rewrite_chromium_args,
)
from fi.alk.harness.browser_environment import DesktopConfig, SurfaceConfig
from fi.alk.harness.browser_runtime import (
    _world_desktop_environment,
    canonical_site_url,
    kit_browser_factory,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.kit_browser import (
    FIXED_PORT_MULTI_WORLD_ERROR,
    PLAYWRIGHT_MCP_BIN_ENV,
    PLAYWRIGHT_MCP_ENABLED_ENV,
    PLAYWRIGHT_MCP_OWNER_PID_ENV,
    PLAYWRIGHT_MCP_PORT_ENV,
    BrowserProxy,
    KitBrowser,
    _linux_pdeathsig_preexec,
    _parse_proc_net_tcp_listeners,
    _pick_playwright_mcp_port,
    _reconcile_orphan_playwright_mcp,
    chromium_arguments,
    validate_fixed_port_worlds,
)
from fi.alk.harness.process_runtime import (
    PortPlan,
    RuntimeEndpoint,
    SpawnContext,
    _egress_environment,
    spawn_source_process,
)
from fi.alk.harness.releases import SITE_KEY_HEADER
from fi.alk.harness.site_tls import SITE_TLS_SPKI_PIN_ENV, SiteTls
from fi.alk.harness.world_door import MemoryLog


# ---------------------------------------------------------------------------
# Shared loopback HTTP upstream fixtures
# ---------------------------------------------------------------------------


class _KeyedEchoServer:
    """Loopback HTTP server that requires ``X-ALK-Site-Key`` and records requests."""

    def __init__(self, expected_key: str) -> None:
        self.expected_key = expected_key
        self.seen: list[dict[str, Any]] = []
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def _handle(self) -> None:
                length = int(self.headers.get("content-length", "0") or "0")
                body_in = self.rfile.read(length) if length > 0 else b""
                headers_lower = {k.lower(): v for k, v in self.headers.items()}
                owner.seen.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": headers_lower,
                        "body": body_in.decode("utf-8", errors="replace"),
                    }
                )
                got_key = headers_lower.get(SITE_KEY_HEADER.lower(), "")
                if got_key != owner.expected_key:
                    payload = json.dumps(
                        {"error": "Direct access forbidden"}
                    ).encode("utf-8")
                    self.send_response(403)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(payload)))
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = json.dumps(
                    {
                        "ok": True,
                        "method": self.command,
                        "path": self.path,
                        "host": headers_lower.get("host", ""),
                        "site_key": got_key,
                        "body": body_in.decode("utf-8", errors="replace"),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.send_header("connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _handle  # noqa: N815

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_port)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _PlainLoopbackServer:
    """Simple loopback HTTP server returning 200 OK (represents agent-owned or svc-tools server)."""

    def __init__(self, label: str) -> None:
        self.label = label

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                payload = json.dumps({"label": label, "path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.send_header("connection", "close")
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()

    @property
    def port(self) -> int:
        return int(self._server.server_port)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _http_via_proxy(
    proxy_url: str, url: str, *, headers: dict[str, str] | None = None
) -> tuple[int, bytes]:
    opener = request.build_opener(request.ProxyHandler({"http": proxy_url}))
    req = request.Request(url, headers=headers or {})
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read()
    except error.HTTPError as exc:
        return exc.code, exc.read()


def _direct_get(url: str) -> tuple[int, bytes]:
    opener = request.build_opener(request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as resp:
            return resp.status, resp.read()
    except error.HTTPError as exc:
        return exc.code, exc.read()


def _https_via_proxy(
    proxy_url: str,
    host: str,
    port: int,
    path: str,
    *,
    ca_cert_pem: bytes,
    method: str = "GET",
    extra_headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, bytes]:
    """Perform CONNECT host:port through proxy_url, complete TLS verifying against ca_cert_pem,
    and send an HTTP/1.1 request over the TLS stream."""
    proxy_port = int(proxy_url.rsplit(":", 1)[1])
    raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    try:
        raw.sendall(
            f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii")
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = raw.recv(4096)
            if not chunk:
                break
            head += chunk
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        connect_code = int(status_line.split()[1])
        if connect_code != 200:
            return connect_code, head

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=ca_cert_pem.decode("ascii"))
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        with ctx.wrap_socket(raw, server_hostname=host) as tls_sock:
            req_lines = [f"{method} {path} HTTP/1.1", f"Host: {host}"]
            if body:
                req_lines.append(f"Content-Length: {len(body)}")
            for hk, hv in (extra_headers or {}).items():
                req_lines.append(f"{hk}: {hv}")
            req_lines.append("Connection: close")
            tls_sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1") + body)
            chunks: list[bytes] = []
            while True:
                piece = tls_sock.recv(65536)
                if not piece:
                    break
                chunks.append(piece)
        response = b"".join(chunks)
        resp_head, _, resp_body = response.partition(b"\r\n\r\n")
        resp_status = int(resp_head.split(b"\r\n", 1)[0].split()[1])
        return resp_status, resp_body
    finally:
        try:
            raw.close()
        except OSError:
            pass


def _raw_connect(proxy_url: str, target: str) -> bytes:
    proxy_port = int(proxy_url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as conn:
        conn.sendall(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii")
        )
        return conn.recv(4096)


# ---------------------------------------------------------------------------
# A1 (Class 1a): Stale SITE_KEY refresh
# ---------------------------------------------------------------------------


def test_a1_egress_proxy_set_routes_rotates_site_key_and_hides_keys_from_env() -> None:
    site = _KeyedEchoServer("key-lease-1")
    proxy = EgressProxy(
        [],
        MemoryLog(),
        routes={"example-com.test": (site.port, "key-lease-1")},
    )
    try:
        # 1. Lease 1 works through proxy; direct access without key gets 403.
        status1, body1 = _http_via_proxy(proxy.url, "http://example-com.test/v1")
        assert status1 == 200
        assert json.loads(body1)["site_key"] == "key-lease-1"

        direct_status, _ = _direct_get(f"http://127.0.0.1:{site.port}/v1")
        assert direct_status == 403

        # 2. Rotate upstream key to lease 2; stale route gets 403 until set_routes() updates it.
        site.expected_key = "key-lease-2"
        stale_status, _ = _http_via_proxy(proxy.url, "http://example-com.test/v2")
        assert stale_status == 403

        proxy.set_routes({"example-com.test": (site.port, "key-lease-2")})
        status2, body2 = _http_via_proxy(proxy.url, "http://example-com.test/v2")
        assert status2 == 200
        assert json.loads(body2)["site_key"] == "key-lease-2"

        # 3. Proxy environment never exposes routes or site keys.
        env_blob = json.dumps(proxy.environment())
        assert "key-lease-1" not in env_blob
        assert "key-lease-2" not in env_blob
        assert "example-com.test" not in env_blob
    finally:
        proxy.close()
        site.close()


def test_a1_process_runtime_egress_environment_refreshes_routes_on_respawn(
    tmp_path: Path,
) -> None:
    site = _KeyedEchoServer("spawn-key-1")
    port_plan = PortPlan(
        ordinals={"site": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    context = SpawnContext(
        work_directory=tmp_path,
        port_plan=port_plan,
        credentials={},
        secret_values={},
        secret_purposes={},
        egress_allowed_hosts=(),
        simulated_sites=(("example-com.test", "site"),),
        site_keys={0: "spawn-key-1"},
    )
    endpoints = {
        "site": RuntimeEndpoint(
            capability="site",
            protocol="http",
            address=f"http://127.0.0.1:{site.port}",
        )
    }
    try:
        env1 = _egress_environment(context, 0, endpoints, {})
        assert env1 is not None
        proxy = context.egress_proxies[0]
        status1, body1 = _http_via_proxy(proxy.url, "http://example-com.test/a")
        assert status1 == 200
        assert json.loads(body1)["site_key"] == "spawn-key-1"

        # Simulate a full world respawn rotating SITE_KEY while reusing the world's EgressProxy.
        site.expected_key = "spawn-key-2"
        context.site_keys[0] = "spawn-key-2"
        env2 = _egress_environment(context, 0, endpoints, {})
        assert env2 is not None
        assert context.egress_proxies[0] is proxy
        status2, body2 = _http_via_proxy(proxy.url, "http://example-com.test/b")
        assert status2 == 200
        assert json.loads(body2)["site_key"] == "spawn-key-2"
        assert "spawn-key-2" not in json.dumps(env2)
    finally:
        for p in context.egress_proxies.values():
            p.close()
        site.close()


def test_a1_desktop_browser_proxy_refreshes_routes_on_second_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _KeyedEchoServer("desktop-key-1")
    monkeypatch.setenv("ALK_ENABLE_ADOPTED_BROWSER_SHIM", "0")

    class _FakeDesktopSession:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.started = 0

        def start(self) -> None:
            self.started += 1

        def environment(self) -> dict[str, str]:
            return {"DISPLAY": ":99"}

        def close(self) -> None:
            return None

    port_plan = PortPlan(
        ordinals={"site": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    cfg = SurfaceConfig(
        allowed_sites=("example-com.test",),
        desktop=DesktopConfig(enabled=True, width=1280, height=720, enable_vnc=False),
        first_page="http://app.test/home?tab=1",
    )
    context = SpawnContext(
        work_directory=tmp_path,
        port_plan=port_plan,
        credentials={},
        secret_values={},
        secret_purposes={},
        simulated_sites=(("example-com.test", "site"),),
        site_host_aliases={"app.test": "example-com.test"},
        surface_config=cfg,
        site_keys={0: "desktop-key-1"},
        user_resolver=lambda _u: None,
    )
    endpoints = {
        "site": RuntimeEndpoint(
            capability="site",
            protocol="http",
            address=f"http://127.0.0.1:{site.port}",
        )
    }
    try:
        with patch.object(desktop_door, "DesktopSession", _FakeDesktopSession):
            env1 = _world_desktop_environment(context, 0, endpoints, cfg)
            desktop = context.desktops[0]
            proxy = desktop._owned_proxy
            assert env1["BROWSER_FIRST_PAGE"] == "http://example-com.test/home?tab=1"
            status1, body1 = _http_via_proxy(proxy.url, "http://example-com.test/one")
            assert status1 == 200
            assert json.loads(body1)["site_key"] == "desktop-key-1"

            # Second spawn rotates SITE_KEY while desktop already exists -> proxy routes MUST refresh.
            site.expected_key = "desktop-key-2"
            context.site_keys[0] = "desktop-key-2"
            env2 = _world_desktop_environment(context, 0, endpoints, cfg)
            assert context.desktops[0] is desktop
            assert env2["BROWSER_FIRST_PAGE"] == "http://example-com.test/home?tab=1"
            status2, body2 = _http_via_proxy(proxy.url, "http://example-com.test/two")
            assert status2 == 200
            assert json.loads(body2)["site_key"] == "desktop-key-2"
    finally:
        for d in context.desktops.values():
            owned = getattr(d, "_owned_proxy", None)
            if owned is not None:
                owned.close()
        site.close()


# ---------------------------------------------------------------------------
# A3 (Class 1b): Agent-owned loopback listeners
# ---------------------------------------------------------------------------


def test_a3_browser_proxy_allows_only_agent_owned_non_routed_loopback_ports() -> None:
    agent_srv = _PlainLoopbackServer("agent-lab")
    tools_srv = _PlainLoopbackServer("svc-tools-service")
    routed_site = _KeyedEchoServer("route-secret")

    agent_uid = 2001
    tools_uid = 2002
    harness_uid = 1000

    uid_table = {
        agent_srv.port: agent_uid,
        tools_srv.port: tools_uid,
        # Even if listener_uid reported agent_uid on a routed port, route ports are NEVER admitted directly.
        routed_site.port: agent_uid,
    }
    log = MemoryLog()
    proxy = BrowserProxy(
        [],
        log,
        routes={"shop.test": (routed_site.port, "route-secret")},
        agent_uid=agent_uid,
        harness_uid=harness_uid,
        listener_uid=lambda p: uid_table.get(p),
    )
    try:
        # 1. Agent-owned loopback listener is allowed.
        s_agent, b_agent = _http_via_proxy(
            proxy.url, f"http://127.0.0.1:{agent_srv.port}/hello"
        )
        assert s_agent == 200
        assert json.loads(b_agent) == {"label": "agent-lab", "path": "/hello"}

        # 2. svc-tools-owned loopback listener is refused (403 + logged egress_blocked).
        s_tools, _ = _http_via_proxy(
            proxy.url, f"http://127.0.0.1:{tools_srv.port}/secret"
        )
        assert s_tools == 403

        # 3. Port in route table is refused directly over loopback even if uid matches agent_uid.
        s_route_direct, _ = _http_via_proxy(
            proxy.url, f"http://127.0.0.1:{routed_site.port}/"
        )
        assert s_route_direct == 403

        # 4. Accessing the routed site by its simulated host still works with X-ALK-Site-Key.
        s_route_host, b_route_host = _http_via_proxy(proxy.url, "http://shop.test/")
        assert s_route_host == 200
        assert json.loads(b_route_host)["site_key"] == "route-secret"
    finally:
        proxy.close()

    # 5. Fail-closed on dev boxes: listener_uid=None, agent_uid=None, or agent_uid == harness_uid.
    for kwargs in (
        {"agent_uid": agent_uid, "harness_uid": harness_uid, "listener_uid": None},
        {"agent_uid": None, "harness_uid": harness_uid, "listener_uid": lambda p: uid_table.get(p)},
        {"agent_uid": harness_uid, "harness_uid": harness_uid, "listener_uid": lambda p: harness_uid},
    ):
        closed_proxy = BrowserProxy([], MemoryLog(), **kwargs)
        try:
            s_refused, _ = _http_via_proxy(
                closed_proxy.url, f"http://127.0.0.1:{agent_srv.port}/hello"
            )
            assert s_refused == 403
        finally:
            closed_proxy.close()

    agent_srv.close()
    tools_srv.close()
    routed_site.close()


def test_a3_proc_net_tcp_parser_matches_listen_state_and_loopback() -> None:
    port = 18080  # 0x46A0
    # 127.0.0.1 in host byte order (little-endian on x86_64/arm64 -> 0100007F)
    loop_hex = int.from_bytes(bytes([127, 0, 0, 1]), "big").to_bytes(4, sys.byteorder).hex().upper()
    ext_hex = int.from_bytes(bytes([10, 0, 0, 5]), "big").to_bytes(4, sys.byteorder).hex().upper()
    table = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        f"   0: {loop_hex}:{port:04X} 00000000:0000 01 00000000:00000000 00:00000000 00000000  9999        0 11111\n"
        f"   1: {ext_hex}:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  8888        0 22222\n"
        f"   2: {loop_hex}:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  2001        0 33333\n"
    )
    assert _parse_proc_net_tcp_listeners(table, port, ipv6=False) == [(2001, "33333")]
    assert _parse_proc_net_tcp_listeners(table, 19999, ipv6=False) == []


# ---------------------------------------------------------------------------
# A4 (Class 5b): Per-world ephemeral TLS termination + SPKI pin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("proxy_kind", ["browser", "egress"])
def test_a4_https_connect_terminates_for_routed_and_aliased_hosts_only(
    proxy_kind: str, tmp_path: Path
) -> None:
    site = _KeyedEchoServer("tls-site-key")
    live_tunnel_target = _PlainLoopbackServer("live-tunnel")
    site_tls = SiteTls.create()
    assert site_tls.spki_pin
    assert site_tls.context_for("dle.plaksha.edu.in") is site_tls.context_for(
        "DLE.PLAKSHA.EDU.IN."
    )

    log = MemoryLog()
    routes = {"dle-plaksha.test": (site.port, "tls-site-key")}
    aliases = {"dle.plaksha.edu.in": "dle-plaksha.test"}

    if proxy_kind == "browser":
        proxy: EgressProxy = BrowserProxy(
            ["live.example.com"],
            log,
            routes=routes,
            host_aliases=aliases,
            site_tls=site_tls,
            connect=lambda h, p: socket.create_connection(
                ("127.0.0.1", live_tunnel_target.port), timeout=5
            ),
        )
    else:
        proxy = EgressProxy(
            ["127.0.0.1"],
            log,
            routes=routes,
            host_aliases=aliases,
            site_tls=site_tls,
        )

    try:
        # 1. HTTPS CONNECT to aliased host -> terminates TLS, forwards GET with X-ALK-Site-Key + rewritten Host.
        status, body = _https_via_proxy(
            proxy.url,
            "dle.plaksha.edu.in",
            443,
            "/my/?course=1",
            ca_cert_pem=site_tls.ca_cert_pem,
            extra_headers={"X-ALK-Site-Key": "spoofed-by-client"},
        )
        assert status == 200
        payload = json.loads(body)
        assert payload["path"] == "/my/?course=1"
        assert payload["host"] == "dle-plaksha.test"
        assert payload["site_key"] == "tls-site-key"

        # 2. HTTPS POST over terminated TLS forwards body, key, and rewritten Host.
        post_status, post_body = _https_via_proxy(
            proxy.url,
            "dle-plaksha.test",
            443,
            "/submit",
            ca_cert_pem=site_tls.ca_cert_pem,
            method="POST",
            body=b"answer=42",
        )
        assert post_status == 200
        post_payload = json.loads(post_body)
        assert post_payload["method"] == "POST"
        assert post_payload["host"] == "dle-plaksha.test"
        assert post_payload["body"] == "answer=42"
        assert post_payload["site_key"] == "tls-site-key"

        # 3. Unrouted, unaliased allowed host behaves as before (raw tunnel, NOT terminated by SiteTls).
        if proxy_kind == "browser":
            tunnel_reply = _raw_connect(proxy.url, "live.example.com:443")
        else:
            tunnel_reply = _raw_connect(
                proxy.url, f"127.0.0.1:{live_tunnel_target.port}"
            )
        assert b" 200 " in tunnel_reply.split(b"\r\n", 1)[0]

        # 4. Unallowed host is still refused 403 and logged.
        blocked_reply = _raw_connect(proxy.url, "outside.example.org:443")
        assert blocked_reply.startswith(b"HTTP/1.0 403") or blocked_reply.startswith(
            b"HTTP/1.1 403"
        )
        assert any(
            row["arguments"].get("host") == "outside.example.org" for row in log.rows()
        )

        # 5. Non-443 CONNECT to routed host is NOT terminated (refused 403).
        non_443_reply = _raw_connect(proxy.url, "dle-plaksha.test:8443")
        assert non_443_reply.startswith(b"HTTP/1.0 403") or non_443_reply.startswith(
            b"HTTP/1.1 403"
        )

        # 6. CA private key NEVER appears in proxy.environment() or temp dir.
        env_text = json.dumps(proxy.environment())
        assert "PRIVATE KEY" not in env_text
        assert "tls-site-key" not in env_text
        assert "PRIVATE KEY" not in repr(site_tls)
        leftover_leaf_files = list(Path(tempfile.gettempdir()).glob("alk-leaf-*.pem"))
        assert leftover_leaf_files == []
    finally:
        proxy.close()
        site.close()
        live_tunnel_target.close()


def test_a4_chromium_flags_use_spki_pin_never_blanket_ignore(tmp_path: Path) -> None:
    site_tls = SiteTls.create()
    pin = site_tls.spki_pin

    # 1. kit_browser.chromium_arguments
    kit_args = chromium_arguments(
        "/usr/bin/chromium",
        profile=tmp_path / "profile",
        proxy_url="http://127.0.0.1:9999",
        spki_pin=pin,
    )
    assert f"--ignore-certificate-errors-spki-list={pin}" in kit_args
    assert "--ignore-certificate-errors" not in kit_args

    # 2. adopted_browser_shim.rewrite_chromium_args
    rewritten = rewrite_chromium_args(
        ["--headless=new", "https://dle.plaksha.edu.in/"],
        proxy_url="http://127.0.0.1:9999",
        spki_pin=pin,
    )
    assert f"--ignore-certificate-errors-spki-list={pin}" in rewritten
    assert "--ignore-certificate-errors" not in rewritten

    # 3. AdoptedBrowserShim exports only the public SPKI pin, never any CA private key.
    shim = AdoptedBrowserShim(
        tmp_path / "shim",
        real_binary="/usr/bin/true",
        proxy_url="http://127.0.0.1:9999",
        spki_pin=pin,
    )
    shim.prepare()
    env = shim.environment()
    assert env[SITE_TLS_SPKI_PIN_ENV] == pin
    assert "PRIVATE KEY" not in json.dumps(env)


# ---------------------------------------------------------------------------
# A5 (Class 5a): playwright-mcp lifecycle
# ---------------------------------------------------------------------------


def test_a5_orphan_reconciliation_kills_only_dead_owner_and_retries_bind() -> None:
    killed: list[tuple[int, int]] = []
    bind_attempts = 0
    orphan_pid = 42424
    dead_owner_pid = 99999

    def fake_try_bind(port: int) -> bool:
        nonlocal bind_attempts
        bind_attempts += 1
        # Fails first time (orphan holds 8931), succeeds after orphan is killed.
        return bool(killed)

    def fake_reconcile(port: int) -> bool:
        return _reconcile_orphan_playwright_mcp(
            port,
            find_listeners=lambda _p: [orphan_pid],
            read_environ=lambda pid: (
                {PLAYWRIGHT_MCP_OWNER_PID_ENV: str(dead_owner_pid)}
                if pid == orphan_pid
                else {}
            ),
            is_alive=lambda pid: False,
            kill_pid=lambda pid, sig: killed.append((pid, sig)),
        )

    chosen = _pick_playwright_mcp_port(
        try_bind=fake_try_bind, reconcile_orphan=fake_reconcile
    )
    assert chosen == 8931
    assert killed == [(orphan_pid, signal.SIGTERM)]
    assert bind_attempts >= 2


def test_a5_foreign_and_live_owner_listeners_are_never_killed_and_port_falls_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    killed: list[tuple[int, int]] = []
    foreign_pid = 51515
    live_sidecar_pid = 61616
    live_owner_pid = 71717

    def fake_reconcile(port: int) -> bool:
        return _reconcile_orphan_playwright_mcp(
            port,
            find_listeners=lambda _p: [foreign_pid, live_sidecar_pid],
            read_environ=lambda pid: (
                {PLAYWRIGHT_MCP_OWNER_PID_ENV: str(live_owner_pid)}
                if pid == live_sidecar_pid
                else {"PATH": "/usr/bin"}
            ),
            is_alive=lambda pid: pid == live_owner_pid,
            kill_pid=lambda pid, sig: killed.append((pid, sig)),
        )

    with caplog.at_level("WARNING"):
        chosen = _pick_playwright_mcp_port(
            try_bind=lambda _p: False, reconcile_orphan=fake_reconcile
        )
    assert killed == []
    assert chosen != 8931
    assert 1 <= chosen <= 65535
    assert "falling back" in caplog.text


def test_a5_linux_preexec_fn_and_fixed_port_multi_world_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert callable(_linux_pdeathsig_preexec(platform="linux"))
    assert _linux_pdeathsig_preexec(platform="darwin") is None

    # Verify KitBrowser._start_playwright_mcp_sidecar forwards preexec_fn on Linux + ALK_OWNER_PID.
    captured_kwargs: list[dict[str, Any]] = []

    class _FakeProc:
        pid = 54321

        def poll(self) -> int | None:
            return 0  # exit immediately so start returns cleanly without sleeping

    def fake_popen(_argv: list[str], **kwargs: Any) -> _FakeProc:
        captured_kwargs.append(kwargs)
        return _FakeProc()

    monkeypatch.setenv(PLAYWRIGHT_MCP_BIN_ENV, "/usr/bin/true")
    monkeypatch.delenv(PLAYWRIGHT_MCP_ENABLED_ENV, raising=False)
    kb = KitBrowser(
        binary="/usr/bin/true",
        sites=["shop.test"],
        log=MemoryLog(),
        directory=tmp_path / "linux-mcp-browser",
        state_path=tmp_path / "linux-state.json",
        enable_adopted_shim=False,
    )
    try:
        kb.directory.mkdir(parents=True, exist_ok=True)
        kb._session = SimpleNamespace(downloads_dir=tmp_path)
        with (
            patch.object(kit_browser.sys, "platform", "linux"),
            patch.object(kit_browser, "_resolve_playwright_mcp_command", return_value=["/usr/bin/true"]),
            patch.object(kit_browser.subprocess, "Popen", side_effect=fake_popen),
        ):
            kb._start_playwright_mcp_sidecar()
        assert len(captured_kwargs) == 1
        assert callable(captured_kwargs[0].get("preexec_fn"))
        assert captured_kwargs[0].get("start_new_session") is True
        assert captured_kwargs[0]["env"][PLAYWRIGHT_MCP_OWNER_PID_ENV] == str(os.getpid())
    finally:
        kb._session = None
        kb.close()

    validate_fixed_port_worlds(8931, 1)
    validate_fixed_port_worlds(None, 4)
    with pytest.raises(ValueError, match=FIXED_PORT_MULTI_WORLD_ERROR):
        validate_fixed_port_worlds(8931, 2)


def _write_stub_mcp_recorder(path: Path, records_dir: Path) -> Path:
    script = f"""#!{sys.executable}
import json, os, signal, socket, sys
from pathlib import Path

args = sys.argv[1:]
port = None
cdp = None
i = 0
while i < len(args):
    if args[i] == "--port" and i + 1 < len(args):
        port = int(args[i + 1]); i += 2
    elif args[i] == "--cdp-endpoint" and i + 1 < len(args):
        cdp = args[i + 1]; i += 2
    else:
        i += 1

Path({str(records_dir)!r}).mkdir(parents=True, exist_ok=True)
Path({str(records_dir)!r}, f"run-{{os.getpid()}}.json").write_text(json.dumps({{
    "pid": os.getpid(),
    "port": port,
    "cdp_endpoint": cdp,
    "owner_pid": os.environ.get({PLAYWRIGHT_MCP_OWNER_PID_ENV!r}),
}}), encoding="utf-8")

running = True
def _stop(_s, _f):
    global running
    running = False

signal.signal(signal.SIGTERM, _stop)
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(5)
srv.settimeout(0.05)
while running:
    try:
        conn, _ = srv.accept()
        conn.close()
    except socket.timeout:
        pass
srv.close()
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_a5_playwright_mcp_tags_owner_pid_and_restarts_on_cdp_url_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records_dir = tmp_path / "mcp_records"
    stub_bin = _write_stub_mcp_recorder(tmp_path / "stub-mcp", records_dir)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    monkeypatch.setenv(PLAYWRIGHT_MCP_BIN_ENV, str(stub_bin))
    monkeypatch.setenv(PLAYWRIGHT_MCP_PORT_ENV, str(port))
    monkeypatch.delenv(PLAYWRIGHT_MCP_ENABLED_ENV, raising=False)

    class _FakeSession:
        def __init__(self, directory: Path, **_kwargs: Any) -> None:
            self.downloads_dir = directory / "downloads"
            self.downloads_dir.mkdir(parents=True, exist_ok=True)

        def start(self) -> None:
            return None

        def reset(self) -> None:
            return None

        def set_recorder(self, _rec: Any) -> None:
            return None

        def close(self) -> None:
            return None

    browser = KitBrowser(
        binary="/usr/bin/true",
        sites=["shop.test"],
        log=MemoryLog(),
        directory=tmp_path / "browser",
        state_path=tmp_path / "state.json",
        enable_adopted_shim=False,
    )
    try:
        with patch.object(browser_door, "BrowserSession", _FakeSession):
            browser.start()

        first_proc = browser._playwright_mcp_proc
        assert first_proc is not None
        first_rec = json.loads(
            (records_dir / f"run-{first_proc.pid}.json").read_text(encoding="utf-8")
        )
        assert first_rec["owner_pid"] == str(os.getpid())
        assert first_rec["cdp_endpoint"] == browser.cdp_url

        # Mutate cdp_url (simulating a rotated/recreated CDP endpoint) and call reset().
        new_cdp_url = "http://127.0.0.1:19444/new-token"
        with patch.object(
            type(browser.cdp_proxy),
            "authed_http_url",
            new_callable=lambda: property(lambda _self: new_cdp_url),
        ):
            browser.reset()

        second_proc = browser._playwright_mcp_proc
        assert second_proc is not None
        assert second_proc.pid != first_proc.pid
        second_rec = json.loads(
            (records_dir / f"run-{second_proc.pid}.json").read_text(encoding="utf-8")
        )
        assert second_rec["cdp_endpoint"] == new_cdp_url
        assert second_rec["owner_pid"] == str(os.getpid())

        # Verify first sidecar was stopped.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and first_proc.poll() is None:
            time.sleep(0.05)
        assert first_proc.poll() is not None
    finally:
        browser.close()


# ---------------------------------------------------------------------------
# A6 (Class 3 URL): Canonical first page
# ---------------------------------------------------------------------------


def test_a6_canonical_site_url_rewrites_host_and_preserves_parts(
    tmp_path: Path,
) -> None:
    assert (
        canonical_site_url(
            "http://app.test/x?y=1", {"app.test": "example-com.test"}
        )
        == "http://example-com.test/x?y=1"
    )
    assert (
        canonical_site_url(
            "https://APP.TEST:8443/path/to/page?a=1&b=2#sec",
            {"app.test": "example-com.test"},
        )
        == "https://example-com.test:8443/path/to/page?a=1&b=2#sec"
    )
    assert (
        canonical_site_url(
            "http://other.test/x?y=1", {"app.test": "example-com.test"}
        )
        == "http://other.test/x?y=1"
    )
    assert canonical_site_url("http://app.test/x", {}) == "http://app.test/x"

    # Also verify kit_browser_factory applies canonical_site_url to BROWSER_FIRST_PAGE.
    port_plan = PortPlan(
        ordinals={"site": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    cfg = SurfaceConfig(
        allowed_sites=("example-com.test",),
        first_page="http://app.test/login?next=/dashboard",
    )
    context = SpawnContext(
        work_directory=tmp_path,
        port_plan=port_plan,
        credentials={},
        secret_values={},
        secret_purposes={},
        simulated_sites=(("example-com.test", "site"),),
        site_host_aliases={"app.test": "example-com.test"},
        surface_config=cfg,
        user_resolver=lambda _u: None,
    )
    with patch.object(kit_browser, "chromium_binary", return_value="/usr/bin/true"):
        make = kit_browser_factory(context)
        kb = make(0, MemoryLog())
    try:
        assert (
            kb.environment()["BROWSER_FIRST_PAGE"]
            == "http://example-com.test/login?next=/dashboard"
        )
    finally:
        kb.close()


# ---------------------------------------------------------------------------
# A2 (Class 1a'): ESM loader hook + loud fallback marker
# ---------------------------------------------------------------------------


def test_a2_esm_loader_generated_and_injected_into_node_options_with_version_gate(
    tmp_path: Path,
) -> None:
    assert parse_node_version("v20.6.0") == (20, 6)
    assert node_supports_esm_import((20, 6)) is True
    assert node_supports_esm_import((22, 0)) is True
    assert node_supports_esm_import((20, 5)) is False
    assert node_supports_esm_import((18, 19)) is False

    # Modern Node (>=20.6) exports both CJS and ESM hook env vars.
    shim_new = AdoptedBrowserShim(
        tmp_path / "shim-new",
        real_binary="/usr/bin/true",
        proxy_url="http://127.0.0.1:8888",
        cdp_port=9222,
        node_version=(20, 6),
    )
    shim_new.prepare()
    assert shim_new.node_esm_hook_path is not None and shim_new.node_esm_hook_path.is_file()
    assert shim_new.node_esm_loader_path is not None and shim_new.node_esm_loader_path.is_file()
    assert stat.S_IMODE(shim_new.node_esm_hook_path.stat().st_mode) == 0o644
    env_new = shim_new.environment()
    assert env_new[ADOPTED_NODE_ESM_HOOK_ENV] == str(shim_new.node_esm_hook_path)
    assert ADOPTED_NODE_HOOK_ENV in env_new

    # Older Node (<20.6) keeps CommonJS only.
    shim_old = AdoptedBrowserShim(
        tmp_path / "shim-old",
        real_binary="/usr/bin/true",
        proxy_url="http://127.0.0.1:8888",
        cdp_port=9222,
        node_version=(18, 19),
    )
    shim_old.prepare()
    env_old = shim_old.environment()
    assert ADOPTED_NODE_HOOK_ENV in env_old
    assert ADOPTED_NODE_ESM_HOOK_ENV not in env_old

    # Verify spawn_source_process references the ESM loader from NODE_OPTIONS via --import.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    captured: list[dict[str, str]] = []

    def spy_runner(command: list[str], *, env: dict[str, str], **_kwargs: Any) -> Any:
        captured.append(dict(env))
        return SimpleNamespace(pid=12345, process_group=12345, is_running=lambda: True)

    port_plan = PortPlan(
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    proc_spec = SourceProcess(
        name="agent",
        working_directory=".",
        user=ProcessUser.SVC_AGENT,
        run_command=["node", "index.mjs"],
        environment={"NODE_OPTIONS": "--max-old-space-size=1024"},
    )
    spawn_source_process(
        proc_spec,
        build_dir=build_dir,
        world_dir=tmp_path / "world",
        world_index=0,
        port_plan=port_plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=spy_runner,
        user_resolver=lambda _u: None,
        egress_environment=env_new,
    )
    node_opts = captured[-1]["NODE_OPTIONS"]
    assert f'--require="{shim_new.node_hook_path}"' in node_opts
    assert f'--import="{shim_new.node_esm_hook_path.resolve().as_uri()}"' in node_opts


@pytest.mark.skipif(
    shutil.which("node") is None or not node_supports_esm_import(),
    reason="Node >= 20.6 not installed",
)
def test_a2_node_esm_import_intercepts_playwright_and_emits_loud_fallback(
    tmp_path: Path,
) -> None:
    shim = AdoptedBrowserShim(
        tmp_path / "shim",
        real_binary="/usr/bin/true",
        proxy_url="http://127.0.0.1:8888",
        cdp_port=9222,
    )
    shim.prepare()
    assert shim.node_hook_path is not None
    assert shim.node_esm_hook_path is not None

    # Create a pure-ESM playwright stub (CommonJS Module._load alone would miss ESM imports).
    pw_dir = tmp_path / "node_modules" / "playwright"
    pw_dir.mkdir(parents=True)
    (pw_dir / "package.json").write_text(
        json.dumps({"name": "playwright", "type": "module", "main": "index.mjs"}),
        encoding="utf-8",
    )
    (pw_dir / "index.mjs").write_text(
        """
export const __state = { failCdp: false, localLaunches: 0, localPersistent: 0 };
export const chromium = {
  async launch() {
    __state.localLaunches += 1;
    return { kind: 'local-launch', async close() {} };
  },
  async launchPersistentContext() {
    __state.localPersistent += 1;
    return { kind: 'local-persistent', async close() {} };
  },
  async connectOverCDP(url) {
    if (__state.failCdp) {
      throw new Error('ECONNREFUSED cdp');
    }
    const ctx = { kind: 'cdp-ctx', async close() {} };
    return {
      kind: 'cdp-browser',
      url,
      contexts() { return [ctx]; },
      async close() {},
    };
  },
};
""",
        encoding="utf-8",
    )

    driver = tmp_path / "agent.mjs"
    driver.write_text(
        """
import { chromium, __state } from 'playwright';

const b1 = await chromium.launch();
const ctx1 = await chromium.launchPersistentContext('/tmp/p');
await ctx1.close();

__state.failCdp = true;
const bFallback = await chromium.launch();
const ctxFallback = await chromium.launchPersistentContext('/tmp/p2');

console.log(JSON.stringify({
  b1Kind: b1.kind,
  b1Url: b1.url,
  ctx1Kind: ctx1.kind,
  bFallbackKind: bFallback.kind,
  ctxFallbackKind: ctxFallback.kind,
  localLaunches: __state.localLaunches,
  localPersistent: __state.localPersistent,
}));
""",
        encoding="utf-8",
    )

    esm_uri = shim.node_esm_hook_path.resolve().as_uri()
    env = dict(os.environ)
    env["NODE_OPTIONS"] = (
        f'--require="{shim.node_hook_path}" --import="{esm_uri}"'
    )
    env["ALK_BROWSER_CDP_URL"] = "http://127.0.0.1:9444/esm-tok"

    proc = subprocess.run(
        ["node", str(driver)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip())
    assert data["b1Kind"] == "cdp-browser"
    assert data["b1Url"] == "http://127.0.0.1:9444/esm-tok"
    assert data["ctx1Kind"] == "cdp-ctx"
    assert data["bFallbackKind"] == "local-launch"
    assert data["ctxFallbackKind"] == "local-persistent"
    assert data["localLaunches"] == 1
    assert data["localPersistent"] == 1

    # Structured stderr markers emitted for BOTH failed CDP adoption attempts.
    fallback_lines = [
        line
        for line in proc.stderr.splitlines()
        if line.startswith(ADOPTED_FALLBACK_MARKER)
    ]
    assert len(fallback_lines) == 2
    assert any("launch_cdp_connect_failed" in line for line in fallback_lines)
    assert any("launch_persistent_cdp_connect_failed" in line for line in fallback_lines)


def test_a4_read_site_host_aliases_finds_certified_bundle_generated_site_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Certified bundles store site.json at generated/tool-server/site.json;
    read_site_host_aliases must auto-alias declared simulated hosts to it."""
    monkeypatch.delenv("ALK_SITE_HOST_ALIASES", raising=False)
    bundle_dir = tmp_path / "certified-bundle"
    (bundle_dir / "generated" / "tool-server").mkdir(parents=True)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "surface": {
                    "sites": [
                        {
                            "name": "moodle_portal",
                            "host": "dle.plaksha.edu.in",
                            "mode": "simulated",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "generated" / "tool-server" / "site.json").write_text(
        json.dumps({"host": "moodle-plaksha.test", "name": "Plaksha Moodle"}),
        encoding="utf-8",
    )
    from fi.alk.harness import browser_runtime

    aliases = browser_runtime.read_site_host_aliases(None, bundle_dir=bundle_dir)
    assert aliases == {"dle.plaksha.edu.in": "moodle-plaksha.test"}


def test_a4_alias_pointing_to_live_host_never_terminates_tls() -> None:
    """P1-1 regression: TLS termination must apply ONLY when the host resolves to a simulated
    route; an alias pointing to a live external host must retain end-to-end TLS."""
    tls = SiteTls.create()
    proxy = EgressProxy(
        ("live.example.com",),
        None,
        host_aliases={"alias.example.org": "live.example.com"},
        site_tls=tls,
    )
    try:
        assert proxy.allows("alias.example.org") is True
        assert proxy._route_for("alias.example.org") is None
        assert proxy.should_terminate_tls("alias.example.org", 443) is False
        assert proxy.should_terminate_tls("live.example.com", 443) is False
    finally:
        proxy.close()


def test_a4_read_site_host_aliases_repairs_stale_test_alias_target_from_job_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When job.json retains a stale .test alias target (e.g. from an earlier scaffold_site
    before re-scaffolding to moodle-plaksha.test), read_site_host_aliases must update it to
    the actually served site.json host."""
    monkeypatch.delenv("ALK_SITE_HOST_ALIASES", raising=False)
    from fi.alk.harness import browser_runtime

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "site_host_aliases": {
                        "dle.plaksha.edu.in": "dle-plaksha.test",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    bundle_dir = tmp_path / "certified-bundle"
    (bundle_dir / "generated" / "tool-server").mkdir(parents=True)
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "surface": {
                    "sites": [
                        {
                            "name": "moodle_portal",
                            "host": "dle.plaksha.edu.in",
                            "mode": "simulated",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (bundle_dir / "generated" / "tool-server" / "site.json").write_text(
        json.dumps({"host": "moodle-plaksha.test", "name": "Plaksha Moodle"}),
        encoding="utf-8",
    )
    aliases = browser_runtime.read_site_host_aliases(work_dir, bundle_dir=bundle_dir)
    assert aliases == {"dle.plaksha.edu.in": "moodle-plaksha.test"}
