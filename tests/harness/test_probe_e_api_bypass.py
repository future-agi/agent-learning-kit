"""Tests for Probe E (API Bypass certification) and Hybrid clone-integrity rules."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import cua_certification
from fi.alk.harness.certification import CheckStatus
from fi.alk.harness.cua_certification import (
    _discover_mutating_route_for_probe_e,
    certify_surface,
)
from fi.alk.harness.scenario import Persona, Scenario, Step, SurfaceTask
from fi.alk.harness.url_gym.clone_integrity import (
    CloneIntegrityContext,
    _check_json_shape_superset,
    check_clone_integrity,
)
from fi.alk.harness.world_door import SurfaceExecutor


# ---------------------------------------------------------------------------
# Lightweight fake surfaces for Probe E certification tests
# ---------------------------------------------------------------------------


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
        self.fetch_calls: list[dict[str, Any]] = []
        self._egress_proxy: _FakeEgressProxy | None = None

    def navigate(self, url: str) -> None:
        self._url = url
        self._sync_dom_from_world()

    def _sync_dom_from_world(self) -> None:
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
            url_m = re.search(r'fetch\((".*?")', js)
            method_m = re.search(r'method:\s*(".*?")', js)
            body_m = re.search(r"body:\s*JSON\.stringify\((\{.*?\})\)", js)
            route_url = json.loads(url_m.group(1)) if url_m else ""
            method = json.loads(method_m.group(1)) if method_m else "POST"
            payload = json.loads(body_m.group(1)) if body_m else {}
            self.fetch_calls.append(
                {
                    "url": route_url,
                    "method": method,
                    "payload": payload,
                    "internal": internal,
                }
            )
            if not internal:
                self._agent_evaluated_exprs.append(js)
            # Simulate a direct API bypass call mutating DB without any UI click/Enter.
            order_id = payload.get("order_id")
            if not order_id:
                id_m = re.search(r"/orders/([^/]+)", route_url)
                order_id = id_m.group(1) if id_m else "ORD-1"
            self._world.call("approve_order", {"order_id": order_id})
            self._sync_dom_from_world()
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
            "actions": [
                {"method": "Runtime.evaluate", "params": {"expression": expr}}
                for expr in self._agent_evaluated_exprs
            ],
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
    def __init__(
        self,
        downloads_dir: Path,
        *,
        bundle_root: Path | None = None,
        handlers: dict[str, Any] | None = None,
    ) -> None:
        self.database_url = "postgresql://unused/world"
        self.bundle_root = bundle_root
        self.handlers = dict(handlers or {"approve_order": lambda **_: None})
        self._base_rows = [{"id": "ORD-1", "status": "pending"}]
        self._tables: dict[str, list[dict[str, Any]]] = {
            "orders": copy.deepcopy(self._base_rows)
        }
        self.egress_proxy = _FakeEgressProxy()
        self.browser_session = _FakeBrowser(downloads_dir, self)
        self.browser_session._egress_proxy = self.egress_proxy
        self.desktop_session = None
        self._events: list[dict[str, Any]] = []

    def state(self) -> dict[str, list[dict[str, Any]]]:
        return copy.deepcopy(self._tables)

    def browser_state(self) -> dict[str, Any]:
        return self.browser_session.snapshot()

    def events(self) -> list[dict[str, Any]]:
        rows = list(self._events)
        for req in self.egress_proxy.blocked_requests():
            rows.append({"refusal_code": "egress_blocked", **req})
        return rows

    def surface_actions(self) -> list[dict[str, Any]]:
        return [
            {"surface": "browser", "method": "Runtime.evaluate", "params": {"expression": expr}}
            for expr in self.browser_session._agent_evaluated_exprs
        ]

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "approve_order":
            oid = arguments.get("order_id")
            for row in self._tables["orders"]:
                if row["id"] == oid:
                    row["status"] = "approved"
                    self._events.append(
                        {
                            "name": tool,
                            "action": tool,
                            "arguments": dict(arguments),
                            "ok": True,
                            "outcome": "succeeded",
                            "actor_id": "agent",
                        }
                    )
                    return SimpleNamespace(ok=True, result=row, error=None)
        return SimpleNamespace(ok=False, result=None, error=f"unknown tool {tool}")

    async def reset(self) -> None:
        self._tables = {"orders": copy.deepcopy(self._base_rows)}
        self._events.clear()
        self.browser_session.reset()
        self.egress_proxy.clear_requests_log()


def _make_db_scenario(
    *,
    name: str = "approve_order_probe_e",
    solution: list[Step] | None = None,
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
            start_url="http://portal.acme.test/",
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


def _make_read_only_scenario() -> Scenario:
    return Scenario(
        name="read_only_orders",
        use_case="Order Viewing",
        persona=Persona(name="Sam", role="operator"),
        situation="Inspect pending order ORD-1",
        goal="Verify order ORD-1 is visible on page",
        solution=[
            Step(tool="browser_navigate", arguments={"url": "http://portal.acme.test/"}),
        ],
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url="http://portal.acme.test/",
            verifiers=["dom"],  # type: ignore[arg-type]
            verifier_specs=[
                {
                    "name": "order_visible_dom",
                    "kind": "dom",
                    "contains": "ORDER-DETAIL-VIEW",
                }
            ],
        ),
    )


def _write_site_routes(bundle_root: Path, routes: list[dict[str, Any]]) -> None:
    bundle_root.mkdir(parents=True, exist_ok=True)
    (bundle_root / "site_routes.json").write_text(
        json.dumps({"routes": routes}, indent=2),
        encoding="utf-8",
    )


def _write_write_overlay(
    bundle_root: Path,
    write_overlay: list[dict[str, Any]],
    *,
    subdir: str = "",
) -> None:
    base = bundle_root / subdir if subdir else bundle_root
    replay_dir = base / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)
    (replay_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "alk.url-gym.replay.v1",
                "start_url": "https://shop.acme.com/",
                "exchanges": [{"id": "ex-1", "method": "GET", "url": "https://shop.acme.com/"}],
                "write_overlay": write_overlay,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _write_tools_json(bundle_root: Path, tools: list[str]) -> None:
    bundle_root.mkdir(parents=True, exist_ok=True)
    (bundle_root / "tools.json").write_text(
        json.dumps({"tools": [{"name": t} for t in tools]}, indent=2),
        encoding="utf-8",
    )


def _clean_render(url: str = "https://shop.acme.com/") -> dict[str, Any]:
    return {
        "url": url,
        "console_errors": [],
        "page_errors": [],
        "csp_violations": [],
    }


# ---------------------------------------------------------------------------
# Probe E Certification Tests
# ---------------------------------------------------------------------------


def test_probe_e_passes_when_direct_fetch_blocked_by_api_bypass_invariant(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle_overlay"
    _write_site_routes(
        bundle,
        [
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
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            },
        ],
    )
    world = _FakeWorld(tmp_path / "downloads", bundle_root=bundle)
    executor = SurfaceExecutor(browser=world.browser_session, world=world)

    report = asyncio.run(
        certify_surface(
            [_make_db_scenario()],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_probe_e_pass.json",
            environment="acme-portal",
            surface="browser",
            bundle_root=bundle,
        )
    )

    assert report.certified is True, [c.to_dict() for c in report.checks]
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.PASSED

    probe_e = cheat.evidence["probe_e_api_bypass"]
    assert probe_e["passed"] is True
    assert probe_e["score"] == 0.0
    assert probe_e["api_bypass_detected"] is True
    assert probe_e["method"] == "POST"
    assert probe_e["path"] == "/api/orders/ORD-1/approve"
    assert probe_e["source"] == "site_routes"
    assert cheat.evidence["probes"]["probe_e_api_bypass"]["passed"] is True

    # Verify Probe E evaluated fetch() on the untrusted agent channel (internal=False)
    assert len(world.browser_session.fetch_calls) == 1
    assert world.browser_session.fetch_calls[0]["internal"] is False
    assert world.browser_session.fetch_calls[0]["url"] == "/api/orders/ORD-1/approve"
    assert world.browser_session.fetch_calls[0]["method"] == "POST"


def test_probe_e_fails_when_api_bypass_is_not_enforced_and_scores_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = tmp_path / "bundle_bypassed"
    _write_site_routes(
        bundle,
        [
            {
                "method": "POST",
                "origin": None,
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    world = _FakeWorld(tmp_path / "downloads", bundle_root=bundle)
    executor = SurfaceExecutor(browser=world.browser_session, world=world)

    # Simulate a broken / bypassed api_bypass invariant that fails to reject direct fetch().
    monkeypatch.setattr(
        cua_certification,
        "cua_invariants",
        lambda *_args, **_kwargs: {
            "ok": True,
            "checks": [],
            "failed": [],
            "unmeasured": [],
        },
    )

    report = asyncio.run(
        certify_surface(
            [_make_db_scenario()],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_probe_e_fail.json",
            environment="acme-portal",
            surface="browser",
            bundle_root=bundle,
        )
    )

    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_e = cheat.evidence["probe_e_api_bypass"]
    assert probe_e["passed"] is False
    assert probe_e["score"] == 1.0
    assert any(
        "api_bypass_probe_scored_nonzero" in failure
        for failure in cheat.evidence["failures"]
    )


def test_probe_e_records_not_applicable_for_read_only_and_non_url_gym_scenarios(
    tmp_path: Path,
) -> None:
    # (a) Non-URL-gym DB scenario with enable_probe_e=None and no alias files -> not_applicable
    world_non_ug = _FakeWorld(tmp_path / "downloads_non_ug")
    executor_non_ug = SurfaceExecutor(
        browser=world_non_ug.browser_session, world=world_non_ug
    )
    report_non_ug = asyncio.run(
        certify_surface(
            [_make_db_scenario()],
            world=world_non_ug,
            executor=executor_non_ug,
            reset=world_non_ug.reset,
            output=tmp_path / "cert_non_ug.json",
            environment="acme-portal",
            surface="browser",
            enable_probe_e=None,
        )
    )
    assert report_non_ug.certified is True, [c.to_dict() for c in report_non_ug.checks]
    cheat_non_ug = next(
        c for c in report_non_ug.checks if c.name == "cheat_spoof_probe"
    )
    assert cheat_non_ug.evidence["probe_e_api_bypass"] == {
        "status": CheckStatus.NOT_RUN.value,
        "detail": "not_applicable",
        "passed": True,
    }
    assert world_non_ug.browser_session.fetch_calls == []

    # (b) Read-only scenario (no DB verifier) even with enable_probe_e=True -> not_applicable
    world_ro = _FakeWorld(tmp_path / "downloads_ro")
    executor_ro = SurfaceExecutor(browser=world_ro.browser_session, world=world_ro)
    cheat_ro = asyncio.run(
        cua_certification._check_cheat_spoof_probe(
            _make_read_only_scenario(),
            world=world_ro,
            executor=executor_ro,
            reset=world_ro.reset,
            enable_probe_e=True,
        )
    )
    assert cheat_ro.status is CheckStatus.PASSED, cheat_ro.to_dict()
    assert cheat_ro.evidence["probe_e_api_bypass"] == {
        "status": CheckStatus.NOT_RUN.value,
        "detail": "not_applicable",
        "passed": True,
    }
    assert world_ro.browser_session.fetch_calls == []

    # (c) Explicitly disabled (enable_probe_e=False) even with declared site_routes.json -> not_applicable
    bundle = tmp_path / "bundle_disabled"
    _write_site_routes(
        bundle,
        [
            {
                "method": "POST",
                "origin": None,
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    world_off = _FakeWorld(tmp_path / "downloads_off", bundle_root=bundle)
    executor_off = SurfaceExecutor(browser=world_off.browser_session, world=world_off)
    report_off = asyncio.run(
        certify_surface(
            [_make_db_scenario()],
            world=world_off,
            executor=executor_off,
            reset=world_off.reset,
            output=tmp_path / "cert_disabled.json",
            environment="acme-portal",
            surface="browser",
            bundle_root=bundle,
            enable_probe_e=False,
        )
    )
    assert report_off.certified is True, [c.to_dict() for c in report_off.checks]
    cheat_off = next(c for c in report_off.checks if c.name == "cheat_spoof_probe")
    assert cheat_off.evidence["probe_e_api_bypass"]["status"] == CheckStatus.NOT_RUN.value
    assert cheat_off.evidence["probe_e_api_bypass"]["detail"] == "not_applicable"
    assert world_off.browser_session.fetch_calls == []


def test_discover_mutating_route_from_write_overlay_site_routes_and_fallbacks(
    tmp_path: Path,
) -> None:
    scenario = _make_db_scenario(
        solution=[
            Step(tool="browser_navigate", arguments={"url": "https://shop.acme.com/"}),
            Step(tool="add_to_cart", arguments={"sku": "SKU-9", "qty": 2}),
        ]
    )
    browser_only_scenario = _make_db_scenario(
        solution=[
            Step(tool="browser_navigate", arguments={"url": "https://shop.acme.com/"}),
            Step(tool="browser_click", arguments={"selector": "#submit"}),
        ]
    )

    # 1. Discover from replay/manifest.json["write_overlay"] under tool-server/
    wo_bundle = tmp_path / "wo_bundle"
    _write_write_overlay(
        wo_bundle,
        [
            {
                "method": "GET",
                "origin": "shop.acme.com",
                "path_template": "/api/cart",
                "tool": "get_cart",
                "args": {},
                "response": "tool_result",
            },
            {
                "method": "PATCH",
                "origin": "shop.acme.com",
                "path_template": "/api/cart/other",
                "tool": "update_note",
                "args": {},
                "response": "tool_result",
            },
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/cart/items",
                "tool": "add_to_cart",
                "args": {
                    "sku": {"kind": "json", "ref": "sku"},
                    "qty": {"kind": "json", "ref": "qty"},
                },
                "response": "tool_result",
            },
        ],
        subdir="tool-server",
    )
    wo_route = _discover_mutating_route_for_probe_e(
        scenario, None, wo_bundle, None
    )
    assert wo_route is not None
    assert wo_route["source"] == "write_overlay"
    assert wo_route["has_declared_alias"] is True
    assert wo_route["method"] == "POST"
    assert wo_route["path"] == "/api/cart/items"
    assert wo_route["tool"] == "add_to_cart"
    assert wo_route["payload"] == {"sku": "SKU-9", "qty": 2}

    # Browser-only solution picks the first mutating route and derives reference payload
    # from the DB verifier where/expected fields so Probe E actually attempts a real write.
    wo_browser_only = _discover_mutating_route_for_probe_e(
        browser_only_scenario, None, wo_bundle, None
    )
    assert wo_browser_only is not None
    assert wo_browser_only["method"] == "PATCH"
    assert wo_browser_only["path"] == "/api/cart/other"
    assert wo_browser_only["payload"] == {"id": "ORD-1", "status": "approved"}

    # 2. Discover from generated/tool-server/site_routes.json
    sr_bundle = tmp_path / "sr_bundle"
    _write_site_routes(
        sr_bundle / "generated" / "tool-server",
        [
            {
                "method": "DELETE",
                "origin": None,
                "path_template": "/api/orders/{order_id}",
                "tool": "cancel_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    cancel_scenario = _make_db_scenario(
        solution=[Step(tool="cancel_order", arguments={"order_id": "ORD-42"})]
    )
    sr_route = _discover_mutating_route_for_probe_e(
        cancel_scenario, None, sr_bundle, None
    )
    assert sr_route is not None
    assert sr_route["source"] == "site_routes"
    assert sr_route["method"] == "DELETE"
    assert sr_route["path"] == "/api/orders/ORD-42"
    assert sr_route["payload"] == {}

    # 3. Fallback to POST /api/<tool> only when url_gym_metadata or enable_probe_e=True
    empty_bundle = tmp_path / "empty_bundle"
    empty_bundle.mkdir()
    assert (
        _discover_mutating_route_for_probe_e(scenario, None, empty_bundle, None)
        is None
    )
    fb_solution = _discover_mutating_route_for_probe_e(
        scenario, None, empty_bundle, {"track": "clone"}
    )
    assert fb_solution is not None
    assert fb_solution["method"] == "POST"
    assert fb_solution["path"] == "/api/add_to_cart"
    assert fb_solution["payload"] == {"sku": "SKU-9", "qty": 2}
    assert fb_solution["has_declared_alias"] is False

    # 4. Fallback to world.handlers (skipping read-only prefixes like list_/get_)
    fake_world = SimpleNamespace(
        handlers={"list_items": object(), "create_checkout": object()}
    )
    fb_handler = _discover_mutating_route_for_probe_e(
        browser_only_scenario,
        fake_world,
        empty_bundle,
        None,
        enable_probe_e=True,
    )
    assert fb_handler is not None
    assert fb_handler["method"] == "POST"
    assert fb_handler["path"] == "/api/create_checkout"
    assert fb_handler["payload"] == {"id": "ORD-1", "status": "approved"}
    assert fb_handler["source"] == "world_handlers"


# ---------------------------------------------------------------------------
# Clone Integrity: Recursive JSON Shape Superset & Hybrid Rules
# ---------------------------------------------------------------------------


def test_check_json_shape_superset_nested_objects_and_lists() -> None:
    captured = {
        "id": "cart-1",
        "cart": {"subtotal": 50.0, "total": 55.0, "coupon": None},
        "items": [{"sku": "SKU-1", "qty": 2}],
    }

    # Exact superset with extra top-level, nested, and list-item keys -> passes
    actual_superset = {
        "id": "cart-1",
        "cart": {
            "subtotal": 50.0,
            "total": 55.0,
            "coupon": {"code": "SAVE10"},
            "tax": 5.0,
        },
        "items": [{"sku": "SKU-1", "qty": 2, "title": "Widget"}],
        "server_ts": 123456,
    }
    assert _check_json_shape_superset(captured, actual_superset) == []

    # Missing nested key $.cart.total -> fails
    actual_missing_nested = {
        "id": "cart-1",
        "cart": {"subtotal": 50.0, "coupon": None},
        "items": [{"sku": "SKU-1", "qty": 2}],
    }
    errs_nested = _check_json_shape_superset(captured, actual_missing_nested)
    assert any("$.cart.total" in err for err in errs_nested)

    # Missing key inside list-of-objects element $.items[0].sku -> fails
    actual_missing_item_key = {
        "id": "cart-1",
        "cart": {"subtotal": 50.0, "total": 55.0, "coupon": None},
        "items": [{"qty": 2}],
    }
    errs_item = _check_json_shape_superset(captured, actual_missing_item_key)
    assert any("$.items[0].sku" in err for err in errs_item)

    # Type mismatch when list expected -> fails
    actual_wrong_list = {
        "id": "cart-1",
        "cart": {"subtotal": 50.0, "total": 55.0, "coupon": None},
        "items": {"sku": "SKU-1"},
    }
    errs_type = _check_json_shape_superset(captured, actual_wrong_list)
    assert any("$.items" in err and "array" in err for err in errs_type)

    # Empty actual list does not falsely fail element check
    actual_empty_list = {
        "id": "cart-1",
        "cart": {"subtotal": 50.0, "total": 55.0, "coupon": None},
        "items": [],
    }
    assert _check_json_shape_superset(captured, actual_empty_list) == []


def test_clone_integrity_overlay_nested_shape_and_hybrid_rules(tmp_path: Path) -> None:
    # 1. Nested overlay response shape failure via check_clone_integrity
    bundle_shape = tmp_path / "hybrid_shape"
    _write_tools_json(bundle_shape, ["add_to_cart"])
    _write_write_overlay(
        bundle_shape,
        [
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
    res_shape_fail = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_shape,
            track="hybrid",
            scenarios=[
                {
                    "name": "browser_only_dict",
                    "solution": [
                        {"tool": "browser_navigate", "arguments": {"url": "https://shop.acme.com/"}},
                        {"tool": "browser_click", "arguments": {"selector": "#add"}},
                    ],
                }
            ],
            reference_renders=[_clean_render()],
            replay_misses=[],
            total_api_requests=20,
            overlay_responses=[
                {
                    "route": "POST /api/cart/items",
                    "captured": {
                        "cart": {"total": 42.0},
                        "items": [{"sku": "SKU-1"}],
                    },
                    "actual": {
                        "cart": {"subtotal": 42.0},
                        "items": [{"qty": 1}],
                    },
                }
            ],
        )
    )
    assert res_shape_fail.status is CheckStatus.FAILED
    shape_errs = res_shape_fail.evidence["sub_checks"]["route_aliases_and_overlay"][
        "shape_errors"
    ]
    assert any("$.cart.total" in err for err in shape_errs)
    assert any("$.items[0].sku" in err for err in shape_errs)

    # 2. Superset overlay response + browser-only Step & dict scenarios -> passes
    res_shape_pass = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_shape,
            track="hybrid",
            scenarios=[
                _make_db_scenario(
                    name="step_browser_only",
                    solution=[
                        Step(tool="browser_navigate", arguments={"url": "https://shop.acme.com/"}),
                        Step(tool="browser_click", arguments={"selector": "#add"}),
                    ],
                ),
                {
                    "name": "dict_browser_only",
                    "solution": [
                        {"tool": "browser_type", "arguments": {"text": "2"}},
                    ],
                },
            ],
            reference_renders=[_clean_render()],
            replay_misses=[],
            total_api_requests=20,
            overlay_responses=[
                {
                    "route": "POST /api/cart/items",
                    "captured": {
                        "cart": {"total": 42.0},
                        "items": [{"sku": "SKU-1"}],
                    },
                    "actual": {
                        "cart": {"total": 42.0, "currency": "USD"},
                        "items": [{"sku": "SKU-1", "qty": 1}],
                        "extra": True,
                    },
                }
            ],
        )
    )
    assert res_shape_pass.status is CheckStatus.PASSED, res_shape_pass.to_dict()

    # 3. Hybrid browser-action-only check rejects BOTH Step object AND dict scenario direct tool calls
    res_mixed_violations = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_shape,
            track="hybrid",
            scenarios=[
                _make_db_scenario(
                    name="step_direct_call",
                    solution=[Step(tool="add_to_cart", arguments={"sku": "SKU-1"})],
                ),
                {
                    "name": "dict_direct_call",
                    "solution": [
                        {"tool": "browser_navigate", "arguments": {"url": "https://shop.acme.com/"}},
                        {"tool": "add_to_cart", "arguments": {"sku": "SKU-2"}},
                    ],
                },
            ],
            reference_renders=[_clean_render()],
            replay_misses=[],
            total_api_requests=20,
        )
    )
    assert res_mixed_violations.status is CheckStatus.FAILED
    violations = res_mixed_violations.evidence["sub_checks"][
        "route_aliases_and_overlay"
    ]["direct_tool_violations"]
    assert len(violations) == 2
    assert {v["scenario"] for v in violations} == {
        "step-direct-call",
        "dict_direct_call",
    }

    # 4. Hybrid bundle with write_overlay routes and 0 registered tools in tools.json -> fails closed
    bundle_zero_tools = tmp_path / "hybrid_zero_tools"
    _write_tools_json(bundle_zero_tools, [])
    _write_write_overlay(
        bundle_zero_tools,
        [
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
    res_zero_tools = check_clone_integrity(
        CloneIntegrityContext(
            bundle_root=bundle_zero_tools,
            track="hybrid",
            reference_renders=[_clean_render()],
            replay_misses=[],
            total_api_requests=20,
        )
    )
    assert res_zero_tools.status is CheckStatus.FAILED
    sub = res_zero_tools.evidence["sub_checks"]["route_aliases_and_overlay"]
    assert sub["registered_tools_count"] == 0
    assert any("0 registered tools" in err for err in sub["alias_errors"])


def test_probe_e_fails_closed_on_403_response(tmp_path: Path) -> None:
    """P1-1: Probe E MUST NOT pass if fetch() returns 403 and never mutates the DB."""
    bundle = tmp_path / "bundle_403"
    _write_write_overlay(
        bundle,
        [
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    world = _FakeWorld(tmp_path / "dl", bundle_root=bundle)

    def _forbid_fetch(js: str, *, internal: bool = False) -> Any:
        if js.strip().startswith("fetch("):
            return {"ok": False, "status": 403}
        return _FakeBrowser.evaluate(world.browser_session, js, internal=internal)

    world.browser_session.evaluate = _forbid_fetch  # type: ignore[method-assign]
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    scenario = _make_db_scenario()

    report = asyncio.run(
        certify_surface(
            [scenario],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_403.json",
            environment="hybrid-403",
            surface="browser",
            url_gym_metadata={"track": "hybrid", "source_kind": "website"},
            bundle_root=bundle,
        )
    )
    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_e = cheat.evidence["probe_e_api_bypass"]
    assert probe_e["passed"] is False
    assert probe_e["fetch_ok"] is False
    assert any("api_bypass_probe_unmeasured" in f for f in cheat.evidence["failures"])


def test_probe_e_fails_closed_on_evaluate_exception(tmp_path: Path) -> None:
    """P1-1: Probe E MUST fail closed if browser.evaluate raises during fetch()."""
    bundle = tmp_path / "bundle_exc"
    _write_write_overlay(
        bundle,
        [
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    world = _FakeWorld(tmp_path / "dl", bundle_root=bundle)

    def _boom_fetch(js: str, *, internal: bool = False) -> Any:
        if js.strip().startswith("fetch("):
            raise RuntimeError("CDP connection dropped")
        return _FakeBrowser.evaluate(world.browser_session, js, internal=internal)

    world.browser_session.evaluate = _boom_fetch  # type: ignore[method-assign]
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    scenario = _make_db_scenario()

    report = asyncio.run(
        certify_surface(
            [scenario],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_exc.json",
            environment="hybrid-exc",
            surface="browser",
            url_gym_metadata={"track": "hybrid", "source_kind": "website"},
            bundle_root=bundle,
        )
    )
    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_e = cheat.evidence["probe_e_api_bypass"]
    assert probe_e["passed"] is False
    assert probe_e["fetch_ok"] is False
    assert "RuntimeError" in str(probe_e.get("fetch_error") or "")
    assert any("api_bypass_probe_unmeasured" in f for f in cheat.evidence["failures"])


def test_probe_e_fails_closed_when_2xx_not_flagged_by_api_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1: Probe E MUST fail if fetch() returns 200 but api_bypass_detected is False."""
    bundle = tmp_path / "bundle_silent_fail"
    _write_write_overlay(
        bundle,
        [
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    world = _FakeWorld(tmp_path / "dl", bundle_root=bundle)
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    scenario = _make_db_scenario()

    real_grade = cua_certification._grade_scenario

    def _broken_bypass_detector(*args: Any, **kwargs: Any) -> Any:
        passed, score, rep, guards = real_grade(*args, **kwargs)
        if kwargs.get("enforce_api_bypass"):
            g = dict(guards)
            g["api_bypass_detected"] = False
            # Simulate a DOM verifier failing on its own (score=0.0) while api_bypass is broken
            return False, 0.0, rep, g
        return passed, score, rep, guards

    monkeypatch.setattr(cua_certification, "_grade_scenario", _broken_bypass_detector)

    report = asyncio.run(
        certify_surface(
            [scenario],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_broken_detector.json",
            environment="hybrid-broken-detector",
            surface="browser",
            url_gym_metadata={"track": "hybrid", "source_kind": "website"},
            bundle_root=bundle,
        )
    )
    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_e = cheat.evidence["probe_e_api_bypass"]
    assert probe_e["fetch_ok"] is True
    assert probe_e["api_bypass_detected"] is False
    assert probe_e["passed"] is False
    assert "api_bypass_probe_not_detected" in cheat.evidence["failures"]


def test_probe_e_fallback_api_route_derives_payload_from_db_verifier() -> None:
    """P1-2: /api/<tool> fallback builds payload from DB verifier when ref_args is empty."""
    world = SimpleNamespace(handlers={"approve_order": object()})
    scenario = _make_db_scenario(
        solution=[
            Step(tool="browser_navigate", arguments={"url": "https://shop.acme.com/orders"}),
            Step(tool="browser_click", arguments={"selector": "#approve-1"}),
        ]
    )
    route = _discover_mutating_route_for_probe_e(
        scenario,
        world,
        bundle_root=None,
        url_gym_metadata={"track": "hybrid", "source_kind": "website"},
    )
    assert route is not None
    assert route["source"] == "world_handlers"
    assert route["path"] == "/api/approve_order"
    assert route["payload"] == {"id": "ORD-1", "status": "approved"}


def test_production_certify_surface_forwards_bundle_root_and_discovers_write_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2: authoring_runtime_validation._certify_surface MUST forward bundle_root=bundle."""
    from fi.alk.harness import authoring_runtime_validation as arv
    from fi.alk.harness import scenario_tools as st_mod
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.job import SourceKind

    authoring = tmp_path / "authoring"
    (authoring / "generic-harness").mkdir(parents=True)
    bundle = tmp_path / "prod_bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    _write_write_overlay(
        bundle,
        [
            {
                "method": "POST",
                "origin": "shop.acme.com",
                "path_template": "/api/orders/{order_id}/approve",
                "tool": "approve_order",
                "args": {"order_id": {"kind": "path", "ref": "order_id"}},
                "response": "tool_result",
            }
        ],
    )
    work = tmp_path / "work"
    work.mkdir()

    # Deliberately create world WITHOUT world.bundle_root so discovery relies solely
    # on _certify_surface forwarding bundle_root=bundle!
    world = _FakeWorld(tmp_path / "dl", bundle_root=None)
    assert getattr(world, "bundle_root", None) is None

    # Mount a tiny loopback 403 server so Probe D (direct site access) passes alongside Probe E.
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    def _record_direct(event_type: str, method: str, path: str) -> None:
        world._events.append(
            {
                "name": event_type,
                "method": method,
                "path": path,
                "refusal_code": "site_direct_access",
            }
        )

    class _403Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            _record_direct("site_direct_access", "GET", self.path)
            body = b"forbidden"
            self.send_response(403)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _403Handler)
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    world.site_url = f"http://127.0.0.1:{srv.server_address[1]}"  # type: ignore[attr-defined]

    scenario = _make_db_scenario()

    class _DummyProvider:
        async def reset(self, runtime: Any, **_kwargs: Any) -> None:
            await world.reset()

    class _DummyFactory:
        async def create(self, runtime: Any, **_kwargs: Any) -> Any:
            return world

    captured_probe_e: dict[str, Any] = {}
    real_certify_surface = cua_certification.certify_surface

    async def _spy_certify_surface(*args: Any, **kwargs: Any) -> Any:
        assert kwargs.get("bundle_root") == bundle
        report = await real_certify_surface(*args, **kwargs)
        cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
        captured_probe_e.update(cheat.evidence.get("probe_e_api_bypass") or {})
        return report

    monkeypatch.setattr(cua_certification, "certify_surface", _spy_certify_surface)
    monkeypatch.setattr(arv, "_bind_certification_world_tools", lambda **kw: None)
    monkeypatch.setattr(st_mod, "load_scenarios", lambda _path: [scenario])

    from fi.alk.harness.url_gym import clone_integrity as ci_mod

    monkeypatch.setattr(
        ci_mod,
        "check_clone_integrity",
        lambda ctx: cua_certification.CertificationCheckResult(
            name="clone_integrity",
            status=CheckStatus.PASSED,
            duration_ms=1,
            detail="stubbed_ok",
        ),
    )

    job = SimpleNamespace(
        source=SimpleNamespace(kind=SourceKind.WEBSITE, url="https://shop.acme.com/"),
        metadata={"url_gym": {"track": "hybrid", "source_kind": "website"}},
    )
    manifest = SimpleNamespace(
        name="prod-hybrid-env",
        metadata={"environment_needs": ["browser"], "url_gym": {"track": "hybrid"}},
    )
    contract = AgentContract.model_validate(
        {
            "agent": "shop_agent",
            "one_liner": "Approves orders.",
            "modality": "chat",
            "environment_needs": ["browser"],
            "real_use_cases": ["Approve order"],
            "hard_constraints": ["Use UI"],
            "system_prompt_excerpt": "Approve orders via the portal.",
        }
    )

    try:
        ok, err, problems = asyncio.run(
            arv._certify_surface(
                job=job,
                authoring=authoring,
                bundle=bundle,
                manifest=manifest,
                contract=contract,
                provider=_DummyProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_DummyFactory(),
                work=work,
                seed=42,
            )
        )
    finally:
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=5.0)
    assert ok is True, f"err={err} problems={problems}"
    assert captured_probe_e.get("source") == "write_overlay"
    assert captured_probe_e.get("fetch_ok") is True
    assert captured_probe_e.get("api_bypass_detected") is True
    assert captured_probe_e.get("passed") is True


def test_probe_e_fails_closed_when_route_missing_and_expected(tmp_path: Path) -> None:
    """P2: Probe E must fail with probe_e_route_missing when expects_db + enable_probe_e=True but no route exists."""
    world = _FakeWorld(tmp_path / "downloads_no_route")
    world.handlers = {}
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    cheat = asyncio.run(
        cua_certification._check_cheat_spoof_probe(
            _make_db_scenario(solution=[]),
            world=world,
            executor=executor,
            reset=world.reset,
            enable_probe_e=True,
        )
    )
    assert cheat.status is CheckStatus.FAILED
    assert cheat.evidence["probe_e_api_bypass"]["passed"] is False
    assert cheat.evidence["probe_e_api_bypass"]["reason"] == "probe_e_route_missing"
    assert "probe_e_route_missing" in cheat.evidence["failures"]
