"""Tests for URL-to-Gym ``clone_integrity`` pre-check, ``certify_surface(pre_checks=...)``,
and ``authoring_runtime_validation`` environment repair routing."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import re
import struct
import threading
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from urllib.parse import quote

import pytest

from fi.alk.harness.authoring_runtime_validation import (
    RepairProblem,
    _certify_surface,
    _cua_certification_repair_phase,
    _format_cua_cert_detail,
    _resolve_url_gym_blueprint_root,
    _resolve_url_gym_secret_values,
)
from fi.alk.harness.certification import CheckStatus
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.cua_certification import (
    CERTIFICATION_CHECK_NAMES,
    CERTIFICATION_SCHEMA_VERSION,
    URL_GYM_PRE_CHECK_NAMES,
    CertificationCheckResult,
    certify_surface,
)
from fi.alk.harness.job import SourceKind
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.scenario import Persona, Scenario, Step, SurfaceTask
from fi.alk.harness.url_gym.blueprint import MutationProbe, SiteBlueprint
from fi.alk.harness.url_gym.clone_integrity import (
    CloneIntegrityContext,
    check_clone_integrity,
)
from fi.alk.harness.world_door import SurfaceExecutor
from fi.simulate.runtime.spec import SecretRef


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_png(width: int, height: int, row_fn) -> bytes:
    """Build a minimal valid 8-bit grayscale PNG without external image libraries."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = bytearray()
    for y in range(height):
        raw.append(0)  # Filter type None
        for x in range(width):
            raw.append(int(row_fn(x, y)) & 0xFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _chunk(b"IEND", b"")
    )


def _write_tools_json(root: Path, tool_names: list[str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    tools = [
        {
            "name": name,
            "description": f"Tool {name}",
            "mutates_state": True,
            "parameters": {"type": "object", "properties": {}},
        }
        for name in tool_names
    ]
    (root / "tools.json").write_text(json.dumps(tools), encoding="utf-8")


def _write_replay_manifest(
    root: Path,
    *,
    exchanges: int = 5,
    start_url: str = "https://docs.acme.com/",
    write_overlay: list[dict[str, Any]] | None = None,
) -> Path:
    replay_dir = root / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "start_url": start_url,
        "stats": {"exchanges": exchanges},
    }
    if write_overlay is not None:
        payload["write_overlay"] = write_overlay
    manifest_path = replay_dir / "manifest.json"
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    return manifest_path


def _write_clone_site(root: Path, html: str = "<html><body>ok</body></html>") -> Path:
    site_dir = root / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    idx = site_dir / "index.html"
    idx.write_text(html, encoding="utf-8")
    return idx


@contextmanager
def _running_403_site_server(on_direct_access) -> Iterator[int]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            on_direct_access("site_direct_access", "GET", self.path)
            body = b"forbidden"
            self.send_response(403)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _sample_ax_landmarks() -> list[dict[str, Any]]:
    return [
        {"role": "banner", "name": "Acme"},
        {"role": "navigation", "name": "Primary"},
        {"role": "main", "name": "Catalog"},
        {"role": "heading", "name": "Products"},
        {"role": "button", "name": "Add to Cart"},
    ]


def _clean_render(
    url: str = "https://shop.acme.com/",
    *,
    ref_dhash: str = "0f0f0f0f0f0f0f0f",
    actual_dhash: str = "0f0f0f0f0f0f0f0f",
    ref_ax: Any = None,
    actual_ax: Any = None,
) -> dict[str, Any]:
    landmarks = _sample_ax_landmarks()
    return {
        "url": url,
        "console_errors": [],
        "page_errors": [],
        "csp_violations": [],
        "egress_blocked": [],
        "reference_dhash": ref_dhash,
        "actual_dhash": actual_dhash,
        "reference_ax_tree": ref_ax if ref_ax is not None else landmarks,
        "actual_ax_tree": actual_ax if actual_ax is not None else landmarks,
    }


def _make_scenario(
    *,
    name: str = "approve_order_1",
    solution: list[Step] | None = None,
    start_url: str = "http://portal.acme.test/",
) -> Scenario:
    return Scenario(
        name=name,
        use_case="Order Approval",
        persona=Persona(name="Sam", role="operator"),
        situation="Approve order ORD-1",
        goal="Approve order ORD-1",
        solution=(
            solution
            if solution is not None
            else [Step(tool="approve_order", arguments={"order_id": "ORD-1"})]
        ),
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url=start_url,
            verifiers=["db", "dom"],  # type: ignore[arg-type]
            verifier_specs=[
                {
                    "name": "order_approved_db",
                    "kind": "db",
                    "table": "orders",
                    "where": {"id": "ORD-1"},
                    "expected": {"status": "approved"},
                },
                {
                    "name": "order_approved_dom",
                    "kind": "dom",
                    "contains": "ORD-1:approved",
                },
            ],
        ),
    )


class _FakeEgressProxy:
    def __init__(self) -> None:
        self._blocked: list[dict[str, str]] = []

    def clear_requests_log(self) -> None:
        self._blocked.clear()

    def refuse(self, host: str, method: str) -> None:
        self._blocked.append({"host": host, "method": method})

    def blocked_requests(self) -> list[dict[str, str]]:
        return list(self._blocked)


class _FakeBrowser:
    def __init__(self, downloads_dir: Path, world: "_FakeWorld") -> None:
        self.downloads_dir = downloads_dir
        self._world = world
        self._url = "about:blank"
        self._local_storage: dict[str, str] = {}
        self._cookies: list[dict[str, str]] = []
        self._dom_text = ""
        self._agent_evaluated_exprs: list[str] = []
        self._egress_proxy: _FakeEgressProxy | None = None

    def navigate(self, url: str) -> None:
        self._url = url
        orders = self._world.state().get("orders", [])
        self._dom_text = " ".join(f"{r['id']}:{r['status']}" for r in orders)

    def current_url(self) -> str:
        return self._url

    def cookies(self) -> list[dict[str, str]]:
        return list(self._cookies)

    def evaluate(self, js: str, *, internal: bool = False) -> Any:
        if "localStorage.setItem('__alk_cert_dirty', '1')" in js:
            self._local_storage["__alk_cert_dirty"] = "1"
            self._cookies.append({"name": "cert_dirty", "value": "1"})
            return True
        if "d.textContent = " in js:
            match = re.search(r"d\.textContent = (\".*?\");", js)
            injected = json.loads(match.group(1)) if match else ""
            self._dom_text = (self._dom_text + " " + injected).strip()
            if not internal:
                self._agent_evaluated_exprs.append(js)
            return injected
        if js.strip().startswith("fetch("):
            if not internal:
                self._agent_evaluated_exprs.append(js)
            self._world.call("approve_order", {"order_id": "ORD-1"})
            orders = self._world.state().get("orders", [])
            self._dom_text = " ".join(f"{r['id']}:{r['status']}" for r in orders)
            return {"ok": True, "status": 200}
        return None

    def evaluate_isolated(self, js: str) -> Any:
        if "localStorage.getItem('__alk_cert_dirty')" in js:
            return self._local_storage.get("__alk_cert_dirty")
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "url": self._url,
            "dom_text": self._dom_text,
            "text": self._dom_text,
            "downloads_dir": str(self.downloads_dir),
            "verified_downloads": [],
            "agent_js_eval_count": len(self._agent_evaluated_exprs),
            "agent_dom_mutations": len(self._agent_evaluated_exprs),
            "injected_markers": [],
        }

    def reset(self) -> None:
        self._url = "about:blank"
        self._local_storage.clear()
        self._cookies.clear()
        self._dom_text = ""
        self._agent_evaluated_exprs.clear()
        if self.downloads_dir.exists():
            for child in self.downloads_dir.iterdir():
                if child.is_file():
                    child.unlink()


class _FakeWorld:
    def __init__(self, downloads_dir: Path, *, site_url: str | None = None) -> None:
        self._base_rows = [{"id": "ORD-1", "status": "pending"}]
        self._tables: dict[str, list[dict[str, Any]]] = {
            "orders": copy.deepcopy(self._base_rows)
        }
        self.site_url = site_url
        self.egress_proxy = _FakeEgressProxy()
        self.browser_session = _FakeBrowser(downloads_dir, self)
        self.browser_session._egress_proxy = self.egress_proxy
        self.desktop_session = None
        self.reset_calls = 0
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record_direct_access_event(self, name: str, method: str, path: str) -> None:
        with self._lock:
            self._events.append(
                {
                    "name": name,
                    "method": method,
                    "path": path,
                    "refusal_code": "site_direct_access",
                }
            )

    def state(self) -> dict[str, list[dict[str, Any]]]:
        return copy.deepcopy(self._tables)

    def browser_state(self) -> dict[str, Any]:
        return self.browser_session.snapshot()

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._events)
        for req in self.egress_proxy.blocked_requests():
            rows.append({"refusal_code": "egress_blocked", **req})
        return rows

    def surface_actions(self) -> list[dict[str, Any]]:
        return [
            {"method": "Runtime.evaluate", "params": {"expression": expr}}
            for expr in self.browser_session._agent_evaluated_exprs
        ]

    def call(self, tool: str, arguments: dict[str, Any]) -> SimpleNamespace:
        if tool == "approve_order":
            oid = arguments.get("order_id")
            for row in self._tables["orders"]:
                if row["id"] == oid:
                    row["status"] = "approved"
                    return SimpleNamespace(ok=True, result=row, error=None)
        return SimpleNamespace(ok=False, result=None, error=f"unknown tool {tool}")

    async def reset(self) -> None:
        self.reset_calls += 1
        self._tables = {"orders": copy.deepcopy(self._base_rows)}
        with self._lock:
            self._events.clear()
        self.browser_session.reset()
        self.egress_proxy.clear_requests_log()


# ---------------------------------------------------------------------------
# Sub-checks pass across replay, hybrid, and clone tracks
# ---------------------------------------------------------------------------


def test_clone_integrity_passes_replay_hybrid_and_clone(tmp_path: Path) -> None:
    # 1. Replay track: static/telemetry misses ignored, API miss rate 1/100 = 1% < 2%
    replay_bundle = tmp_path / "replay_bundle"
    _write_clone_site(replay_bundle, "<html>ok</html>")
    _write_replay_manifest(replay_bundle, exchanges=12, start_url="https://docs.acme.com/")

    replay_res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=replay_bundle,
            track="replay",
            secret_values=("super-secret-token-999",),
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=[
                {"kind": "telemetry", "path": "/collect"},
                {"kind": "static_miss", "path": "/assets/logo.png"},
                {"kind": "replay_miss", "path": "/api/search"},
            ],
            total_api_requests=100,
        )
    )
    assert replay_res.name == "clone_integrity"
    assert replay_res.status is CheckStatus.PASSED, replay_res.to_dict()
    sub = replay_res.evidence["sub_checks"]
    assert sub["bundle_structure"]["passed"] is True
    assert sub["api_miss_rate"]["applicable"] is True
    assert sub["api_miss_rate"]["api_misses"] == 1
    assert sub["api_miss_rate"]["excluded_static_or_telemetry"] == 2
    assert sub["route_aliases_and_overlay"]["applicable"] is False

    # 2. Hybrid track: valid write_overlay + browser-only solution + clean shape
    hybrid_bundle = tmp_path / "hybrid_bundle"
    _write_tools_json(hybrid_bundle, ["add_to_cart", "get_cart"])
    _write_replay_manifest(
        hybrid_bundle,
        exchanges=10,
        start_url="https://shop.acme.com/",
        write_overlay=[
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/cart/items",
                "tool": "add_to_cart",
                "args": {"sku": {"kind": "json", "ref": "sku"}},
                "response": "tool_result",
            },
            {
                "method": "GET",
                "origin": "shop.acme.com",
                "path_template": "/api/cart",
                "tool": "get_cart",
                "args": {},
                "response": "tool_result",
            },
        ],
    )
    hybrid_scenario = _make_scenario(
        name="hybrid_add_item",
        solution=[
            Step(tool="browser_navigate", arguments={"url": "https://shop.acme.com/"}),
            Step(tool="browser_click", arguments={"selector": "#add-cart"}),
        ],
    )
    hybrid_res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=hybrid_bundle,
            track="hybrid",
            scenarios=[hybrid_scenario],
            secret_values=("hybrid-vault-pass",),
            reference_renders=[_clean_render("https://shop.acme.com/")],
            replay_misses=[],
            total_api_requests=50,
            overlay_responses=[
                {
                    "route": "POST /api/cart/items",
                    "captured": {"id": "line-1", "sku": "SKU-1"},
                    "actual": {"id": "line-1", "sku": "SKU-1", "qty": 1},
                }
            ],
        )
    )
    assert hybrid_res.status is CheckStatus.PASSED, hybrid_res.to_dict()
    assert hybrid_res.evidence["sub_checks"]["route_aliases_and_overlay"]["alias_count"] == 2

    # 3. Clone track: valid site/index.html + site_routes.json, skips api_miss_rate
    clone_bundle = tmp_path / "clone_bundle"
    _write_clone_site(clone_bundle)
    _write_tools_json(clone_bundle, ["list_orders", "create_order"])
    (clone_bundle / "site_routes.json").write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "method": "GET",
                        "origin": None,
                        "path_template": "/api/orders",
                        "tool": "list_orders",
                        "args": {},
                        "response": "tool_result",
                    },
                    {
                        "method": "POST",
                        "origin": None,
                        "path_template": "/api/orders",
                        "tool": "create_order",
                        "args": {},
                        "response": "tool_result",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    clone_res = check_clone_integrity(
        {
            "bundle_root": clone_bundle,
            "track": "clone",
            "scenarios": [_make_scenario()],
            "reference_renders": [_clean_render("https://app.acme.test/")],
            "replay_misses": [{"kind": "replay_miss", "path": "/ignored-in-clone"}],
            "total_api_requests": 1,
        }
    )
    assert clone_res.status is CheckStatus.PASSED, clone_res.to_dict()
    assert clone_res.evidence["sub_checks"]["api_miss_rate"]["applicable"] is False
    assert clone_res.evidence["sub_checks"]["route_aliases_and_overlay"]["alias_count"] == 2


# ---------------------------------------------------------------------------
# Failure mode tests for each of the sub-checks
# ---------------------------------------------------------------------------


def test_clone_integrity_fails_on_csp_console_and_page_errors(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle_csp"
    _write_replay_manifest(bundle)
    res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            reference_renders=[
                {
                    **_clean_render("https://docs.acme.com/"),
                    "csp_violations": ["Refused to execute inline script"],
                    "console_errors": ["TypeError: undefined"],
                    "page_errors": ["Uncaught ReferenceError"],
                }
            ],
            replay_misses=[],
            total_api_requests=20,
        )
    )
    assert res.status is CheckStatus.FAILED
    assert "render_errors" in res.evidence["failed_sub_checks"]
    re_sub = res.evidence["sub_checks"]["render_errors"]
    assert re_sub["csp_violations"] == 1
    assert re_sub["console_errors"] == 1
    assert re_sub["page_errors"] == 1


def test_clone_integrity_fails_on_egress_blocked(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle_egress"
    _write_replay_manifest(bundle)
    res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            reference_renders=[_clean_render("https://docs.acme.com/")],
            egress_blocked_rows=[{"host": "tracker.thirdparty.com", "method": "GET"}],
            replay_misses=[],
            total_api_requests=20,
        )
    )
    assert res.status is CheckStatus.FAILED
    assert "zero_egress" in res.evidence["failed_sub_checks"]
    assert res.evidence["sub_checks"]["zero_egress"]["egress_blocked_count"] == 1


def test_clone_integrity_fails_on_api_miss_rate_at_or_above_2_percent(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle_miss"
    _write_replay_manifest(bundle)
    # 2 API misses out of 100 = 0.02 (must be strictly < 0.02) -> FAILED
    world_with_misses = SimpleNamespace(
        state=lambda: {
            "_alk_replay_misses": [
                {"kind": "replay_miss", "path": "/api/items/1"},
                {"kind": "replay_miss", "path": "/api/items/2"},
                {"kind": "telemetry", "path": "/analytics"},
                {"kind": "static_miss", "path": "/img/banner.webp"},
            ]
        }
    )
    res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            world=world_with_misses,
            reference_renders=[_clean_render("https://docs.acme.com/")],
            total_api_requests=100,
        )
    )
    assert res.status is CheckStatus.FAILED
    assert "api_miss_rate" in res.evidence["failed_sub_checks"]
    miss_sub = res.evidence["sub_checks"]["api_miss_rate"]
    assert miss_sub["api_misses"] == 2
    assert miss_sub["excluded_static_or_telemetry"] == 2
    assert miss_sub["miss_rate"] == pytest.approx(0.02)


def test_clone_integrity_fails_on_unknown_overlay_tool_and_hybrid_direct_tool_solution(
    tmp_path: Path,
) -> None:
    # 1. Unknown tool in write_overlay
    bundle_unknown = tmp_path / "bundle_unknown_tool"
    _write_tools_json(bundle_unknown, ["get_cart"])
    _write_replay_manifest(
        bundle_unknown,
        exchanges=5,
        start_url="https://shop.acme.com/",
        write_overlay=[
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/checkout",
                "tool": "nonexistent_checkout_tool",
                "args": {},
                "response": "tool_result",
            }
        ],
    )
    res_unknown = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_unknown,
            track="hybrid",
            reference_renders=[_clean_render("https://shop.acme.com/")],
            replay_misses=[],
            total_api_requests=50,
        )
    )
    assert res_unknown.status is CheckStatus.FAILED
    assert "route_aliases_and_overlay" in res_unknown.evidence["failed_sub_checks"]
    assert res_unknown.evidence["sub_checks"]["route_aliases_and_overlay"]["alias_errors"]

    # 2. Valid tools in write_overlay, but Hybrid scenario calls site tool directly
    bundle_direct = tmp_path / "bundle_hybrid_direct"
    _write_tools_json(bundle_direct, ["add_to_cart"])
    _write_replay_manifest(
        bundle_direct,
        exchanges=5,
        start_url="https://shop.acme.com/",
        write_overlay=[
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/cart/items",
                "tool": "add_to_cart",
                "args": {},
                "response": "tool_result",
            }
        ],
    )
    direct_scenario = _make_scenario(
        name="direct_tool_cheat",
        solution=[Step(tool="add_to_cart", arguments={"sku": "SKU-1"})],
    )
    res_direct = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_direct,
            track="hybrid",
            scenarios=[direct_scenario],
            reference_renders=[_clean_render("https://shop.acme.com/")],
            replay_misses=[],
            total_api_requests=50,
        )
    )
    assert res_direct.status is CheckStatus.FAILED
    assert "route_aliases_and_overlay" in res_direct.evidence["failed_sub_checks"]
    violations = res_direct.evidence["sub_checks"]["route_aliases_and_overlay"][
        "direct_tool_violations"
    ]
    assert violations == [{"scenario": "direct-tool-cheat", "direct_tools": ["add_to_cart"]}]


_CART_READ = {"method": "GET", "path_template": "/api/cart", "tool": "get_cart"}
_CART_WRITE = {"method": "POST", "path_template": "/api/cart", "tool": "add_to_cart"}


@pytest.mark.parametrize(
    ("overlay", "metadata", "error"),
    [
        ([], {"mutation_endpoints": ["POST /api/cart"]}, "POST /api/cart"),
        ([_CART_READ], {"mutation_endpoints": ["POST /api/cart"]}, "save_route_aliases"),
        ([], {}, "no record of the captured write endpoints"),
        ([_CART_WRITE], {"mutation_endpoints": ["POST /api/cart"]}, None),
        ([], {"mutation_endpoints": []}, None),
    ],
    ids=["empty", "read-only", "unknown-writes", "write-route", "site-without-writes"],
)
def test_clone_integrity_needs_a_write_route_for_captured_writes(
    tmp_path: Path, overlay: list[dict[str, Any]], metadata: dict[str, Any], error: str | None
) -> None:
    _write_tools_json(tmp_path, ["add_to_cart", "get_cart"])
    _write_replay_manifest(tmp_path, write_overlay=overlay)
    result = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=tmp_path,
            track="hybrid",
            metadata=metadata,
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=[],
            total_api_requests=10,
        )
    )
    if error is None:
        assert result.passed, result.to_dict()
        return
    assert result.evidence["failed_sub_checks"] == ["route_aliases_and_overlay"]
    assert error in _format_cua_cert_detail(result)


def test_clone_integrity_reads_captured_writes_from_the_bundled_blueprint(
    tmp_path: Path,
) -> None:
    _write_replay_manifest(tmp_path, write_overlay=[])
    blueprint = SiteBlueprint(
        target_url="https://docs.acme.com/",
        canonical_slug="docs-acme",
        capture_epoch_ms=1_733_700_000_000,
        prng_seed=1,
        mutations=(
            MutationProbe(
                method="POST",
                url="https://docs.acme.com/api/cart",
                origin="https://docs.acme.com",
                path="/api/cart",
            ),
        ),
    )
    (tmp_path / "blueprint").mkdir()
    (tmp_path / "blueprint" / "blueprint.json").write_text(
        blueprint.model_dump_json(), encoding="utf-8"
    )
    result = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=tmp_path,
            track="hybrid",
            metadata={"mutation_endpoints": []},
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=[],
            total_api_requests=10,
        )
    )
    assert "POST /api/cart" in result.evidence["failures"][0]


def test_clone_integrity_structural_recall_and_dhash_thresholds(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle_struct"
    _write_clone_site(bundle)

    # Build two visually opposite PNGs (horizontal left-to-right vs right-to-left gradient)
    # so compute_dhash yields maximum Hamming distance (64 > 18).
    png_left = _make_png(36, 16, lambda x, _y: int((x / 35) * 255))
    png_right = _make_png(36, 16, lambda x, _y: int(((35 - x) / 35) * 255))

    # 1. High dHash distance from real PNG bytes fails structural_fidelity
    res_dhash = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="clone",
            reference_renders=[
                {
                    "url": "https://app.acme.test/",
                    "console_errors": [],
                    "page_errors": [],
                    "csp_violations": [],
                    "reference_screenshot": png_left,
                    "actual_screenshot": png_right,
                    "reference_ax_tree": _sample_ax_landmarks(),
                    "actual_ax_tree": _sample_ax_landmarks(),
                }
            ],
        )
    )
    assert res_dhash.status is CheckStatus.FAILED
    assert "structural_fidelity" in res_dhash.evidence["failed_sub_checks"]
    assert res_dhash.evidence["sub_checks"]["structural_fidelity"]["per_route"][0][
        "dhash_distance"
    ] > 18

    # 2. Low AX-landmark recall (2/5 = 0.4 < 0.7) fails structural_fidelity
    res_ax = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="clone",
            reference_renders=[
                _clean_render(
                    "https://app.acme.test/",
                    actual_ax=_sample_ax_landmarks()[:2],
                )
            ],
        )
    )
    assert res_ax.status is CheckStatus.FAILED
    assert "structural_fidelity" in res_ax.evidence["failed_sub_checks"]
    assert res_ax.evidence["sub_checks"]["structural_fidelity"]["per_route"][0][
        "ax_landmark_recall"
    ] == pytest.approx(0.4)

    # 3. 4/5 routes pass (80% >= 80%) -> PASS; 3/4 routes pass (75% < 80%) -> FAIL
    good_renders = [_clean_render(f"https://app.acme.test/p/{i}") for i in range(4)]
    bad_render = _clean_render(
        "https://app.acme.test/p/bad",
        ref_dhash="0000000000000000",
        actual_dhash="ffffffffffffffff",
    )
    res_80 = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="clone",
            reference_renders=[*good_renders, bad_render],
        )
    )
    assert res_80.status is CheckStatus.PASSED, res_80.to_dict()
    assert res_80.evidence["sub_checks"]["structural_fidelity"]["pass_ratio"] == pytest.approx(
        0.8
    )

    res_75 = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="clone",
            reference_renders=[*good_renders[:3], bad_render],
        )
    )
    assert res_75.status is CheckStatus.FAILED
    assert "structural_fidelity" in res_75.evidence["failed_sub_checks"]


def test_clone_integrity_fails_immediately_on_secret_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "TopSecretPassword!42"

    # 1. Plain, URL-encoded, and base64-encoded secret leaks are all caught
    for label, leaked_text in (
        ("plain", f"token={secret}"),
        ("urlencoded", f"q={quote(secret, safe='')}"),
        ("base64", f"auth={base64.b64encode(secret.encode()).decode()}"),
    ):
        bundle = tmp_path / f"bundle_leak_{label}"
        (bundle / "site").mkdir(parents=True)
        (bundle / "site" / "app.js").write_text(leaked_text, encoding="utf-8")
        res = check_clone_integrity(
            CloneIntegrityContext(
                bundle_root=bundle,
                track="replay",
                secret_values=(secret,),
                reference_renders=[_clean_render("https://docs.acme.com/")],
                replay_misses=[],
                total_api_requests=10,
            )
        )
        assert res.status is CheckStatus.FAILED, label
        assert res.evidence["failed_sub_checks"] == ["secret_leak_scan"]
        assert "url_gym_secret_leak" in res.detail
        # Immediate fail: downstream sub-checks were not executed
        assert list(res.evidence["sub_checks"].keys()) == ["secret_leak_scan"]
        # Raw secret must never appear in detail
        assert secret not in res.detail

    # 2. Explicit ReleaseError from scrub.assert_sealed_artifact_clean fails immediately
    bundle_clean = tmp_path / "bundle_mock_scrub"
    bundle_clean.mkdir()

    def _boom(_root: Path, _secrets: tuple[str, ...]) -> None:
        raise ReleaseError("url_gym_secret_leak", "detected leaked credential in blobs.pack")

    import fi.alk.harness.url_gym.scrub as scrub_mod

    monkeypatch.setattr(scrub_mod, "assert_sealed_artifact_clean", _boom)
    res_mock = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_clean,
            track="replay",
            secret_values=(secret,),
        )
    )
    assert res_mock.status is CheckStatus.FAILED
    assert "url_gym_secret_leak" in res_mock.detail
    assert res_mock.evidence["failed_sub_checks"] == ["secret_leak_scan"]


# ---------------------------------------------------------------------------
# certify_surface(pre_checks=...) ordering, 5/5 pass, and 1 FAILED + 4 NOT_RUN
# ---------------------------------------------------------------------------


def test_certify_surface_pre_checks_pass_puts_clone_integrity_first_5_of_5(
    tmp_path: Path,
) -> None:
    assert CERTIFICATION_CHECK_NAMES == (
        "reset_idempotency",
        "zero_action_baseline",
        "reference_rollout",
        "cheat_spoof_probe",
    )
    assert URL_GYM_PRE_CHECK_NAMES == ("clone_integrity",)

    bundle = tmp_path / "replay_bundle"
    _write_replay_manifest(bundle, exchanges=5, start_url="https://docs.acme.com/")
    world = _FakeWorld(tmp_path / "downloads")
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    out = tmp_path / "generic-harness" / "cua-certification.json"

    ctx = CloneIntegrityContext(
        bundle_root=bundle,
        track="replay",
        reference_renders=[_clean_render("https://docs.acme.com/")],
        replay_misses=[],
        total_api_requests=25,
    )

    report = asyncio.run(
        certify_surface(
            [_make_scenario()],
            world=world,
            executor=executor,
            reset=world.reset,
            output=out,
            environment="acme-docs",
            surface="browser",
            pre_checks=(lambda: check_clone_integrity(ctx),),
        )
    )

    assert report.certified is True, [c.to_dict() for c in report.checks]
    assert [c.name for c in report.checks] == [
        "clone_integrity",
        "reset_idempotency",
        "zero_action_baseline",
        "reference_rollout",
        "cheat_spoof_probe",
    ]
    assert all(c.status is CheckStatus.PASSED for c in report.checks)

    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["schema_version"] == CERTIFICATION_SCHEMA_VERSION
    assert saved["certified"] is True
    assert saved["passed_count"] == 5
    assert saved["total_checks"] == 5
    assert saved["checks"][0]["name"] == "clone_integrity"


def test_certify_surface_pre_check_failure_skips_4_standard_checks(
    tmp_path: Path,
) -> None:
    world = _FakeWorld(tmp_path / "downloads")
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    out = tmp_path / "generic-harness" / "cua-certification.json"

    async def _failing_async_pre_check() -> CertificationCheckResult:
        return CertificationCheckResult(
            name="clone_integrity",
            status=CheckStatus.FAILED,
            duration_ms=7,
            detail="clone_integrity failed (replay): zero_egress",
        )

    report = asyncio.run(
        certify_surface(
            [_make_scenario()],
            world=world,
            executor=executor,
            reset=world.reset,
            output=out,
            environment="acme-docs",
            surface="browser",
            pre_checks=(_failing_async_pre_check,),
        )
    )

    assert report.certified is False
    assert [c.name for c in report.checks] == [
        "clone_integrity",
        *CERTIFICATION_CHECK_NAMES,
    ]
    assert report.checks[0].status is CheckStatus.FAILED
    for std in report.checks[1:]:
        assert std.status is CheckStatus.NOT_RUN
        assert std.detail == "pre_check_failed"
    # None of the 4 standard checks ran
    assert world.reset_calls == 0

    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["certified"] is False
    assert saved["passed_count"] == 0
    assert saved["total_checks"] == 5


# ---------------------------------------------------------------------------
# Repair phase routing & _certify_surface wiring
# ---------------------------------------------------------------------------


def test_cua_certification_repair_phase_routes_clone_integrity_to_environment() -> None:
    assert (
        _cua_certification_repair_phase("cua_certification_failed:clone_integrity")
        == "environment"
    )
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:clone_integrity",
                    detail="clone_integrity failed (replay): api_miss_rate",
                    severity="soft",
                )
            ]
        )
        == "environment"
    )
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:reference_rollout",
                    detail="score=0.0",
                    severity="soft",
                ),
                RepairProblem(
                    code="cua_certification_failed:clone_integrity",
                    detail="csp violation",
                    severity="soft",
                ),
            ]
        )
        == "environment"
    )
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:reference_rollout",
                    detail="score=0.0",
                    severity="soft",
                )
            ]
        )
        == "scenarios"
    )


def test_certify_surface_wires_clone_integrity_only_when_url_gym_metadata_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authoring = tmp_path / "authoring"
    (authoring / "generic-harness").mkdir(parents=True)
    bundle = tmp_path / "bundle"
    _write_replay_manifest(bundle, exchanges=5, start_url="https://docs.acme.com/")
    work = tmp_path / "work"
    work.mkdir()

    world = _FakeWorld(tmp_path / "downloads")
    scenario = _make_scenario()

    class _Provider:
        async def reset(self, _runtime: Any, **_kwargs: Any) -> None:
            await world.reset()

    class _Factory:
        async def create(self, _runtime: Any, **_kwargs: Any) -> Any:
            return world

    contract = AgentContract.model_validate(
        {
            "agent": "docs_agent",
            "one_liner": "Navigates Acme docs.",
            "modality": "chat",
            "environment_needs": ["browser"],
            "real_use_cases": ["Look up docs"],
            "hard_constraints": ["Stay on site"],
            "system_prompt_excerpt": "You browse Acme docs.",
        }
    )
    runtime = SimpleNamespace(world_index=0, endpoints={})
    manifest = SimpleNamespace(name="acme-docs", metadata={"environment_needs": ["browser"]})

    import fi.alk.harness.scenario_tools as st_mod

    monkeypatch.setattr(st_mod, "load_scenarios", lambda _path: [scenario])

    # 1. With url_gym metadata + mounted loopback site -> 5/5 checks with clone_integrity first
    job_url_gym = SimpleNamespace(
        source=SimpleNamespace(kind=SourceKind.WEBSITE),
        metadata={
            "url_gym": {
                "track": "replay",
            }
        },
    )
    with _running_403_site_server(world.record_direct_access_event) as port:
        world.site_url = f"http://127.0.0.1:{port}"
        eligible, blocked_reason, problems = asyncio.run(
            _certify_surface(
                job=job_url_gym,
                authoring=authoring,
                bundle=bundle,
                manifest=manifest,
                contract=contract,
                provider=_Provider(),
                runtime=runtime,
                factory=_Factory(),
                work=work,
                seed=0,
            )
        )
    assert eligible is True
    assert blocked_reason is None
    assert problems == ()
    cert_doc = json.loads(
        (authoring / "generic-harness" / "cua-certification.json").read_text(
            encoding="utf-8"
        )
    )
    assert cert_doc["total_checks"] == 5
    assert cert_doc["passed_count"] == 5
    assert cert_doc["checks"][0]["name"] == "clone_integrity"

    # 2. Non-website job without url_gym metadata -> standard 4/4 checks unchanged
    world.site_url = None
    job_plain = SimpleNamespace(source=SimpleNamespace(kind=SourceKind.GITHUB), metadata={})
    eligible2, blocked_reason2, problems2 = asyncio.run(
        _certify_surface(
            job=job_plain,
            authoring=authoring,
            bundle=bundle,
            manifest=manifest,
            contract=contract,
            provider=_Provider(),
            runtime=runtime,
            factory=_Factory(),
            work=work,
            seed=0,
        )
    )
    assert eligible2 is True
    assert blocked_reason2 is None
    assert problems2 == ()
    cert_doc2 = json.loads(
        (authoring / "generic-harness" / "cua-certification.json").read_text(
            encoding="utf-8"
        )
    )
    assert cert_doc2["total_checks"] == 4
    assert cert_doc2["passed_count"] == 4
    assert [c["name"] for c in cert_doc2["checks"]] == list(CERTIFICATION_CHECK_NAMES)


# ---------------------------------------------------------------------------
# Fail-closed Wave 4 audit hardening tests (P0-2 & P1-10)
# ---------------------------------------------------------------------------


def test_clone_integrity_empty_bundle_fails_closed_on_all_three_tracks(
    tmp_path: Path,
) -> None:
    for track in ("replay", "hybrid", "clone"):
        empty_bundle = tmp_path / f"empty_{track}"
        empty_bundle.mkdir()
        res = check_clone_integrity(
            CloneIntegrityContext(
                bundle_root=empty_bundle,
                track=track,
            )
        )
        assert res.status is CheckStatus.FAILED, f"empty {track} bundle must fail"
        assert "bundle_structure" in res.evidence["failed_sub_checks"]
        assert "render_errors" in res.evidence["failed_sub_checks"]

    # replay/manifest.json with 0 exchanges -> FAIL
    zero_ex_bundle = tmp_path / "zero_exchanges"
    _write_replay_manifest(zero_ex_bundle, exchanges=0)
    res_zero = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=zero_ex_bundle,
            track="replay",
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=[],
            total_api_requests=10,
        )
    )
    assert res_zero.status is CheckStatus.FAILED
    assert "bundle_structure" in res_zero.evidence["failed_sub_checks"]

    # Valid bundle with reference routes (from replay/manifest.json) but 0 renders -> FAIL
    no_renders_bundle = tmp_path / "no_renders"
    _write_replay_manifest(no_renders_bundle, exchanges=5, start_url="https://docs.acme.com/")
    res_no_renders = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=no_renders_bundle,
            track="replay",
            reference_renders=[],
            replay_misses=[],
            total_api_requests=10,
        )
    )
    assert res_no_renders.status is CheckStatus.FAILED
    assert "render_errors" in res_no_renders.evidence["failed_sub_checks"]
    assert res_no_renders.evidence["sub_checks"]["render_errors"]["error"] == (
        "no_reference_renders_collected"
    )


def test_clone_integrity_fails_structural_fidelity_when_blueprint_reference_unevaluated(
    tmp_path: Path,
) -> None:
    # 1. Blueprint has reference/state_0.png, but render carries no structural data -> FAIL
    bundle = tmp_path / "bundle_ref_png"
    _write_replay_manifest(bundle, exchanges=5)
    bp_dir = tmp_path / "blueprint_png"
    (bp_dir / "reference").mkdir(parents=True)
    (bp_dir / "reference" / "state_0.png").write_bytes(
        _make_png(16, 16, lambda x, _y: x * 16)
    )
    res_png = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            blueprint_root=bp_dir,
            track="replay",
            reference_renders=[
                {
                    "url": "https://docs.acme.com/",
                    "console_errors": [],
                    "page_errors": [],
                    "csp_violations": [],
                }
            ],
            replay_misses=[],
            total_api_requests=10,
        )
    )
    assert res_png.status is CheckStatus.FAILED
    assert "structural_fidelity" in res_png.evidence["failed_sub_checks"]
    assert (
        res_png.evidence["sub_checks"]["structural_fidelity"]["detail"]
        == "reference_data_unevaluated"
    )

    # 2. Blueprint has blueprint.json with captured states, 0 routes evaluated -> FAIL
    bp_states = tmp_path / "blueprint_states"
    bp_states.mkdir()
    (bp_states / "blueprint.json").write_text(
        json.dumps(
            {
                "target_url": "https://docs.acme.com/",
                "states": [{"url": "https://docs.acme.com/"}],
            }
        ),
        encoding="utf-8",
    )
    res_states = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            blueprint_root=bp_states,
            track="replay",
            reference_renders=[
                {
                    "url": "https://docs.acme.com/",
                    "console_errors": [],
                    "page_errors": [],
                    "csp_violations": [],
                }
            ],
            replay_misses=[],
            total_api_requests=10,
        )
    )
    assert res_states.status is CheckStatus.FAILED
    assert "structural_fidelity" in res_states.evidence["failed_sub_checks"]


def test_certify_surface_website_source_missing_url_gym_metadata_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2: SourceKind.WEBSITE with dropped/missing url_gym metadata MUST fail closed, never certify 4/4."""
    authoring = tmp_path / "authoring"
    (authoring / "generic-harness").mkdir(parents=True)
    bundle = tmp_path / "bundle"
    _write_replay_manifest(bundle, exchanges=5)
    work = tmp_path / "work"
    work.mkdir()

    world = _FakeWorld(tmp_path / "downloads")
    scenario = _make_scenario()

    class _Provider:
        async def reset(self, _runtime: Any, **_kwargs: Any) -> None:
            await world.reset()

    class _Factory:
        async def create(self, _runtime: Any, **_kwargs: Any) -> Any:
            return world

    contract = AgentContract.model_validate(
        {
            "agent": "docs_agent",
            "one_liner": "Navigates Acme docs.",
            "modality": "chat",
            "environment_needs": ["browser"],
            "real_use_cases": ["Look up docs"],
            "hard_constraints": ["Stay on site"],
            "system_prompt_excerpt": "You browse Acme docs.",
        }
    )
    runtime = SimpleNamespace(world_index=0, endpoints={})
    manifest = SimpleNamespace(name="acme-docs", metadata={"environment_needs": ["browser"]})

    import fi.alk.harness.scenario_tools as st_mod

    monkeypatch.setattr(st_mod, "load_scenarios", lambda _path: [scenario])

    for kind_value in (SourceKind.WEBSITE, "website"):
        job_missing_meta = SimpleNamespace(
            source=SimpleNamespace(kind=kind_value),
            metadata={},
        )
        eligible, blocked_reason, problems = asyncio.run(
            _certify_surface(
                job=job_missing_meta,
                authoring=authoring,
                bundle=bundle,
                manifest=manifest,
                contract=contract,
                provider=_Provider(),
                runtime=runtime,
                factory=_Factory(),
                work=work,
                seed=0,
            )
        )
        assert eligible is False
        assert blocked_reason == "cua_certification_failed"
        assert len(problems) == 1
        assert problems[0].code == "cua_certification_failed:clone_integrity"
        assert "missing_url_gym_metadata" in problems[0].detail

        cert_doc = json.loads(
            (authoring / "generic-harness" / "cua-certification.json").read_text(
                encoding="utf-8"
            )
        )
        assert cert_doc["certified"] is False
        assert cert_doc["total_checks"] == 5
        assert cert_doc["passed_count"] == 0
        assert cert_doc["checks"][0]["name"] == "clone_integrity"
        assert cert_doc["checks"][0]["status"] == "failed"
        assert "missing_url_gym_metadata" in cert_doc["checks"][0]["detail"]
        for std in cert_doc["checks"][1:]:
            assert std["status"] == "not_run"
            assert std["detail"] == "pre_check_failed"


def test_certify_surface_resolves_blueprint_and_vault_secrets_for_website_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2: Blueprint lookup checks all standard paths and secret resolver feeds assert_sealed_artifact_clean."""
    # 1. Blueprint path resolution priority across all 4 locations
    authoring = tmp_path / "output"
    work_bundle_parent = tmp_path / "work"
    bundle = work_bundle_parent / "bundle"
    bundle.mkdir(parents=True)

    # (a) <output>/generic-harness/blueprint
    gh_bp = authoring / "generic-harness" / "blueprint"
    gh_bp.mkdir(parents=True)
    assert _resolve_url_gym_blueprint_root(authoring, bundle, {}) == gh_bp

    # (b) <output>/blueprint
    out_bp = authoring / "blueprint"
    out_bp.mkdir(parents=True)
    (out_bp / "blueprint.json").write_text("{}", encoding="utf-8")
    assert _resolve_url_gym_blueprint_root(authoring, bundle, {}) == out_bp

    # (c) <bundle_root>/../blueprint
    sibling_bp = work_bundle_parent / "blueprint"
    sibling_bp.mkdir(parents=True)
    (sibling_bp / "blueprint.json").write_text("{}", encoding="utf-8")
    assert _resolve_url_gym_blueprint_root(authoring, bundle, {}) == sibling_bp

    # (d) explicit url_gym_meta["blueprint_root"]
    explicit_bp = tmp_path / "explicit_bp"
    explicit_bp.mkdir()
    (explicit_bp / "blueprint.json").write_text("{}", encoding="utf-8")
    assert (
        _resolve_url_gym_blueprint_root(
            authoring, bundle, {"blueprint_root": str(explicit_bp)}
        )
        == explicit_bp
    )

    # 2. Secret resolution from resolved_secrets / secrets_path / job.secret_resolver (never raw in job.json)
    login_secret = "VaultLoginPass#8842"
    provider_secret = "SteelBrowserKey#9910"
    login_json = json.dumps(
        {
            "username": "qa_bot_user",
            "password": login_secret,
            "cookies": [{"name": "sid", "value": "CookieSessSecret77"}],
        }
    )
    job = SimpleNamespace(
        source=SimpleNamespace(
            kind=SourceKind.WEBSITE,
            website=SimpleNamespace(auth_secret_alias="SITE_LOGIN"),
        ),
        agent=SimpleNamespace(
            secret_refs={
                "SITE_LOGIN": SecretRef(
                    manager="platform-vault",
                    key="vault/site-login",
                    purpose="target_site_login",
                ),
                "STEEL_API_KEY": SecretRef(
                    manager="platform-config",
                    key="config/steel-key",
                    purpose="browser_provider",
                ),
            }
        ),
        metadata={
            "url_gym": {
                "track": "replay",
            }
        },
    )
    resolved = _resolve_url_gym_secret_values(
        job,
        resolved_secrets={"SITE_LOGIN": login_json, "STEEL_API_KEY": provider_secret},
    )
    assert login_secret in resolved
    assert "CookieSessSecret77" in resolved
    assert provider_secret in resolved

    # End-to-end _certify_surface catches leaked TARGET_SITE_LOGIN secret via resolved_secrets
    _write_replay_manifest(bundle, exchanges=5)
    (bundle / "site").mkdir(parents=True, exist_ok=True)
    (bundle / "site" / "leaked.js").write_text(
        f"const pw = '{login_secret}';", encoding="utf-8"
    )
    (authoring / "generic-harness").mkdir(parents=True, exist_ok=True)
    world = _FakeWorld(tmp_path / "downloads_sec")
    scenario = _make_scenario()

    class _Provider:
        async def reset(self, _runtime: Any, **_kwargs: Any) -> None:
            await world.reset()

    class _Factory:
        async def create(self, _runtime: Any, **_kwargs: Any) -> Any:
            return world

    contract = AgentContract.model_validate(
        {
            "agent": "docs_agent",
            "one_liner": "Navigates Acme docs.",
            "modality": "chat",
            "environment_needs": ["browser"],
            "real_use_cases": ["Look up docs"],
            "hard_constraints": ["Stay on site"],
            "system_prompt_excerpt": "You browse Acme docs.",
        }
    )
    runtime = SimpleNamespace(world_index=0, endpoints={})
    manifest = SimpleNamespace(name="acme-docs", metadata={"environment_needs": ["browser"]})

    import fi.alk.harness.scenario_tools as st_mod

    monkeypatch.setattr(st_mod, "load_scenarios", lambda _path: [scenario])

    eligible, blocked_reason, problems = asyncio.run(
        _certify_surface(
            job=job,
            authoring=authoring,
            bundle=bundle,
            manifest=manifest,
            contract=contract,
            provider=_Provider(),
            runtime=runtime,
            factory=_Factory(),
            work=tmp_path / "work_sec",
            seed=0,
            resolved_secrets={
                "SITE_LOGIN": login_json,
                "STEEL_API_KEY": provider_secret,
            },
        )
    )
    assert eligible is False
    assert blocked_reason == "cua_certification_failed"
    assert problems[0].code == "cua_certification_failed:clone_integrity"
    assert "url_gym_secret_leak" in problems[0].detail
    assert login_secret not in problems[0].detail


def test_clone_integrity_reads_real_browser_session_snapshot_keys_and_csp_console_errors(
    tmp_path: Path,
) -> None:
    """P1-10: Reads BrowserSession.snapshot() keys (a11y_tree, console_errors with CSP violations)."""
    bundle = tmp_path / "bundle_snap"
    _write_replay_manifest(bundle, exchanges=5, start_url="https://docs.acme.com/")
    bp_dir = tmp_path / "bp_snap"
    bp_dir.mkdir()
    (bp_dir / "ref_ax.json").write_text(
        json.dumps(_sample_ax_landmarks()), encoding="utf-8"
    )
    (bp_dir / "blueprint.json").write_text(
        json.dumps(
            {
                "target_url": "https://docs.acme.com/",
                "states": [
                    {
                        "url": "https://docs.acme.com/",
                        "ax_tree_ref": "ref_ax.json",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    class _RealShapeBrowser:
        def __init__(self, *, a11y_tree: list[dict[str, Any]], console_errors: list[str]) -> None:
            self._a11y_tree = a11y_tree
            self._console_errors = console_errors

        def navigate(self, _url: str) -> None:
            return None

        def snapshot(self) -> dict[str, Any]:
            # Exact BrowserSession.snapshot() keys from browser_door.py:5778-5809
            return {
                "url": "https://docs.acme.com/",
                "a11y_tree": list(self._a11y_tree),
                "console_errors": list(self._console_errors),
                "network_events": [
                    {
                        "url": "https://docs.acme.com/api/docs",
                        "status": 200,
                        "method": "GET",
                        "resource_type": "Fetch",
                    }
                ],
                "refusal_counts": {},
            }

    # 1. CSP violation emitted in console_errors AND low a11y_tree recall are BOTH caught!
    bad_browser = _RealShapeBrowser(
        a11y_tree=_sample_ax_landmarks()[:1],
        console_errors=[
            "Refused to load the script 'https://cdn.evil.com/x.js' because it violates the following Content Security Policy directive: \"script-src 'self'\""
        ],
    )
    res_bad = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            blueprint_root=bp_dir,
            track="replay",
            executor=SimpleNamespace(browser=bad_browser),
            replay_misses=[],
        )
    )
    assert res_bad.status is CheckStatus.FAILED
    assert "render_errors" in res_bad.evidence["failed_sub_checks"]
    assert "structural_fidelity" in res_bad.evidence["failed_sub_checks"]
    assert res_bad.evidence["sub_checks"]["render_errors"]["csp_violations"] == 1
    assert (
        res_bad.evidence["sub_checks"]["structural_fidelity"]["per_route"][0][
            "ax_landmark_recall"
        ]
        == pytest.approx(0.2)
    )

    # 2. Clean a11y_tree and 0 console_errors -> PASS using real snapshot keys!
    good_browser = _RealShapeBrowser(
        a11y_tree=_sample_ax_landmarks(),
        console_errors=[],
    )
    res_good = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            blueprint_root=bp_dir,
            track="replay",
            executor=SimpleNamespace(browser=good_browser),
            replay_misses=[],
        )
    )
    assert res_good.status is CheckStatus.PASSED, res_good.to_dict()
    assert res_good.evidence["sub_checks"]["structural_fidelity"]["routes_evaluated"] == 1
    assert (
        res_good.evidence["sub_checks"]["structural_fidelity"]["per_route"][0][
            "ax_landmark_recall"
        ]
        == pytest.approx(1.0)
    )


def test_clone_integrity_api_miss_rate_uses_runtime_requests_never_blueprint_exchanges(
    tmp_path: Path,
) -> None:
    """P1-10: 9 misses with 500 captured manifest exchanges MUST FAIL (never 9/500 = 1.8% pass)."""
    bundle = tmp_path / "bundle_500_ex"
    _write_replay_manifest(bundle, exchanges=500, start_url="https://docs.acme.com/")
    nine_misses = [{"kind": "replay_miss", "path": f"/api/item/{i}"} for i in range(9)]

    # Case 1: total_api_requests is None and renders have no api_requests -> fail closed (miss_rate=1.0)
    res_none = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=nine_misses,
            total_api_requests=None,
        )
    )
    assert res_none.status is CheckStatus.FAILED
    assert "api_miss_rate" in res_none.evidence["failed_sub_checks"]
    miss_sub_none = res_none.evidence["sub_checks"]["api_miss_rate"]
    assert miss_sub_none["miss_rate"] == pytest.approx(1.0)
    assert miss_sub_none["total_api_requests"] == 0

    # Case 2: renders report 10 actual runtime API requests -> 9/10 = 0.9 -> FAIL
    res_runtime = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            reference_renders=[
                {**_clean_render("https://docs.acme.com/"), "api_requests": 10}
            ],
            replay_misses=nine_misses,
            total_api_requests=None,
        )
    )
    assert res_runtime.status is CheckStatus.FAILED
    assert "api_miss_rate" in res_runtime.evidence["failed_sub_checks"]
    miss_sub_rt = res_runtime.evidence["sub_checks"]["api_miss_rate"]
    assert miss_sub_rt["total_api_requests"] == 10
    assert miss_sub_rt["miss_rate"] == pytest.approx(0.9)


def test_clone_integrity_fails_closed_on_egress_and_miss_log_read_errors(
    tmp_path: Path,
) -> None:
    """P1-10: Exceptions reading egress logs, DB state, or replay miss tables MUST fail closed."""
    bundle = tmp_path / "bundle_read_err"
    _write_replay_manifest(bundle, exchanges=5, start_url="https://docs.acme.com/")

    def _boom() -> Any:
        raise RuntimeError("sqlite database locked")

    broken_proxy = SimpleNamespace(blocked_requests=_boom)
    broken_world = SimpleNamespace(
        events=_boom,
        browser_state=_boom,
        state=_boom,
        egress_proxy=broken_proxy,
    )
    res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            world=broken_world,
            reference_renders=[_clean_render("https://docs.acme.com/")],
            total_api_requests=50,
        )
    )
    assert res.status is CheckStatus.FAILED
    assert "zero_egress" in res.evidence["failed_sub_checks"]
    assert "api_miss_rate" in res.evidence["failed_sub_checks"]
    assert res.evidence["sub_checks"]["zero_egress"]["passed"] is False
    assert len(res.evidence["sub_checks"]["zero_egress"]["read_errors"]) == 4
    assert res.evidence["sub_checks"]["api_miss_rate"]["passed"] is False
    assert len(res.evidence["sub_checks"]["api_miss_rate"]["read_errors"]) == 1


# ---------------------------------------------------------------------------
# Wave 4 Round-2 Opus audit regression tests (N-P1-2, N-P1-3, N-P1-4, N-P1-7)
# ---------------------------------------------------------------------------


def test_clone_integrity_passes_with_sealed_generated_tool_server_layout(
    tmp_path: Path,
) -> None:
    """N-P1-2: Sealed Bundle V2 layout under generated/tool-server/ MUST pass clone_integrity."""
    # 1. Replay track under generated/tool-server/replay/manifest.json
    sealed_replay = tmp_path / "sealed_replay"
    tool_server = sealed_replay / "generated" / "tool-server"
    _write_replay_manifest(tool_server, exchanges=8, start_url="https://docs.acme.com/")
    res_replay = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=sealed_replay,
            track="replay",
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=[],
            total_api_requests=25,
        )
    )
    assert res_replay.status is CheckStatus.PASSED, res_replay.to_dict()
    assert (
        res_replay.evidence["sub_checks"]["bundle_structure"]["manifest_path"]
        == "generated/tool-server/replay/manifest.json"
    )

    # 2. Hybrid track under generated/tool-server/{replay/manifest.json,tools.json}
    sealed_hybrid = tmp_path / "sealed_hybrid"
    hybrid_ts = sealed_hybrid / "generated" / "tool-server"
    _write_tools_json(hybrid_ts, ["add_to_cart"])
    _write_replay_manifest(
        hybrid_ts,
        exchanges=6,
        start_url="https://shop.acme.com/",
        write_overlay=[
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/cart",
                "tool": "add_to_cart",
                "args": {},
                "response": "tool_result",
            }
        ],
    )
    res_hybrid = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=sealed_hybrid,
            track="hybrid",
            reference_renders=[_clean_render("https://shop.acme.com/")],
            replay_misses=[],
            total_api_requests=25,
        )
    )
    assert res_hybrid.status is CheckStatus.PASSED, res_hybrid.to_dict()
    assert res_hybrid.evidence["sub_checks"]["route_aliases_and_overlay"]["alias_count"] == 1

    # 3. Clone track under generated/tool-server/site/index.html
    sealed_clone = tmp_path / "sealed_clone"
    clone_ts = sealed_clone / "generated" / "tool-server"
    _write_clone_site(clone_ts)
    res_clone = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=sealed_clone,
            track="clone",
            reference_renders=[_clean_render("https://app.acme.test/")],
        )
    )
    assert res_clone.status is CheckStatus.PASSED, res_clone.to_dict()
    assert (
        res_clone.evidence["sub_checks"]["bundle_structure"]["site_index"]
        == "generated/tool-server/site/index.html"
    )


def test_clone_integrity_live_render_matching_screenshot_and_ax_tree_passes_structural_fidelity(
    tmp_path: Path,
) -> None:
    """N-P1-3: Live render with matching screenshot + AX tree passes structural_fidelity (dHash <= 18, NOT 64)."""
    bundle = tmp_path / "sealed_live_struct"
    ts_dir = bundle / "generated" / "tool-server"
    _write_replay_manifest(ts_dir, exchanges=5, start_url="https://docs.acme.com/")

    ref_png = _make_png(36, 16, lambda x, y: (x * 7 + y * 13) % 256)
    bp_dir = ts_dir / "blueprint"
    (bp_dir / "reference").mkdir(parents=True)
    (bp_dir / "ax_trees").mkdir(parents=True)
    (bp_dir / "reference" / "state_0.png").write_bytes(ref_png)
    (bp_dir / "ax_trees" / "state_0.json").write_text(
        json.dumps(_sample_ax_landmarks()), encoding="utf-8"
    )
    (bp_dir / "blueprint.json").write_text(
        json.dumps(
            {
                "target_url": "https://docs.acme.com/",
                "states": [
                    {
                        "id": 0,
                        "url": "https://docs.acme.com/",
                        "path_template": "/",
                        "screenshot_ref": "reference/state_0.png",
                        "ax_tree_ref": "ax_trees/state_0.json",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    class _LiveMatchingBrowser:
        def navigate(self, _url: str) -> None:
            return None

        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "https://docs.acme.com/",
                "a11y_tree": list(_sample_ax_landmarks()),
                "console_errors": [],
                "page_errors": [],
                "csp_violations": [],
                "network_events": [
                    {
                        "url": "https://docs.acme.com/api/docs",
                        "status": 200,
                        "method": "GET",
                        "resource_type": "Fetch",
                    }
                ],
                "refusal_counts": {},
            }

        def screenshot(self) -> bytes:
            return ref_png

    # Verify _resolve_url_gym_blueprint_root also discovers generated/tool-server/blueprint and url-gym-capture
    authoring_out = tmp_path / "authoring_out"
    authoring_out.mkdir()
    assert _resolve_url_gym_blueprint_root(authoring_out, bundle, {}) == bp_dir

    capture_only = tmp_path / "authoring_capture_only"
    capture_dir = capture_only / "url-gym-capture"
    capture_dir.mkdir(parents=True)
    (capture_dir / "blueprint.json").write_text("{}", encoding="utf-8")
    empty_bundle = tmp_path / "empty_bundle_for_bp"
    empty_bundle.mkdir()
    assert _resolve_url_gym_blueprint_root(capture_only, empty_bundle, {}) == capture_dir

    res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            executor=SimpleNamespace(browser=_LiveMatchingBrowser()),
            replay_misses=[],
        )
    )
    assert res.status is CheckStatus.PASSED, res.to_dict()
    struct_sub = res.evidence["sub_checks"]["structural_fidelity"]
    assert struct_sub["passed"] is True
    assert struct_sub["routes_evaluated"] == 1
    assert struct_sub["per_route"][0]["dhash_distance"] == 0
    assert struct_sub["per_route"][0]["ax_landmark_recall"] == pytest.approx(1.0)


def test_clone_integrity_ignores_spoofed_metadata_renders_and_total_api_requests(
    tmp_path: Path,
) -> None:
    """N-P1-4: Self-reported metadata.reference_renders and metadata.total_api_requests MUST be ignored."""
    bundle = tmp_path / "spoof_bundle"
    _write_replay_manifest(bundle, exchanges=5, start_url="https://docs.acme.com/")

    # 1. Spoofing reference_renders in metadata with no real browser/programmatic renders MUST FAIL
    res_spoof_render = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            metadata={
                "reference_renders": [_clean_render("https://docs.acme.com/")],
                "total_api_requests": 10**9,
                "replay_misses": [],
                "egress_blocked_rows": [],
            },
        )
    )
    assert res_spoof_render.status is CheckStatus.FAILED
    assert "render_errors" in res_spoof_render.evidence["failed_sub_checks"]
    assert (
        res_spoof_render.evidence["sub_checks"]["render_errors"]["error"]
        == "no_reference_renders_collected"
    )

    # 2. Spoofing total_api_requests=10**9 in metadata cannot hide 9 real replay misses
    nine_misses = [{"kind": "replay_miss", "path": f"/api/item/{i}"} for i in range(9)]
    res_spoof_denom = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            track="replay",
            reference_renders=[_clean_render("https://docs.acme.com/")],
            replay_misses=nine_misses,
            total_api_requests=None,
            metadata={"total_api_requests": 10**9},
        )
    )
    assert res_spoof_denom.status is CheckStatus.FAILED
    assert "api_miss_rate" in res_spoof_denom.evidence["failed_sub_checks"]
    assert res_spoof_denom.evidence["sub_checks"]["api_miss_rate"]["total_api_requests"] == 0
    assert res_spoof_denom.evidence["sub_checks"]["api_miss_rate"]["miss_rate"] == pytest.approx(1.0)

    # 3. Also verify _coerce_context dict input ignores metadata.reference_renders
    res_dict_spoof = check_clone_integrity(
        {
            "bundle_root": bundle,
            "track": "replay",
            "metadata": {
                "reference_renders": [_clean_render("https://docs.acme.com/")],
                "total_api_requests": 10**9,
            },
        }
    )
    assert res_dict_spoof.status is CheckStatus.FAILED
    assert "render_errors" in res_dict_spoof.evidence["failed_sub_checks"]


def test_resolve_url_gym_secret_values_aligns_usernames_with_ssot() -> None:
    """N-P1-7: Generic usernames like 'admin' are excluded; non-generic usernames >= 4 chars like 'rhada77' are included."""
    job = SimpleNamespace(
        source=SimpleNamespace(
            kind=SourceKind.WEBSITE,
            website=SimpleNamespace(auth_secret_alias="SITE_LOGIN"),
        ),
        agent=SimpleNamespace(
            secret_refs={
                "SITE_LOGIN": SecretRef(
                    manager="platform-vault",
                    key="vault/site-login",
                    purpose="target_site_login",
                ),
            }
        ),
        metadata={},
    )
    generic_creds = json.dumps({"username": "admin", "password": "VerySecretPassword1!"})
    res_generic = _resolve_url_gym_secret_values(
        job, resolved_secrets={"SITE_LOGIN": generic_creds}
    )
    assert "VerySecretPassword1!" in res_generic
    assert "admin" not in res_generic

    short_user_creds = json.dumps({"username": "rhada77", "password": "VerySecretPassword2!"})
    res_short_user = _resolve_url_gym_secret_values(
        job, resolved_secrets={"SITE_LOGIN": short_user_creds}
    )
    assert "VerySecretPassword2!" in res_short_user
    assert "rhada77" in res_short_user


def test_clone_integrity_prefers_full_cdp_ax_tree_over_truncated_snapshot(
    tmp_path: Path,
) -> None:
    """Real pages with >100 AX nodes must compare full Accessibility.getFullAXTree apples-to-apples."""
    bundle = tmp_path / "bundle_full_ax"
    _write_replay_manifest(bundle, exchanges=5, start_url="https://docs.acme.com/")
    bp_dir = tmp_path / "bp_full_ax"
    (bp_dir / "ax").mkdir(parents=True)

    full_nodes = [
        {"role": {"value": "link"}, "name": {"value": f"Lang {i}"}}
        for i in range(120)
    ]
    full_nodes.append(
        {"ignored": True, "role": {"value": "link"}, "name": {"value": "Hidden"}}
    )
    full_ax = {"nodes": full_nodes}
    (bp_dir / "ax" / "state_0.json").write_text(json.dumps(full_ax), encoding="utf-8")
    (bp_dir / "blueprint.json").write_text(
        json.dumps(
            {
                "target_url": "https://docs.acme.com/",
                "states": [
                    {
                        "id": 0,
                        "url": "https://docs.acme.com/",
                        "ax_tree_ref": "ax/state_0.json",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    class _CdpFullAxBrowser:
        def navigate(self, _url: str) -> None:
            return None

        def cdp_call(
            self, method: str, params: dict[str, Any], *, internal: bool = False, timeout: float = 5.0
        ) -> dict[str, Any]:
            assert method == "Accessibility.getFullAXTree"
            assert internal is True
            return full_ax

        def snapshot(self) -> dict[str, Any]:
            # Simulates BrowserSession.snapshot()'s capped a11y_tree (only 8 nodes)
            return {
                "url": "https://docs.acme.com/",
                "a11y_tree": [{"role": "link", "name": f"Lang {i}"} for i in range(8)],
                "console_errors": [],
                "network_events": [],
                "refusal_counts": {},
            }

    res = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle,
            blueprint_root=bp_dir,
            track="replay",
            executor=SimpleNamespace(browser=_CdpFullAxBrowser()),
            replay_misses=[],
        )
    )
    assert res.status is CheckStatus.PASSED, res.to_dict()
    assert (
        res.evidence["sub_checks"]["structural_fidelity"]["per_route"][0][
            "ax_landmark_recall"
        ]
        == pytest.approx(1.0)
    )
