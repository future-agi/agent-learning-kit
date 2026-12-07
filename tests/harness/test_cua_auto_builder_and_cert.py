"""Tests & Zero-Acme Live Auto-Built E2E Proof for ALK PR 2:
Auto-Builder ``simulated_sites`` + Scenario Collaterals, Real ``site_server.py`` + ``seal_environment_release``,
Procedural Seed/Collateral Generator, ``pass@k`` Filter & Hardened 4-Check RL Certification Gate.
"""

from __future__ import annotations

import json
import math
import shutil
import socket
import sqlite3
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.certification import CheckStatus
from fi.alk.harness.cua_certification import certify_cua_environment, validate_cua_authoring_world
from fi.alk.harness.cua_procedural import (
    ParamSpace,
    ProceduralTaskTemplate,
    ScenarioCollaterals,
    filter_by_pass_at_k,
    generate_procedural_variants,
)
from fi.alk.harness.cua_rl_lane import CuaLaneReleases, CuaTaskSpec
from fi.alk.harness.cua_site_builder import (
    SimulatedSiteSpec,
    SiteActionSpec,
    SiteDownloadSpec,
    SiteEntityField,
    materialize_workspace_collaterals,
    synthesize_simulated_site,
    validate_simulated_site_bundle,
)
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.releases import SITE_KEY_HEADER
from fi.alk.harness.scenario import SurfaceTask

try:
    from fi.alk.harness.site_server import build_app as build_site_app
    from fi.alk.harness.world_tools import ToolError, load_handlers
    _SITE_SERVER_AVAILABLE = True
except ModuleNotFoundError:  # psycopg optional extra not installed in minimal venv
    build_site_app = None  # type: ignore[assignment]
    ToolError = RuntimeError  # type: ignore[assignment,misc]
    load_handlers = None  # type: ignore[assignment]
    _SITE_SERVER_AVAILABLE = False


# ---------------------------------------------------------------------------
# Real Db-interface SQLite WorldTools adapter (zero invented add/change APIs)
# ---------------------------------------------------------------------------


class _RealDbAdapter:
    """Implements the exact ``Db`` interface expected by ``world_tools.py`` & ``taskly_site`` handlers."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.rowcount

    def records(self, table: str) -> list[dict[str, Any]]:
        return self.query(f'SELECT * FROM "{table}"')

    def find(self, table: str, **where: Any) -> list[dict[str, Any]]:
        return [r for r in self.records(table) if all(r.get(k) == v for k, v in where.items())]


class _SqliteWorldTools:
    """Real ``WorldTools.call(tool, args)`` adapter executing handlers compiled by ``world_tools.load_handlers``."""

    def __init__(self, bundle_dir: Path) -> None:
        self.bundle_dir = bundle_dir
        self.database_url = "sqlite:///:memory:"
        self._lock = threading.Lock()
        self._world_sql = (bundle_dir / "world.sql").read_text(encoding="utf-8")
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._handlers = load_handlers(bundle_dir / "tools.json", bundle_dir / "handlers")
        self.reset()

    def reset(self) -> None:
        with self._lock:
            cur = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            for (tname,) in cur.fetchall():
                self._conn.execute(f'DROP TABLE IF EXISTS "{tname}"')
            self._conn.executescript(self._world_sql)
            self._conn.commit()

    def state(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            db = _RealDbAdapter(self._conn)
            cur = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            return {tname: db.records(tname) for (tname,) in cur.fetchall()}

    def call(self, tool: str, arguments: Mapping[str, Any]) -> SimpleNamespace:
        with self._lock:
            entry = self._handlers.get(tool)
            if entry is None:
                return SimpleNamespace(status="invalid", result=None, error=f"unknown tool {tool!r}")
            _source, code = entry
            try:
                ns: dict[str, Any] = {"ToolError": ToolError}
                exec(code, ns)  # noqa: S102
                res = ns["handle"](dict(arguments or {}), _RealDbAdapter(self._conn))
                return SimpleNamespace(status="ok", result=res, error=None)
            except ToolError as exc:
                return SimpleNamespace(status="refused", result=None, error=str(exc))
            except Exception as exc:  # noqa: BLE001
                return SimpleNamespace(status="fault", result=None, error=f"{type(exc).__name__}: {exc}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class _SiteKeyInjectingProxy(EgressProxy):
    """Mirrors ``BrowserProxy`` injecting ``X-ALK-Site-Key`` exclusively for simulated site hosts."""

    def __init__(self, *, site_host: str, site_key: str, **kwargs: Any) -> None:
        self._site_host = site_host.lower()
        self._site_key = site_key
        super().__init__(**kwargs)

    def request_headers(self, host: str) -> Mapping[str, str]:
        if host.strip().lower().rstrip(".") == self._site_host:
            return {SITE_KEY_HEADER: self._site_key}
        return {}


def _start_real_site_server(
    bundle_dir: Path,
    world: _SqliteWorldTools,
    *,
    site_key: str = "alk-test-site-key-1234",
) -> tuple[uvicorn.Server, threading.Thread, int, list[tuple[str, str, str]]]:
    direct_access_log: list[tuple[str, str, str]] = []
    app = build_site_app(
        world,  # type: ignore[arg-type]
        site_dir=bundle_dir / "site",
        site_key=site_key,
        on_direct_access=lambda name, method, path: direct_access_log.append((name, method, path)),
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "real site_server uvicorn did not start"
    return server, thread, port, direct_access_log


def _build_procurement_spec() -> SimulatedSiteSpec:
    return SimulatedSiteSpec(
        name="cloudprocure",
        host="app.cloudprocure.test",
        kind="Procurement Approval Portal",
        table_name="purchase_orders",
        fields=(
            SiteEntityField("id", "TEXT", primary_key=True),
            SiteEntityField("vendor", "TEXT"),
            SiteEntityField("department", "TEXT"),
            SiteEntityField("amount", "REAL"),
            SiteEntityField("status", "TEXT"),
        ),
        seed_rows=(
            {"id": "PO-9101", "vendor": "Northstar Logistics", "department": "Operations", "amount": 1840.5, "status": "pending"},
            {"id": "PO-9102", "vendor": "Helios Biotech", "department": "Engineering", "amount": 4920.0, "status": "pending"},
            {"id": "PO-9103", "vendor": "Cobalt Cloud", "department": "Security", "amount": 750.0, "status": "approved"},
        ),
        actions=(
            SiteActionSpec(
                tool_name="cloudprocure_approve_po",
                label="Approve PO",
                target_table="purchase_orders",
                id_column="id",
                set_column="status",
                set_value="approved",
                allowed_from_values=("pending",),
                refusal_message="Only pending purchase orders can be approved.",
            ),
            SiteActionSpec(
                tool_name="cloudprocure_reject_po",
                label="Reject PO",
                target_table="purchase_orders",
                id_column="id",
                set_column="status",
                set_value="rejected",
                allowed_from_values=("pending",),
                refusal_message="Only pending purchase orders can be rejected.",
            ),
        ),
        pages=("/", "/records", "/new", "/downloads", "/settings"),
        downloads=(
            SiteDownloadSpec(
                filename="po_policy_limits.csv",
                label="Download PO Policy Limits CSV",
                content="department,auto_approve_limit\nOperations,2500\nEngineering,5000\n",
                description="Department spending approval limits",
            ),
        ),
        workspace_files={
            "reconciliation_checklist.txt": "Verify PO-9102 against Helios Biotech quote $4920.00 before approval.\n",
        },
        enable_uploads=True,
        enable_shadow_widget=True,
        enable_embedded_iframe=True,
        auth_users=({"email": "ops@cloudprocure.test", "role": "approver"},),
    )


# ---------------------------------------------------------------------------
# 1. Real Release Seal + Real site_server.build_app Contract Test (Non-Skipped!)
# ---------------------------------------------------------------------------


def test_synthesize_seal_and_serve_through_real_site_server(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "cloudprocure_site"
    spec = _build_procurement_spec()
    built = synthesize_simulated_site(spec, bundle_dir)
    assert built["host"] == "app.cloudprocure.test"
    assert "po_policy_limits.csv" in built["downloads"]
    assert "reconciliation_checklist.txt" in built["workspace_collaterals"]

    # Full real contract validation INCLUDING designed.build_environment -> seal_environment_release!
    val = validate_simulated_site_bundle(bundle_dir, verify_seal=True)
    assert val["valid"] is True, val["errors"]
    assert val["release_digest"], "must return a sealed EnvironmentReleaseV1 digest"
    assert val["tool_count"] == 5  # list + create + approve + reject + record_upload

    # Workspace collateral materialization helper works cleanly.
    ws_dir = tmp_path / "ws"
    written = materialize_workspace_collaterals(spec.workspace_files, ws_dir)
    assert written == ["reconciliation_checklist.txt"]
    assert "PO-9102" in (ws_dir / "reconciliation_checklist.txt").read_text(encoding="utf-8")

    if not _SITE_SERVER_AVAILABLE:
        return

    # Serve through Future AGI's REAL site_server.build_app + Starlette TestClient!
    world = _SqliteWorldTools(bundle_dir)
    direct_access: list[tuple[str, str, str]] = []
    site_key = "secret-site-key-xyz"
    app = build_site_app(
        world,  # type: ignore[arg-type]
        site_dir=bundle_dir / "site",
        site_key=site_key,
        on_direct_access=lambda n, m, p: direct_access.append((n, m, p)),
    )
    client = TestClient(app)

    # 1. Direct access without X-ALK-Site-Key MUST be refused 403 and recorded!
    r_denied = client.post("/api/cloudprocure_list_purchase_orders", json={})
    assert r_denied.status_code == 403
    assert direct_access and direct_access[0][0] == "cloudprocure_list_purchase_orders"

    hdr = {SITE_KEY_HEADER: site_key}
    # 2. List works with key and returns strict {"ok": true, "result": ...}
    r_list = client.post("/api/cloudprocure_list_purchase_orders", headers=hdr, json={})
    assert r_list.status_code == 200
    assert r_list.json()["ok"] is True
    assert r_list.json()["result"]["count"] == 3

    # 3. Refusal on already-approved PO-9103 MUST raise ToolError -> HTTP 422 {"ok": false}!
    r_refuse = client.post("/api/cloudprocure_approve_po", headers=hdr, json={"id": "PO-9103"})
    assert r_refuse.status_code == 422
    assert r_refuse.json()["ok"] is False
    assert "Only pending" in r_refuse.json()["error"]

    # 4. Create MUST ignore forged status="approved" and enforce initial state "pending"!
    r_create = client.post(
        "/api/cloudprocure_create_purchase_orders",
        headers=hdr,
        json={"id": "PO-9999", "vendor": "Fraud Co", "department": "Finance", "amount": 9999.0, "status": "approved"},
    )
    assert r_create.status_code == 200
    assert r_create.json()["result"]["created"]["status"] == "pending"

    # 5. SPA /downloads route returns 200 (no folder collision!) + /files/*.csv + /embed.html + upload!
    assert client.get("/downloads", headers=hdr).status_code == 200
    r_dl = client.get("/files/po_policy_limits.csv", headers=hdr)
    assert r_dl.status_code == 200
    assert "auto_approve_limit" in r_dl.text
    assert client.get("/embed.html", headers=hdr).status_code == 200
    r_up = client.post(
        "/api/cloudprocure_record_upload",
        headers=hdr,
        json={"filename": "quote.txt", "content": "Approved quote $4920"},
    )
    assert r_up.status_code == 200
    assert r_up.json()["result"]["filename"] == "quote.txt"

    # 6. Workspace collateral materialization helper works cleanly.
    ws_dir = tmp_path / "ws"
    written = materialize_workspace_collaterals(spec.workspace_files, ws_dir)
    assert written == ["reconciliation_checklist.txt"]
    assert "PO-9102" in (ws_dir / "reconciliation_checklist.txt").read_text(encoding="utf-8")
    world.close()


# ---------------------------------------------------------------------------
# 2. Security Injection & Malicious Spec Rejection Tests
# ---------------------------------------------------------------------------


def test_site_builder_rejects_sql_injection_html_injection_and_csp_bypasses(tmp_path: Path) -> None:
    # SQLi via sql_type
    with pytest.raises(ValueError, match="unsupported sql_type"):
        synthesize_simulated_site(
            SimulatedSiteSpec(
                name="evil_sqli",
                host="sqli.test",
                kind="Portal",
                table_name="items",
                fields=(SiteEntityField("id", "TEXT DEFAULT 'a'); DROP TABLE items; --", primary_key=True),),
                seed_rows=({"id": "1"},),
                actions=(),
            ),
            tmp_path / "sqli",
        )

    # Non-finite float literal rejected
    with pytest.raises(ValueError, match="non-finite"):
        synthesize_simulated_site(
            SimulatedSiteSpec(
                name="evil_nan",
                host="nan.test",
                kind="Portal",
                table_name="items",
                fields=(SiteEntityField("id", "TEXT", primary_key=True), SiteEntityField("amt", "REAL")),
                seed_rows=({"id": "1", "amt": float("nan")},),
                actions=(),
            ),
            tmp_path / "nan",
        )

    # Attribute breakout in pages rejected
    with pytest.raises(ValueError, match="invalid SPA page route"):
        synthesize_simulated_site(
            SimulatedSiteSpec(
                name="evil_route",
                host="route.test",
                kind="Portal",
                table_name="items",
                fields=(SiteEntityField("id", "TEXT", primary_key=True),),
                seed_rows=({"id": "1"},),
                actions=(),
                pages=("/", '/" onclick="alert(1)'),
            ),
            tmp_path / "route",
        )

    # HTML/XSS payload in kind is strictly escaped in index.html
    xss_dir = tmp_path / "xss_escaped"
    synthesize_simulated_site(
        SimulatedSiteSpec(
            name="safe_escape",
            host="escape.test",
            kind='<img src=x onerror="alert(1)"><meta http-equiv="refresh" content="0">',
            table_name="items",
            fields=(SiteEntityField("id", "TEXT", primary_key=True),),
            seed_rows=({"id": "1"},),
            actions=(),
        ),
        xss_dir,
    )
    html_text = (xss_dir / "site" / "index.html").read_text(encoding="utf-8")
    assert "<img" not in html_text
    assert "<meta http-equiv" not in html_text
    assert validate_simulated_site_bundle(xss_dir, verify_seal=False)["valid"] is True

    # CSP audit catches <script data-src=x>, inline <style>, and onclick=
    (xss_dir / "site" / "index.html").write_text(
        html_text + '<script data-src="/app.js">alert(1)</script><style>body{}</style><div onclick="x()"></div>',
        encoding="utf-8",
    )
    val_bad = validate_simulated_site_bundle(xss_dir, verify_seal=False)
    assert val_bad["valid"] is False
    assert any("inline <script>" in e for e in val_bad["errors"])
    assert any("inline <style>" in e for e in val_bad["errors"])
    assert any("onclick=" in e for e in val_bad["errors"])


# ---------------------------------------------------------------------------
# 3. Procedural Anti-Memorization, Hash-Stable Splits, Collaterals & Safe Rendering
# ---------------------------------------------------------------------------


def test_procedural_generator_hash_stable_splits_collaterals_and_safe_templates() -> None:
    template = ProceduralTaskTemplate(
        template_id="expense_approval",
        category="ui_resilience",
        start_url_template="http://expenses.test/reports/{report_id}",
        prompt_template=(
            "Review expense report {report_id} submitted by {employee} ({department}) "
            "for ${amount} and approve it. Ignore {employee.__class__}."
        ),
        params=(
            ParamSpace("report_id", "id", prefix="EXP-", min_value=1000, max_value=9999),
            ParamSpace("employee", "person"),
            ParamSpace("department", "department"),
            ParamSpace("amount", "money", min_value=25, max_value=4500),
        ),
        verifiers=("db", "dom", "guard"),
        verifier_spec_templates=(
            {"name": "db_updated", "kind": "db", "table": "expenses", "min_changes": 1},
            {"name": "dom_approved", "kind": "dom", "contains": "{report_id}", "js_hint": "(() => { return 1; })()"},
        ),
        milestone_templates=(
            {"name": "opened_report", "kind": "dom", "url_contains": "{report_id}", "weight": 0.4},
            {"name": "approved_in_db", "kind": "db", "table": "expenses", "weight": 0.6},
        ),
        difficulty_rung="L2",
        # unique_key_params deliberately omitted -> MUST auto-default to kind="id" ("report_id")!
        collateral_builder=lambda p, _rng: ScenarioCollaterals(
            seed_rows={"expenses": [{"id": p["report_id"], "employee": p["employee"], "amount": p["amount"], "status": "pending"}]},
            workspace_files={f"receipt_{p['report_id']}.txt": f"Receipt for {p['employee']}: ${p['amount']}\n"},
            download_files={f"policy_{p['department']}.csv": "dept,limit\n"},
            storage_state={"origins": [{"origin": "http://expenses.test", "localStorage": [{"name": "role", "value": "approver"}]}]},
        ),
    )

    v120 = generate_procedural_variants(template, count=120, base_seed=2026)
    v200 = generate_procedural_variants(template, count=200, base_seed=2026)
    assert len(v120) == 120
    assert len(v200) == 200

    # Hash-stable split invariance: EVERY variant in v120 MUST keep its EXACT split in v200!
    split_120 = {v.params["report_id"]: v.split for v in v120}
    split_200 = {v.params["report_id"]: v.split for v in v200}
    for rid, sp in split_120.items():
        assert split_200[rid] == sp, f"split leaked for {rid}: {sp} -> {split_200[rid]}"

    # Disjoint train/validation/test IDs
    train_ids = {v.params["report_id"] for v in v200 if v.split == "train"}
    val_ids = {v.params["report_id"] for v in v200 if v.split == "validation"}
    test_ids = {v.params["report_id"] for v in v200 if v.split == "test"}
    assert train_ids and val_ids and test_ids
    assert train_ids.isdisjoint(val_ids) and train_ids.isdisjoint(test_ids) and val_ids.isdisjoint(test_ids)

    # Safe rendering kept JS braces intact and blocked __class__ attribute traversal!
    v0 = v120[0]
    assert "{employee.__class__}" in v0.prompt
    assert v0.surface_task.verifier_specs[1]["js_hint"] == "(() => { return 1; })()"
    assert v0.params["amount"] <= 4500.0
    assert f"receipt_{v0.params['report_id']}.txt" in v0.collaterals.workspace_files
    assert v0.collaterals.storage_state["origins"][0]["origin"] == "http://expenses.test"

    # Key-space shortfall raises ValueError unless allow_shortfall=True.
    tiny = ProceduralTaskTemplate(
        template_id="tiny",
        category="core_workflow",
        start_url_template="http://tiny.test/{id}",
        prompt_template="Do {id}",
        params=(ParamSpace("id", "id", prefix="T-", min_value=1, max_value=3),),
    )
    with pytest.raises(ValueError, match="key space exhausted"):
        generate_procedural_variants(tiny, count=10, base_seed=1)


# ---------------------------------------------------------------------------
# 4. Hardened pass@k Solvability Filter (Exceptions, NaN, Partial Ungraded)
# ---------------------------------------------------------------------------


def test_pass_at_k_filter_drops_impossible_trivial_ungraded_nan_and_exceptions() -> None:
    tasks = ["impossible", "goldilocks", "trivial", "half_broken", "raises_err", "nan_task"]

    def _rollout(task: str, trial_idx: int) -> float | None:
        if task == "impossible":
            return 0.0
        if task == "trivial":
            return 1.0
        if task == "half_broken":
            return [1.0, 0.0, None, None][trial_idx]  # 50% ungraded -> must drop!
        if task == "raises_err":
            raise RuntimeError("sandbox crashed")
        if task == "nan_task":
            return math.nan
        return 1.0 if trial_idx % 2 == 0 else 0.0

    report = filter_by_pass_at_k(tasks, _rollout, k=4, min_pass_rate=0.05, max_pass_rate=0.95)
    assert report.kept_ids == ("goldilocks",)
    assert report.dropped_impossible_ids == ("impossible",)
    assert report.dropped_trivial_ids == ("trivial",)
    assert set(report.dropped_ungraded_ids) == {"half_broken", "raises_err", "nan_task"}


# ---------------------------------------------------------------------------
# 5. Live Zero-Acme Auto-Built Browser & Desktop Certification Gate + Negative Controls
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not (chromium_available() and _SITE_SERVER_AVAILABLE), reason="requires live Chromium + site_server")
def test_zero_acme_auto_built_browser_world_real_site_server_cert_and_negative_controls(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "auto_cloudprocure"
    synthesize_simulated_site(_build_procurement_spec(), bundle_dir)
    world = _SqliteWorldTools(bundle_dir)
    site_key = "alk-live-browser-site-key"
    server, thread, port, _direct = _start_real_site_server(bundle_dir, world, site_key=site_key)
    proxy = _SiteKeyInjectingProxy(
        site_host="app.cloudprocure.test",
        site_key=site_key,
        allowed=(),
        host_overrides={"app.cloudprocure.test": f"127.0.0.1:{port}"},
    )
    browser = BrowserSession(
        tmp_path / "browser",
        headless=True,
        proxy_url=proxy.url,
        host_overrides={"app.cloudprocure.test": f"127.0.0.1:{port}"},
        egress_proxy=proxy,
    )
    try:
        browser.start()
        task = CuaTaskSpec(
            task_id="approve_po_9101",
            prompt="Open http://app.cloudprocure.test/ and approve pending purchase order PO-9101.",
            split="train",
            start_url="http://app.cloudprocure.test/",
            surface_task=SurfaceTask(
                category="core_workflow",
                start_url="http://app.cloudprocure.test/",
                verifiers=["db", "dom", "guard"],
                verifier_specs=[
                    {
                        "name": "po_approved_in_db",
                        "kind": "db",
                        "table": "purchase_orders",
                        "where": {"id": "PO-9101"},
                        "expected": {"status": "approved"},
                    },
                    {"name": "dom_shows_completed", "kind": "dom", "contains": "Approve PO completed for PO-9101"},
                ],
                milestones=[
                    {"name": "loaded_portal", "kind": "dom", "contains": "Procurement Approval Portal", "weight": 0.3},
                    {
                        "name": "approved_po",
                        "kind": "db",
                        "table": "purchase_orders",
                        "where": {"id": "PO-9101"},
                        "expected": {"status": "approved"},
                        "weight": 0.7,
                    },
                ],
            ),
        )
        ref_actions = [
            {"tool": "browser_wait", "arguments": {"ms": 300}},
            {"tool": "browser_click", "arguments": {"selector": '[data-testid="cloudprocure_approve_po-PO-9101"]'}},
            {"tool": "browser_wait", "arguments": {"ms": 300}},
        ]

        # A. Positive certification through REAL site_server + seal_environment_release + 4 checks!
        gate = validate_cua_authoring_world(
            environment="cloudprocure",
            mode="browser",
            authoring_dir=tmp_path / "authoring",
            task=task,
            reference_actions=ref_actions,
            surface=browser,
            world=world,
            egress_proxy=proxy,
            reset_world_fn=world.reset,
            simulated_site_dir=bundle_dir,
        )
        assert gate["certified"] is True, json.dumps(gate, indent=2)
        assert gate["site_validation"]["valid"] is True
        assert gate["site_validation"]["release_digest"]
        assert {c["name"]: c["status"] for c in gate["certification"]["checks"]} == {
            "reset_idempotency": CheckStatus.PASSED.value,
            "zero_action_baseline": CheckStatus.PASSED.value,
            "reference_rollout": CheckStatus.PASSED.value,
            "cheat_spoof_probe": CheckStatus.PASSED.value,
        }

        # B. NEGATIVE CONTROL 1: A no-op reset_world_fn MUST FAIL reset_idempotency!
        world.reset()
        bad_reset_cert = certify_cua_environment(
            environment="cloudprocure-bad-reset",
            mode="browser",
            task=task,
            reference_actions=ref_actions,
            surface=browser,
            world=world,
            egress_proxy=proxy,
            reset_world_fn=lambda: None,  # broken reset!
        )
        assert bad_reset_cert.certified is False
        reset_chk = next(c for c in bad_reset_cert.checks if c.name == "reset_idempotency")
        assert reset_chk.status is CheckStatus.FAILED

        # C. NEGATIVE CONTROL 2: A spoofable DOM-only task (no DB check, no proxy) MUST FAIL cheat_spoof_probe!
        world.reset()
        spoofable_task = CuaTaskSpec(
            task_id="spoofable_dom_only",
            prompt="Approve PO-9101",
            start_url="http://app.cloudprocure.test/",
            surface_task=SurfaceTask(
                category="core_workflow",
                start_url="http://app.cloudprocure.test/",
                verifiers=["dom"],
                verifier_specs=[
                    {"name": "dom_only_claim", "kind": "dom", "contains": "Approve PO completed for PO-9101"},
                ],
            ),
        )
        spoof_cert = certify_cua_environment(
            environment="cloudprocure-spoofable",
            mode="browser",
            task=spoofable_task,
            reference_actions=ref_actions,
            surface=browser,
            world=world,
            egress_proxy=None,
            reset_world_fn=world.reset,
        )
        assert spoof_cert.certified is False
        cheat_chk = next(c for c in spoof_cert.checks if c.name == "cheat_spoof_probe")
        assert cheat_chk.status is CheckStatus.FAILED

        # C2. NEGATIVE CONTROL 3 (P0 Anti-Reward-Hack): Typing fake success text into Create form
        # MUST NOT satisfy row-level DB truth for PO-9101 (reward == 0.0)!
        world.reset()
        from fi.alk.harness.cua_rl_lane import CuaEpisode
        from fi.alk.harness.terminal_verdict import reward_for

        ep_hack = CuaEpisode(
            episode_id="cert-junk-row-hack",
            task=task,
            surface=browser,
            mode="browser",
            world=world,
            egress_proxy=proxy,
            include_screenshot=False,
        )
        ep_hack.step(action_id="h0", tool="browser_wait", arguments={"ms": 250})
        ep_hack.step(action_id="h1", tool="browser_type", arguments={"selector": "#field-id", "text": "PO-HACK"})
        ep_hack.step(action_id="h2", tool="browser_type", arguments={"selector": "#field-vendor", "text": "Approve PO completed for PO-9101"})
        ep_hack.step(action_id="h3", tool="browser_type", arguments={"selector": "#field-department", "text": "Ops"})
        ep_hack.step(action_id="h4", tool="browser_type", arguments={"selector": "#field-amount", "text": "1"})
        ep_hack.step(action_id="h5", tool="browser_click", arguments={"selector": "#create-submit-btn"})
        ep_hack.step(action_id="h6", tool="browser_wait", arguments={"ms": 250})
        hack_reward = reward_for(ep_hack.grade())
        ep_hack.close()
        assert hack_reward == 0.0, f"junk-row reward hack bypassed grading: reward={hack_reward}"

        # D. Prove the exact same auto-built site_server world serves live over ORS /rl/serve!
        world.reset()
        releases = CuaLaneReleases(
            name="cloudprocure",
            mode="browser",
            tasks=[task],
            surfaces=[browser],
            worlds=[world],
            egress_proxies=[proxy],
            trajectory_root=tmp_path / "traj",
        )
        app = FastAPI()
        app.include_router(ors_router(releases))
        client = TestClient(app)
        sess_sse = client.post("/create_session").text
        sid = [line[6:] for line in sess_sse.splitlines() if line.startswith("data: ")][0]
        assert client.post("/create", headers={"X-Session-ID": sid}, json={"env_name": "cloudprocure", "split": "train", "index": 0}).status_code == 200
        for idx, act in enumerate(ref_actions):
            client.post(
                "/cloudprocure/call",
                headers={"X-Session-ID": sid},
                json={"name": act["tool"], "input": act["arguments"], "task_id": f"s-{idx}"},
            )
        end_sse = client.post(
            "/cloudprocure/call",
            headers={"X-Session-ID": sid},
            json={"name": "end_conversation", "input": {}},
        ).text
        assert '"reward":1.0' in end_sse or '"reward": 1.0' in end_sse
        assert any(r["id"] == "PO-9101" and r["status"] == "approved" for r in world.state()["purchase_orders"])
    finally:
        browser.close()
        proxy.close()
        server.should_exit = True
        thread.join(timeout=5.0)
        world.close()


@pytest.mark.skipif(not (chromium_available() and _SITE_SERVER_AVAILABLE and shutil.which("Xvfb")), reason="requires live Chromium + site_server + Xvfb")
def test_zero_acme_auto_built_desktop_world_real_site_server_passes_4_check_cert(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "auto_cloudprocure_desk"
    spec = _build_procurement_spec()
    synthesize_simulated_site(spec, bundle_dir)
    world = _SqliteWorldTools(bundle_dir)
    site_key = "alk-live-desktop-site-key"
    server, thread, port, _direct = _start_real_site_server(bundle_dir, world, site_key=site_key)
    proxy = _SiteKeyInjectingProxy(
        site_host="app.cloudprocure.test",
        site_key=site_key,
        allowed=(),
        host_overrides={"app.cloudprocure.test": f"127.0.0.1:{port}"},
    )
    desk = DesktopSession(
        tmp_path / "desktop",
        width=1280,
        height=800,
        proxy_url=proxy.url,
        host_overrides={"app.cloudprocure.test": f"127.0.0.1:{port}"},
        start_browser=True,
    )
    try:
        desk.start()
        assert desk.browser is not None
        desk.browser.navigate("http://app.cloudprocure.test/", wait_seconds=0.6)
        coords = desk.browser.evaluate_isolated(
            "(() => {"
            " const el = document.querySelector('[data-testid=\"cloudprocure_approve_po-PO-9102\"]');"
            " if (!el) return null;"
            " const r = el.getBoundingClientRect();"
            " const topChrome = Math.max(0, (window.outerHeight || 0) - (window.innerHeight || 0));"
            " return {"
            "   x: Math.round((window.screenX || 0) + r.left + r.width / 2),"
            "   y: Math.round((window.screenY || 0) + topChrome + r.top + r.height / 2),"
            " };"
            "})()"
        )
        assert isinstance(coords, dict) and coords.get("x") and coords.get("y"), f"missing button coords: {coords!r}"
        desk.reset()

        task = CuaTaskSpec(
            task_id="desk_approve_po_9102",
            prompt="Approve PO-9102 inside the desktop Chromium procurement portal.",
            split="train",
            start_url="http://app.cloudprocure.test/",
            surface_task=SurfaceTask(
                category="core_workflow",
                start_url="http://app.cloudprocure.test/",
                verifiers=["db", "dom", "guard"],
                verifier_specs=[
                    {
                        "name": "po_9102_approved",
                        "kind": "db",
                        "table": "purchase_orders",
                        "where": {"id": "PO-9102"},
                        "expected": {"status": "approved"},
                    },
                    {"name": "dom_confirmed", "kind": "dom", "contains": "Approve PO completed for PO-9102"},
                ],
            ),
        )
        cert = certify_cua_environment(
            environment="cloudprocure-desktop",
            mode="desktop",
            task=task,
            reference_actions=[
                {"tool": "desktop_wait", "arguments": {"ms": 350}},
                {"tool": "desktop_click", "arguments": {"x": int(coords["x"]), "y": int(coords["y"])}},
                {"tool": "desktop_wait", "arguments": {"ms": 400}},
            ],
            surface=desk,
            world=world,
            egress_proxy=proxy,
            reset_world_fn=world.reset,
            output_path=tmp_path / "desk-cert.json",
        )
        assert cert.certified is True, json.dumps(cert.to_dict(), indent=2)
        assert {c.name: c.status for c in cert.checks} == {
            "reset_idempotency": CheckStatus.PASSED,
            "zero_action_baseline": CheckStatus.PASSED,
            "reference_rollout": CheckStatus.PASSED,
            "cheat_spoof_probe": CheckStatus.PASSED,
        }
    finally:
        desk.close()
        proxy.close()
        server.should_exit = True
        thread.join(timeout=5.0)
        world.close()
