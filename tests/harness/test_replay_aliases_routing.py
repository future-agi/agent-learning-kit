"""Tests for multi-alias replay routing, atomic route/alias swaps, and ensuring
alias-only metadata is never misclassified as a live external site."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib import error, request

import pytest

from fi.alk.harness import kit_browser
from fi.alk.harness.authoring_runtime_validation import _is_live_site_environment
from fi.alk.harness.browser_environment import allowed_sites, simulated_site_hosts
from fi.alk.harness.browser_runtime import read_site_host_aliases
from fi.alk.harness.contract import SurfaceNeeds, SurfaceSite
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.kit_browser import BrowserProxy, KitBrowser
from fi.alk.harness.releases import (
    ORIGINAL_HOST_HEADER,
    ORIGINAL_SCHEME_HEADER,
    SITE_KEY_HEADER,
)
from fi.alk.harness.site_tls import SiteTls
from fi.alk.harness.world_door import MemoryLog


class _ReplayEchoServer:
    """Loopback simulated server verifying ``X-ALK-Site-Key`` and echoing routing headers."""

    def __init__(self, expected_key: str) -> None:
        self.expected_key = expected_key
        self.seen: list[dict[str, Any]] = []
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                headers = {k.lower(): v for k, v in self.headers.items()}
                owner.seen.append({"path": self.path, "headers": headers})
                if headers.get(SITE_KEY_HEADER) != owner.expected_key:
                    payload = b'{"error": "bad site key"}'
                    self.send_response(403)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(payload)))
                    self.send_header("connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = json.dumps(
                    {
                        "path": self.path,
                        "host": headers.get("host", ""),
                        "original_host": headers.get(ORIGINAL_HOST_HEADER, ""),
                        "original_scheme": headers.get(ORIGINAL_SCHEME_HEADER, ""),
                        "site_key": headers.get(SITE_KEY_HEADER, ""),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.send_header("connection", "close")
                self.end_headers()
                self.wfile.write(payload)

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


def _http_get(proxy_url: str, url: str) -> tuple[int, bytes]:
    opener = request.build_opener(request.ProxyHandler({"http": proxy_url}))
    try:
        with opener.open(url, timeout=5) as resp:
            return resp.status, resp.read()
    except error.HTTPError as exc:
        return exc.code, exc.read()


def _https_get(
    proxy_url: str,
    host: str,
    path: str,
    *,
    ca_cert_pem: bytes,
) -> tuple[int, bytes]:
    proxy_port = int(proxy_url.rsplit(":", 1)[1])
    raw = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    try:
        raw.sendall(
            f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii")
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = raw.recv(4096)
            if not chunk:
                break
            head += chunk
        status = int(head.split(b"\r\n", 1)[0].split()[1])
        if status != 200:
            return status, head
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=ca_cert_pem.decode("ascii"))
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        with ctx.wrap_socket(raw, server_hostname=host) as tls_sock:
            tls_sock.sendall(
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode(
                    "latin-1"
                )
            )
            resp = http.client.HTTPResponse(tls_sock, method="GET")
            resp.begin()
            return resp.status, resp.read()
    finally:
        raw.close()


def test_multiple_aliased_hosts_route_with_original_origin_headers() -> None:
    server = _ReplayEchoServer("replay-key-1")
    site_tls = SiteTls.create()
    log = MemoryLog()
    aliases = {
        "docs.acme.com": "acme-docs.test",
        "cdn.acme.com": "acme-docs.test",
        "api.acme.com": "acme-docs.test",
    }
    proxy = BrowserProxy(
        [],
        log,
        routes={"acme-docs.test": (server.port, "replay-key-1")},
        host_aliases=aliases,
        site_tls=site_tls,
    )
    try:
        for host, path in (
            ("docs.acme.com", "/getting-started"),
            ("cdn.acme.com", "/static/app.js"),
            ("api.acme.com", "/v1/search?q=auth"),
        ):
            status_tls, body_tls = _https_get(
                proxy.url, host, path, ca_cert_pem=site_tls.ca_cert_pem
            )
            assert status_tls == 200
            payload_tls = json.loads(body_tls)
            assert payload_tls == {
                "path": path,
                "host": "acme-docs.test",
                "original_host": host,
                "original_scheme": "https",
                "site_key": "replay-key-1",
            }

            status_http, body_http = _http_get(proxy.url, f"http://{host}{path}")
            assert status_http == 200
            payload_http = json.loads(body_http)
            assert payload_http == {
                "path": path,
                "host": "acme-docs.test",
                "original_host": host,
                "original_scheme": "http",
                "site_key": "replay-key-1",
            }

        # Unaliased third-party host fails closed with 403 and is logged as egress_blocked.
        blocked_status, _ = _http_get(proxy.url, "http://tracker.evil.org/pixel.gif")
        assert blocked_status == 403
        [row] = log.rows()
        assert (row["outcome"], row["refusal_code"]) == ("refused", "egress_blocked")
        assert row["arguments"] == {
            "host": "tracker.evil.org",
            "method": "GET",
            "via": "browser",
        }
    finally:
        proxy.close()
        server.close()


def test_browser_proxy_and_kit_browser_delegate_atomic_set_routes_to_egress_proxy(
    tmp_path: Path,
) -> None:
    # Single source of truth: duplicate kit_browser._validate_routes is gone and
    # BrowserProxy inherits EgressProxy.set_routes directly.
    assert not hasattr(kit_browser, "_validate_routes")
    assert BrowserProxy.set_routes is EgressProxy.set_routes

    server_a = _ReplayEchoServer("key-a")
    server_b = _ReplayEchoServer("key-b")
    kit = KitBrowser(
        binary="/opt/alk-chromium",
        sites=[],
        log=MemoryLog(),
        directory=tmp_path / "browser",
        state_path=tmp_path / "state.json",
        routes={"site-a.test": (server_a.port, "key-a")},
        host_aliases={"docs.acme.com": "site-a.test"},
        launch=lambda argv, cwd, env, log_path: object(),
        stop=lambda handle: None,
        enable_adopted_shim=False,
    )
    try:
        kit.start()
        status1, body1 = _http_get(kit.proxy.url, "http://docs.acme.com/a")
        assert status1 == 200
        assert json.loads(body1)["host"] == "site-a.test"

        # Invalid alias update fails closed without mutating existing routes or aliases.
        with pytest.raises(ValueError):
            kit.set_routes(
                {"site-b.test": (server_b.port, "key-b")},
                host_aliases={"*.wildcard.com": "site-b.test"},
            )
        status_still_a, body_still_a = _http_get(
            kit.proxy.url, "http://docs.acme.com/still-a"
        )
        assert status_still_a == 200
        assert json.loads(body_still_a)["host"] == "site-a.test"

        # Invalid route fails closed without mutating existing routes or aliases.
        with pytest.raises(ValueError):
            kit.set_routes(
                {"not-reserved.com": (server_b.port, "key-b")},
                host_aliases={"cdn.acme.com": "site-b.test"},
            )
        assert kit.proxy.allows("docs.acme.com") is True
        assert kit.proxy.allows("cdn.acme.com") is False

        # Atomic valid swap replaces both routes and aliases together.
        kit.set_routes(
            {"site-b.test": (server_b.port, "key-b")},
            host_aliases={"cdn.acme.com": "site-b.test"},
        )
        status_b, body_b = _http_get(kit.proxy.url, "http://cdn.acme.com/b")
        assert status_b == 200
        assert json.loads(body_b)["host"] == "site-b.test"
        assert json.loads(body_b)["original_host"] == "cdn.acme.com"
        assert kit.proxy.allows("docs.acme.com") is False
    finally:
        kit.close()
        server_a.close()
        server_b.close()


def test_alias_only_routing_metadata_is_not_classified_as_live_site() -> None:
    """Replay metadata declares only the canonical ``.test`` host in ``simulated_sites``
    and maps real hosts through ``site_host_aliases`` (never ``browser_allowed_sites``)."""
    metadata = {
        "simulated_sites": [
            {
                "host": "acme-docs.test",
                "name": "Acme Docs (replay)",
                "capability": "site",
            }
        ],
        "site_host_aliases": {
            "docs.acme.com": "acme-docs.test",
            "cdn.acme.com": "acme-docs.test",
            "api.acme.com": "acme-docs.test",
        },
        "browser_first_page": "https://docs.acme.com/",
        "egress_allowed_hosts": [],
    }
    contract = SimpleNamespace(
        surface=SurfaceNeeds(
            sites=[
                SurfaceSite(
                    name="Acme Docs",
                    purpose="Captured offline docs replay",
                    host="acme-docs.test",
                    mode="simulated",
                )
            ]
        )
    )
    job = SimpleNamespace(metadata=metadata)

    # 1. Alias-only metadata is NOT misclassified as a live_site environment.
    assert _is_live_site_environment(contract, job) is False
    assert simulated_site_hosts(metadata) == ("acme-docs.test",)
    assert allowed_sites(metadata) == ("acme-docs.test",)
    assert read_site_host_aliases(None, bundle_metadata=metadata) == {
        "docs.acme.com": "acme-docs.test",
        "cdn.acme.com": "acme-docs.test",
        "api.acme.com": "acme-docs.test",
    }

    # 2. If a real host is mistakenly placed in browser_allowed_sites, it IS live_site.
    live_job = SimpleNamespace(
        metadata={**metadata, "browser_allowed_sites": ["docs.acme.com"]}
    )
    assert _is_live_site_environment(contract, live_job) is True

    # 3. Fail-closed: if the canonical route is missing, aliased hosts are refused.
    proxy = BrowserProxy(
        [],
        MemoryLog(),
        routes={},
        host_aliases=metadata["site_host_aliases"],
    )
    try:
        assert proxy.allows("docs.acme.com") is False
        assert proxy.allows("cdn.acme.com") is False
    finally:
        proxy.close()
