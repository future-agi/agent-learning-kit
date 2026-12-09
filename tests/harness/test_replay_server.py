"""Tests for `fi.alk.harness.replay_server` and replay/alias integration in `site_server`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from fi.alk.harness.bindings import BoundResult
from fi.alk.harness.releases import ORIGINAL_HOST_HEADER, SITE_KEY_HEADER
from fi.alk.harness.replay_server import (
    build_csp,
    filter_replay_headers,
    strip_set_cookie_attributes,
)
from fi.alk.harness.site_server import CSP_HEADER, SITE_DIRECT_ACCESS, build_app
from fi.alk.harness.url_gym.replay_archive import ArchiveWriter, ReplayArchive
from fi.alk.harness.url_gym.route_aliases import parse_route_aliases


class _FakeWorld:
    def __init__(self) -> None:
        self.database_url = ""
        self.calls: list[tuple[str, Any]] = []
        self.handlers = {
            "add_to_cart": object(),
            "get_cart": object(),
            "refuse_checkout": object(),
        }
        self.environment_tools = [
            {
                "name": "add_to_cart",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sku": {"type": "string"},
                        "qty": {"type": "integer"},
                    },
                },
            },
            {
                "name": "get_cart",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "refuse_checkout",
                "parameters": {"type": "object", "properties": {}},
            },
        ]

    def call(self, tool: str, arguments: Any) -> BoundResult:
        self.calls.append((tool, arguments))
        if tool == "add_to_cart":
            return BoundResult(
                "ok",
                "",
                {
                    "added": True,
                    "sku": arguments.get("sku"),
                    "qty": arguments.get("qty"),
                },
                "",
            )
        if tool == "get_cart":
            return BoundResult("ok", "", {"items": [{"sku": "SKU-1", "qty": 2}]}, "")
        if tool == "refuse_checkout":
            return BoundResult("refused", "", None, "Cart is empty.")
        return BoundResult("invalid", "", None, f"unknown tool {tool!r}")

    def close(self) -> None:
        pass


def _make_site_dir(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "index.html").write_text(
        "<!doctype html><html><body>Placeholder</body></html>",
        encoding="utf-8",
    )
    return site


def test_build_csp_exact_opus_format() -> None:
    manifest = {
        "origins": [
            {"host": "docs.acme.com", "scheme": "https", "port": 443},
            {"host": "cdn.acme.com", "scheme": "https", "port": 443},
            {"host": "legacy.acme.com", "scheme": "http", "port": 80},
            {"host": "api.acme.com", "scheme": "https", "port": 8443},
        ],
        "csp": {
            "origins": [
                "https://docs.acme.com",
                "https://cdn.acme.com",
                "http://legacy.acme.com",
                "https://api.acme.com:8443",
            ],
            "script_hashes": ["'sha256-AbCdEf0123456789+/'", "'sha256-ZZZ='"],
            "style_hashes": ["'sha256-StYlEhAsH='"],
        },
    }
    csp = build_csp(manifest)
    origins = (
        "http://legacy.acme.com https://api.acme.com:8443 "
        "https://cdn.acme.com https://docs.acme.com"
    )
    hs = "'sha256-AbCdEf0123456789+/' 'sha256-ZZZ='"
    hst = "'sha256-StYlEhAsH='"
    expected = (
        f"default-src 'self' {origins}; "
        f"script-src 'self' {origins} {hs}; "
        f"style-src 'self' {origins} {hst}; "
        f"img-src 'self' {origins} data: blob:; "
        f"font-src 'self' {origins} data:; "
        f"connect-src 'self' {origins}; "
        f"frame-src 'self' {origins}; "
        f"worker-src 'self' {origins}; "
        "object-src 'none'; "
        "base-uri 'self'; "
        f"form-action 'self' {origins}; "
        "frame-ancestors 'self'"
    )
    assert csp == expected


@pytest.mark.parametrize(
    "bad_manifest",
    [
        # Forbidden unsafe-inline / unsafe-eval / unsafe-hashes / strict-dynamic in script_hashes
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"script_hashes": ["'unsafe-inline'"]},
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"script_hashes": ["'unsafe-eval'"]},
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"style_hashes": ["'unsafe-hashes'"]},
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"script_hashes": ["'strict-dynamic'"]},
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"script_hashes": ["blob:"]},
        },
        # Wildcard / scheme-only origins
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"origins": ["*"]},
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"origins": ["https://*.acme.com"]},
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"origins": ["https:"]},
        },
        # Non-manifest origin in csp.origins
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"origins": ["https://evil.example.org"]},
        },
        # CR/LF or semicolon injection
        {
            "origins": [
                {
                    "host": "docs.acme.com\r\nX-Injected: 1",
                    "scheme": "https",
                    "port": 443,
                }
            ],
        },
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"script_hashes": ["'sha256-abc='; script-src 'unsafe-eval'"]},
        },
        # Unknown CSP key smuggling
        {
            "origins": [{"host": "docs.acme.com", "scheme": "https", "port": 443}],
            "csp": {"raw_directives": "script-src 'unsafe-inline'"},
        },
    ],
)
def test_build_csp_rejects_unsafe_wildcards_and_injection(
    bad_manifest: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        build_csp(bad_manifest)


def test_header_filtering_and_set_cookie_stripping() -> None:
    cleaned_cookie = strip_set_cookie_attributes(
        "sid=abc123; Domain=docs.acme.com; Path=/; HttpOnly; Max-Age=3600; "
        "Expires=Wed, 21 Oct 2035 07:28:00 GMT; SameSite=Lax"
    )
    assert cleaned_cookie == "sid=abc123; Path=/; HttpOnly; SameSite=Lax"

    csp = "default-src 'self' https://docs.acme.com; object-src 'none'"
    pairs = filter_replay_headers(
        {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Encoding": "gzip",
            "Content-Length": "9999",
            "Connection": "keep-alive, X-Hop-Custom",
            "X-Hop-Custom": "should-drop",
            "Transfer-Encoding": "chunked",
            "Alt-Svc": 'h3=":443"',
            "Strict-Transport-Security": "max-age=63072000",
            "Report-To": '{"group":"default"}',
            "NEL": '{"report_to":"default"}',
            "Content-Security-Policy": "default-src * 'unsafe-inline'",
            "Content-Security-Policy-Report-Only": "default-src *",
            "Cache-Control": "public, max-age=86400",
            "Set-Cookie": "session=tok; Domain=.acme.com; Path=/; Max-Age=999",
            "X-App-Version": "1.2.3",
        },
        csp_header=csp,
    )
    header_dict = dict(pairs)
    for dropped in (
        "content-encoding",
        "content-length",
        "connection",
        "x-hop-custom",
        "transfer-encoding",
        "alt-svc",
        "strict-transport-security",
        "report-to",
        "nel",
        "content-security-policy-report-only",
    ):
        assert dropped not in header_dict

    assert header_dict["content-type"] == "text/html; charset=utf-8"
    assert header_dict["x-app-version"] == "1.2.3"
    assert header_dict["set-cookie"] == "session=tok; Path=/"
    assert header_dict["cache-control"] == "no-store"
    assert header_dict["content-security-policy"] == csp
    assert header_dict["x-content-type-options"] == "nosniff"


def test_live_replay_server_serves_hits_cursors_misses_headers_and_guards(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "replay"
    html_body = (
        "<!doctype html><html><head><script>window.v=1;</script></head>"
        "<body><h1>Acme Docs</h1></body></html>"
    ).encode("utf-8")

    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/",
            status=200,
            resp_headers={
                "Content-Type": "text/html; charset=utf-8",
                "Alt-Svc": 'h3=":443"',
                "Strict-Transport-Security": "max-age=31536000",
                "Set-Cookie": "sid=1; Domain=docs.acme.com; Path=/; HttpOnly",
                "Content-Security-Policy": "default-src * 'unsafe-inline'",
                "Cache-Control": "public, max-age=3600",
            },
            resp_body=html_body,
        )
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/api/poll",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"step":1}',
            seq=0,
        )
        writer.add_exchange(
            method="GET",
            origin="https://docs.acme.com",
            path="/api/poll",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"step":2}',
            seq=1,
        )
        writer.finalize(
            capture_epoch_ms=1765238400000,
            prng_seed=7,
            start_url="https://docs.acme.com/",
            canonical_host="acme-docs.test",
        )

    world = _FakeWorld()
    direct_access: list[tuple[str, str, str]] = []
    misses: list[dict[str, Any]] = []

    with ReplayArchive.open(replay_dir) as archive:
        expected_csp = build_csp(archive.manifest)
        app = build_app(
            world,  # type: ignore[arg-type]
            site_dir=_make_site_dir(tmp_path),
            site_key="secret-key",
            on_direct_access=lambda name, method, path: direct_access.append(
                (name, method, path)
            ),
            replay=archive,
            on_replay_miss=misses.append,
        )
        base_headers = {
            SITE_KEY_HEADER: "secret-key",
            ORIGINAL_HOST_HEADER: "docs.acme.com",
        }
        with TestClient(app) as client:
            # 1. Healthz works without site key and uses sealed CSP
            r_health = client.get("/healthz")
            assert r_health.status_code == 200
            assert r_health.headers["content-security-policy"] == expected_csp

            # 2. Missing site key -> 403 + direct access recorded
            r_no_key = client.get("/", headers={ORIGINAL_HOST_HEADER: "docs.acme.com"})
            assert r_no_key.status_code == 403
            assert direct_access[-1] == (SITE_DIRECT_ACCESS, "GET", "/")

            # 3. Missing ORIGINAL_HOST_HEADER -> 400 + direct access recorded
            r_no_host = client.get("/", headers={SITE_KEY_HEADER: "secret-key"})
            assert r_no_host.status_code == 400
            assert direct_access[-1] == (SITE_DIRECT_ACCESS, "GET", "/")

            # 4. HTML hit with header stripping and forced security headers
            r_html = client.get("/", headers=base_headers)
            assert r_html.status_code == 200
            assert r_html.content == html_body
            assert "alt-svc" not in r_html.headers
            assert "strict-transport-security" not in r_html.headers
            assert r_html.headers["set-cookie"] == "sid=1; Path=/; HttpOnly"
            assert r_html.headers["cache-control"] == "no-store"
            assert r_html.headers["x-content-type-options"] == "nosniff"
            assert r_html.headers["content-security-policy"] == expected_csp
            assert "'unsafe-inline'" not in r_html.headers["content-security-policy"]

            # 5. Sequential cursors advance and clamp to last response
            r_poll_1 = client.get("/api/poll", headers=base_headers)
            r_poll_2 = client.get("/api/poll", headers=base_headers)
            r_poll_3 = client.get("/api/poll", headers=base_headers)
            assert r_poll_1.json() == {"step": 1}
            assert r_poll_2.json() == {"step": 2}
            assert r_poll_3.json() == {"step": 2}

            # 6. Telemetry miss -> 204
            r_tel = client.post(
                "/g/collect",
                headers={
                    SITE_KEY_HEADER: "secret-key",
                    ORIGINAL_HOST_HEADER: "www.google-analytics.com",
                },
            )
            assert r_tel.status_code == 204
            assert r_tel.content == b""

            # 7. Unmatched JSON API -> 404 replay_miss (never in world.calls)
            r_miss = client.get("/api/unknown-endpoint", headers=base_headers)
            assert r_miss.status_code == 404
            assert r_miss.json() == {"error": "replay_miss"}

    # Replay misses never write to world tool handlers / _alk_tool_trace.
    assert world.calls == []
    assert [m["kind"] for m in misses] == ["telemetry", "replay_miss"]


def test_route_aliases_take_priority_over_replay_and_map_errors(
    tmp_path: Path,
) -> None:
    replay_dir = tmp_path / "replay"
    with ArchiveWriter(replay_dir) as writer:
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/api/cart",
            status=200,
            resp_headers={"Content-Type": "application/json"},
            resp_body=b'{"items":[],"stale":true}',
        )
        writer.add_exchange(
            method="GET",
            origin="https://shop.acme.com",
            path="/catalog",
            status=200,
            resp_headers={"Content-Type": "text/html"},
            resp_body=b"<h1>Catalog</h1>",
        )
        writer.finalize(canonical_host="shop-acme.test")

    aliases = parse_route_aliases(
        [
            {
                "method": "GET",
                "origin": "shop.acme.com",
                "path_template": "/api/cart",
                "tool": "get_cart",
                "response": "tool_result",
            },
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/cart/{sku}",
                "tool": "add_to_cart",
                "args": {
                    "sku": {"kind": "path", "ref": "sku"},
                    "qty": {"kind": "query", "ref": "qty"},
                },
                "response": "tool_result",
                "status_ok": 201,
            },
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/checkout",
                "tool": "refuse_checkout",
            },
        ],
        known_tools={"get_cart", "add_to_cart", "refuse_checkout"},
    )

    world = _FakeWorld()
    with ReplayArchive.open(replay_dir) as archive:
        app = build_app(
            world,  # type: ignore[arg-type]
            site_dir=_make_site_dir(tmp_path),
            site_key="k",
            on_direct_access=lambda *_: None,
            replay=archive,
            aliases=aliases,
        )
        headers = {
            SITE_KEY_HEADER: "k",
            ORIGINAL_HOST_HEADER: "shop.acme.com",
        }
        with TestClient(app) as client:
            # Overlaid GET /api/cart hits WorldTools instead of stale replay
            r_cart = client.get("/api/cart", headers=headers)
            assert r_cart.status_code == 200
            assert r_cart.json() == {"items": [{"sku": "SKU-1", "qty": 2}]}

            # Overlaid POST /api/cart/{sku}?qty=3 coerces qty to int and returns 201
            r_add = client.post("/api/cart/WIDGET-9?qty=3", headers=headers)
            assert r_add.status_code == 201
            assert r_add.json() == {"added": True, "sku": "WIDGET-9", "qty": 3}

            # Refused outcome maps to 422
            r_refused = client.post("/api/checkout", headers=headers)
            assert r_refused.status_code == 422
            assert r_refused.json() == {"ok": False, "error": "Cart is empty."}

            # Unmatched route still falls through to replay archive
            r_catalog = client.get("/catalog", headers=headers)
            assert r_catalog.status_code == 200
            assert r_catalog.text == "<h1>Catalog</h1>"


def test_simulated_mode_keeps_literal_default_src_self_csp(tmp_path: Path) -> None:
    world = _FakeWorld()
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=_make_site_dir(tmp_path),
        site_key="k",
        on_direct_access=lambda *_: None,
    )
    with TestClient(app) as client:
        resp = client.get("/", headers={SITE_KEY_HEADER: "k"})
    assert resp.status_code == 200
    assert resp.headers["content-security-policy"] == CSP_HEADER == "default-src 'self'"
