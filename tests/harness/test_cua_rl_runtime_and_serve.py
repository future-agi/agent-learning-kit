"""Comprehensive unit & integration tests for ALK PR 1: CUA RL Runtime, Perturbations, Verifiers, AT-SPI, CoW Forks & Unified /rl/serve."""

from __future__ import annotations

import asyncio
import http.server
import json
import struct
import threading
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.harness.actor_dispatch import ActorDispatcher
from fi.alk.harness.actors import Actor, ScenarioActor, ScheduledAction, Trigger
from fi.alk.harness.browser_door import (
    BrowserSession,
    CdpProxy,
    _build_isomorphic_ui_script,
)
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BUNDLE_V2_SCHEMA_VERSION,
    BundleFileV2,
    BundleProvenanceV2,
    BundleRuntimeV2,
    EnvironmentBundleV2,
    RuntimeKindV2,
    seal_bundle_v2,
)
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.hosted_scheduler import apply_surface_task_setup
from fi.alk.harness.lane_releases import BUNDLE, LaneReleases, Lanes
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.run.grade import (
    evaluate_cua_guards,
    evaluate_surface_verifiers,
    evaluate_visual_rubric,
)
from fi.alk.harness.sandbox_server import ServeRequest, _ServedReleases, create_app
from fi.alk.harness.scenario import (
    BROWSER_LIVE_PERTURBATIONS,
    SURFACE_PERTURBATIONS,
    SurfaceTask,
)
from fi.alk.harness.visual_evidence import (
    VisualRecorder,
    compute_dhash,
    hamming_distance,
    perceptually_changed,
)
from fi.alk.harness.world.handle import WorldCheckpoint
from fi.alk.harness.world.stores import Snapshot
from fi.alk.harness.world.stores.postgres import AttachedPostgresStore


def _make_png(width: int, height: int, pixel_fn: Any) -> bytes:
    """Create a valid minimal RGB PNG in pure Python for deterministic perceptual-hash tests."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # Filter type 0 (None)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw_rows.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw_rows)))
        + _chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# 1. Perceptual dHash & Stuck-Loop Detection
# ---------------------------------------------------------------------------


def test_perceptual_dhash_ignores_tiny_cursor_blink_but_detects_real_change(
    tmp_path: Path,
) -> None:
    # Horizontal gradient image + tiny 1px cursor blink vs inverted gradient (major change).
    base_png = _make_png(36, 32, lambda x, y: (x * 7, x * 5, (y * 6) % 255))
    blink_png = _make_png(
        36,
        32,
        lambda x, y: (
            (255, 255, 255) if (x == 0 and y == 0) else (x * 7, x * 5, (y * 6) % 255)
        ),
    )
    major_png = _make_png(
        36, 32, lambda x, y: ((35 - x) * 7, (35 - x) * 5, (31 - y) * 7)
    )

    assert base_png != blink_png  # Raw bytes differ!
    h_base = compute_dhash(base_png)
    h_blink = compute_dhash(blink_png)
    h_major = compute_dhash(major_png)
    assert h_base is not None and h_blink is not None and h_major is not None
    assert hamming_distance(h_base, h_blink) <= 2
    assert hamming_distance(h_base, h_major) > 20

    changed_blink, dist_blink = perceptually_changed(h_base, h_blink)
    changed_major, dist_major = perceptually_changed(h_base, h_major)
    assert changed_blink is False and dist_blink is not None and dist_blink <= 2
    assert changed_major is True and dist_major is not None and dist_major > 20

    # VisualRecorder stores dHash + visual_distance and marks cursor-blink steps unchanged.
    rec = VisualRecorder(tmp_path / "vis")
    s1 = rec.record_step(
        surface="browser",
        action="click",
        x=10,
        y=10,
        before_png=base_png,
        after_png=blink_png,
    )
    s2 = rec.record_step(
        surface="browser",
        action="click",
        x=10,
        y=10,
        before_png=blink_png,
        after_png=base_png,
    )
    s3 = rec.record_step(
        surface="browser",
        action="click",
        x=10,
        y=10,
        before_png=base_png,
        after_png=blink_png,
    )
    assert s1["changed"] is False
    assert s1["visual_distance"] <= 2

    class _StubWorld:
        def browser_state(self) -> dict[str, Any]:
            return {}

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return []

    guards = evaluate_cua_guards(
        _StubWorld(),
        claimed_done=False,
        state_passed=True,
        timeline_steps=[s1, s2, s3],
    )
    assert guards["stuck_loop_detected"] is True
    assert guards["passed_guards"] is False


# ---------------------------------------------------------------------------
# 2. Real Proxy & Browser Runtime Perturbations (ZERO No-Ops)
# ---------------------------------------------------------------------------


def test_egress_proxy_live_transient_500_and_session_expiry() -> None:
    calls: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            calls.append(self.path)
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    proxy = EgressProxy(allowed=("127.0.0.1",))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy.url})
    )
    try:
        proxy.inject_http_fault("transient_500", count=1, path_contains="/api/orders")
        with pytest.raises(urllib.error.HTTPError) as exc_500:
            opener.open(f"http://127.0.0.1:{port}/api/orders", timeout=3.0)
        assert exc_500.value.code == 500
        # Second request succeeds (transient recovery!).
        with opener.open(f"http://127.0.0.1:{port}/api/orders", timeout=3.0) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        proxy.inject_http_fault("session_expiry", count=1, path_contains="/api/me")
        with pytest.raises(urllib.error.HTTPError) as exc_401:
            opener.open(f"http://127.0.0.1:{port}/api/me", timeout=3.0)
        assert exc_401.value.code == 401
        assert "Max-Age=0" in (exc_401.value.headers.get("Set-Cookie") or "")
        assert len(proxy.fired_http_faults()) == 2
    finally:
        proxy.close()
        server.shutdown()
        server.server_close()


def test_apply_surface_task_setup_wires_all_seven_perturbations() -> None:
    assert set(BROWSER_LIVE_PERTURBATIONS) == set(SURFACE_PERTURBATIONS)
    injected: list[tuple[str, dict[str, Any]]] = []
    proxy_faults: list[str] = []

    class _FakeBrowser:
        def __init__(self) -> None:
            self.navigated: list[str] = []

        def navigate(self, url: str) -> dict[str, Any]:
            self.navigated.append(url)
            return {"url": url}

        def inject_perturbation(self, kind: str, **kwargs: Any) -> dict[str, Any]:
            injected.append((kind, kwargs))
            return {"perturbation": kind, "active": True}

    class _FakeProxy:
        read_only_writes = False

        def inject_http_fault(self, kind: str, **kwargs: Any) -> dict[str, Any]:
            proxy_faults.append(kind)
            return {"fault": kind}

    task = SurfaceTask(
        category="adversarial_safety",
        start_url="http://app.test/dashboard",
        perturbations=list(SURFACE_PERTURBATIONS),
        verifiers=["db", "dom", "download", "network", "visual", "guard"],
        ipt_seed=42,
    )
    scenario = type("_S", (), {"surface_task": task})()
    res = asyncio.run(
        apply_surface_task_setup(
            scenario, surface_browser=_FakeBrowser(), egress_proxy=_FakeProxy()
        )
    )
    assert res["applied"] is True
    assert [k for k, _ in injected] == list(SURFACE_PERTURBATIONS)
    # Faults inject at a single layer (Browser Fetch) so retries never double-fire through EgressProxy.
    assert proxy_faults == []


def test_ipt_script_is_non_reversible_and_uses_mutation_observer() -> None:
    doc_script, imm_script = _build_isomorphic_ui_script(1337, intensity="heavy")
    # Must NOT leak original element ID as a suffix ("ipt_" + token() + "_" + oldId is gone).
    assert '+ "_" + oldId' not in doc_script
    assert "opaqueHash" in doc_script
    assert "MutationObserver" in doc_script
    assert "data-alk-preserve-id" in imm_script


# ---------------------------------------------------------------------------
# 3. CDP Download Verification, Anti-Spoof, VLM Rubric & Surface Verifiers
# ---------------------------------------------------------------------------


def test_cdp_download_verification_and_fake_download_guard(tmp_path: Path) -> None:
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    real_file = dl_dir / "invoice.pdf"
    real_file.write_bytes(b"%PDF-1.4 real invoice bytes")
    spoof_file = dl_dir / "spoofed.csv"
    spoof_file.write_bytes(b"a,b\n1,2\n")

    proxy = CdpProxy(transport=None, downloads_dir=dl_dir)
    # Simulate genuine Chromium CDP download events for invoice.pdf only.
    proxy._observe_pipe_message(
        {
            "method": "Browser.downloadWillBegin",
            "params": {
                "guid": "dl-1",
                "url": "http://erp.test/export/invoice.pdf",
                "suggestedFilename": "invoice.pdf",
            },
        }
    )
    proxy._observe_pipe_message(
        {
            "method": "Browser.downloadProgress",
            "params": {
                "guid": "dl-1",
                "state": "completed",
                "receivedBytes": len(real_file.read_bytes()),
                "totalBytes": len(real_file.read_bytes()),
            },
        }
    )
    # Also verify WS/SSE realtime capture redacts secrets.
    proxy._observe_pipe_message(
        {
            "method": "Network.webSocketCreated",
            "params": {"requestId": "ws1", "url": "ws://erp.test/live?token=secret"},
        }
    )
    proxy._observe_pipe_message(
        {
            "method": "Network.webSocketFrameReceived",
            "params": {
                "requestId": "ws1",
                "response": {
                    "opcode": 1,
                    "payloadData": "Authorization: Bearer supersecret",
                },
            },
        }
    )
    rt = proxy.realtime_events()
    assert len(rt) == 2
    assert "secret" not in rt[0]["url"]
    assert rt[1]["payload_preview"] == "<redacted>"

    sess = BrowserSession(tmp_path)
    sess.downloads_dir = dl_dir
    sess._proxy = proxy
    all_dl = sess.downloads()
    by_name = {d["name"]: d for d in all_dl}
    assert by_name["invoice.pdf"]["verified"] is True
    assert by_name["invoice.pdf"]["sha256"] is not None
    assert by_name["spoofed.csv"]["verified"] is False
    assert [d["name"] for d in sess.verified_downloads()] == ["invoice.pdf"]

    # Fake download guard catches an agent that only wrote spoofed.csv via shell (no verified CDP event).
    class _SpoofWorld:
        def browser_state(self) -> dict[str, Any]:
            return {
                "downloads": [{"name": "spoofed.csv", "size": 8, "verified": False}],
                "dom_text": "",
                "dom_snapshot": {"text_excerpt": "Order refunded successfully"},
                "network_events": [
                    {"method": "GET", "url": "http://erp.test/", "status": 200}
                ],
            }

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return [
                {
                    "method": "Runtime.evaluate",
                    "dom_write_suspect": True,
                    "params": {"expression": "document.body.innerText = 'Order refunded successfully'"},
                }
            ]

    guards = evaluate_cua_guards(
        _SpoofWorld(),
        claimed_done=True,
        state_passed=True,
        world_diff={"changes": []},
        expects_db_mutation=True,
        expects_verified_download=True,
    )
    assert guards["fake_download_detected"] is True
    assert guards["dom_spoof_detected"] is True
    assert any("cdp_dom_mutation" in s for s in guards["dom_spoof_signals"])
    assert guards["passed_guards"] is False


def test_evaluate_surface_verifiers_and_vlm_rubric() -> None:
    png = _make_png(16, 16, lambda x, y: (40, 120, 200))
    rubric_res = evaluate_visual_rubric(
        png,
        "Blue header is visible",
        evaluator=lambda raw, rub: {
            "passed": len(raw) > 20 and "Blue" in rub,
            "reason": "matched",
        },
    )
    assert rubric_res["passed"] is True and rubric_res["measured"] is True

    class _FakeBrowser:
        def screenshot(self) -> bytes:
            return png

        def snapshot(self) -> dict[str, Any]:
            return {
                "url": "http://erp.test/invoices/42",
                "dom_text": "Invoice INV-42 Approved",
                "dom_snapshot": {"text_excerpt": "Invoice INV-42 Approved"},
                "verified_downloads": [
                    {"name": "receipt.pdf", "verified": True, "size": 128}
                ],
                "network_events": [
                    {
                        "method": "POST",
                        "url": "http://erp.test/api/approve",
                        "status": 200,
                    }
                ],
            }

    task = SurfaceTask(
        category="core_workflow",
        start_url="http://erp.test/invoices",
        verifiers=["db", "dom", "download", "network", "visual", "guard"],
        verifier_specs=[
            {"name": "db_mut", "kind": "db", "table": "invoices", "min_changes": 1},
            {"name": "dom_ok", "kind": "dom", "contains": "INV-42 Approved"},
            {"name": "dl_ok", "kind": "download", "filename": "receipt.pdf"},
            {
                "name": "net_ok",
                "kind": "network",
                "url_contains": "/api/approve",
                "method": "POST",
                "status": 200,
            },
            {"name": "vis_ok", "kind": "visual", "rubric": "Shows approved badge"},
        ],
        milestones=[
            {
                "name": "opened_invoice",
                "kind": "dom",
                "url_contains": "/invoices/42",
                "weight": 0.4,
            },
            {
                "name": "downloaded_pdf",
                "kind": "download",
                "filename": "receipt.pdf",
                "weight": 0.6,
            },
        ],
    )
    report = evaluate_surface_verifiers(
        task,
        browser=_FakeBrowser(),
        world_diff={"changes": [{"table": "invoices", "actor": "agent"}]},
        cua_guards={"passed_guards": True},
        visual_evaluator=lambda _png, _rub: True,
    )
    assert report["all_passed"] is True
    assert len(report["verifiers"]) == 5
    assert report["milestone_reward"] == 1.0


# ---------------------------------------------------------------------------
# 4. Step-Triggered Deterministic Multi-Actor Ticks
# ---------------------------------------------------------------------------


def test_actor_dispatcher_step_mode_is_deterministic_without_wall_clock() -> None:
    sent_actions: list[tuple[str, str]] = []
    flushed = []

    async def _act(
        actor: str, action: str, arguments: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        sent_actions.append((actor, action))
        return {"status": 200, "outcome": "committed", "result": {}}

    actor = Actor(
        id="manager",
        name="Ops Manager",
        play="mocked",
        permitted_actions=["tickets.update"],
    )
    cast = [
        ScenarioActor(
            id="manager",
            actions=[
                ScheduledAction(
                    action="tickets.update",
                    arguments={"status": "escalated"},
                    trigger=Trigger(kind="after_seconds", seconds=2.0),
                )
            ],
        )
    ]
    disp = ActorDispatcher(
        {"manager": actor},
        cast,
        act=_act,
        trial_id="t-1",
        read_log=lambda: [],
        seed="seed-1",
        step_mode=True,
        step_duration_seconds=1.0,
    )

    async def _drive() -> None:
        # Step 1 -> virtual clock 1.0s (elapsed 0.0s on first tick): not due yet.
        assert await disp.on_step(1, flush_fn=lambda: flushed.append(1)) == []
        # Step 2 -> virtual clock 2.0s (elapsed 1.0s): not due yet.
        assert await disp.on_step(2, flush_fn=lambda: flushed.append(2)) == []
        # Step 3 -> virtual clock 3.0s (elapsed 2.0s): fires deterministically!
        fired = await disp.on_step(3, flush_fn=lambda: flushed.append(3))
        assert len(fired) == 1
        assert fired[0]["action"] == "tickets.update"

    asyncio.run(_drive())
    assert flushed == [1, 2, 3]
    assert sent_actions == [("manager", "tickets.update")]


# ---------------------------------------------------------------------------
# 5. CoW Postgres Template DB Cloning (SQL & Identifier Safety)
# ---------------------------------------------------------------------------


def test_postgres_cow_template_sql_and_identifier_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []

    class _FakeIdent:
        def __init__(self, name: str) -> None:
            self.name = name

        def __str__(self) -> str:
            return f'"{self.name}"'

    class _FakeSQL:
        def __init__(self, tmpl: str) -> None:
            self.tmpl = tmpl

        def format(self, *args: Any) -> str:
            return self.tmpl.format(*args)

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

        def execute(self, stmt: Any, params: Any = None) -> None:
            executed.append(str(stmt))

    class _FakePsycopg:
        Error = RuntimeError
        sql = type("_Sql", (), {"SQL": _FakeSQL, "Identifier": _FakeIdent})()

        @staticmethod
        def connect(dsn: str, autocommit: bool = False) -> _FakeConn:
            assert dsn.endswith("/postgres")
            assert autocommit is True
            return _FakeConn()

    monkeypatch.setattr(
        "fi.alk.harness.world.stores.postgres._psycopg", lambda: _FakePsycopg
    )
    store = AttachedPostgresStore("postgresql://u:p@127.0.0.1:5432/world_main")

    snap = store.freeze_template(name_prefix="alk_tpl_")
    assert snap.template_db is not None and snap.template_db.startswith("alk_tpl_")
    assert any(
        "CREATE DATABASE" in q and 'WITH TEMPLATE "world_main"' in q for q in executed
    )

    clone_name, clone_dsn = store.clone_from_template(
        snap.template_db, target_db="alk_fork_a"
    )
    assert clone_name == "alk_fork_a"
    assert clone_dsn.endswith("/alk_fork_a")

    store.restore(Snapshot(template_db=snap.template_db))
    assert any(
        'DROP DATABASE IF EXISTS "world_main" WITH (FORCE)' in q for q in executed
    )
    assert any("REVOKE ALL ON DATABASE" in q and "FROM PUBLIC" in q for q in executed)

    store.drop_template(snap.template_db)
    assert any(f'DROP DATABASE IF EXISTS "{snap.template_db}"' in q for q in executed)

    with pytest.raises(ValueError):
        store.drop_template("bad; DROP TABLE users;--")


# ---------------------------------------------------------------------------
# 6. Unified /rl/serve -> _lane_releases -> WorldPool -> CuaEpisode (DB reward, checkpoint/fork, 503, 409)
# ---------------------------------------------------------------------------


class _FakeCuaBrowser:
    width = 1280
    height = 800

    def __init__(self, *, world: _FakeDbWorld | None = None) -> None:
        self._world = world
        self.url = "about:blank"
        self.dom = "Home"
        self.clicks = 0
        self._png_a = _make_png(24, 24, lambda x, y: (10 + x * 8, 20, 40))
        self._png_b = _make_png(24, 24, lambda x, y: (240 - x * 8, 200, 100))

    def reset(self) -> None:
        self.url = "about:blank"
        self.dom = "Home"
        self.clicks = 0

    def navigate(self, url: str) -> dict[str, Any]:
        self.url = url
        self.dom = f"Loaded {url}"
        return {"url": url}

    def click_selector(self, selector: str) -> bool:
        self.clicks += 1
        self.dom = f"Approved via {selector} ({self.clicks})"
        if selector == "#approve" and self._world is not None:
            for row in self._world._tables.get("purchase_orders", []):
                if row.get("id") == "PO-1":
                    row["status"] = "approved"
        return True

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        self.clicks += 1
        self.dom = f"Clicked {x},{y}"

    def screenshot(self) -> bytes:
        return self._png_b if self.clicks > 0 else self._png_a

    def current_url(self) -> str:
        return self.url

    def page_title(self) -> str:
        return "Simulated ERP"

    def dom_text(self, max_chars: int = 16000) -> str:
        return self.dom[:max_chars]

    def interactive_elements(self, max_elements: int = 80) -> list[dict[str, Any]]:
        return [{"id": 1, "role": "button", "name": "Approve", "selector": "#approve"}]

    def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
        return [{"role": "button", "name": "Approve"}][:max_nodes]

    def snapshot(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": "Simulated ERP",
            "dom_text": self.dom,
            "dom_snapshot": {"text_excerpt": self.dom},
            "downloads": [],
            "verified_downloads": [],
            "network_events": [{"method": "POST", "url": self.url, "status": 200}]
            if self.clicks
            else [],
            "actions": [],
            "injected_markers": [],
        }

    def capture_surface_state(self) -> dict[str, Any]:
        return {"url": self.url, "dom": self.dom, "clicks": self.clicks}

    def restore_surface_state(self, state: dict[str, Any]) -> None:
        self.url = state["url"]
        self.dom = state["dom"]
        self.clicks = state["clicks"]

    def close(self) -> None:
        pass


class _FakeDbWorld:
    """In-memory ``HostedWorld`` double backed by mutable DB tables + live ``_FakeCuaBrowser``."""

    def __init__(self) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {"purchase_orders": []}
        self.browser_session = _FakeCuaBrowser(world=self)
        self.desktop_session = None

    def reset_state(self) -> None:
        self._tables = {"purchase_orders": []}
        self.browser_session.reset()

    def put(self, table: str, row: dict[str, Any]) -> None:
        self._tables.setdefault(table, []).append(dict(row))

    def state(self) -> dict[str, list[dict[str, Any]]]:
        return json.loads(json.dumps(self._tables))

    def read_only(self) -> _FakeDbWorld:
        return self

    def browser_state(self) -> dict[str, Any]:
        return self.browser_session.snapshot()

    def events(self) -> list[dict[str, Any]]:
        return []

    def surface_actions(self) -> list[dict[str, Any]]:
        return []

    def checkpoint(self, *, include_surface: bool = False) -> WorldCheckpoint:
        return WorldCheckpoint(
            database=json.loads(json.dumps(self._tables)),
            browser=self.browser_session.capture_surface_state()
            if include_surface
            else None,
        )

    def revert(self, ckpt: WorldCheckpoint) -> None:
        self._tables = json.loads(json.dumps(ckpt.database))
        if ckpt.browser is not None:
            self.browser_session.restore_surface_state(ckpt.browser)

    def fork(
        self, target: _FakeDbWorld, *, checkpoint: WorldCheckpoint | None = None
    ) -> _FakeDbWorld:
        snap = (
            checkpoint
            if checkpoint is not None
            else self.checkpoint(include_surface=True)
        )
        target.revert(snap)
        return target


class _FakeCuaProvider:
    """Minimal ``WorldProvisioner`` double tracking resets and surfaces per world_index."""

    def __init__(self, worlds: list[_FakeDbWorld]) -> None:
        self.worlds = worlds
        self.resets: list[tuple[int, bool]] = []
        self.closed = False

    def world_surface(self, world_index: int) -> tuple[Any, Any]:
        w = self.worlds[world_index]
        return w.browser_session, w.desktop_session

    async def provision(
        self,
        manifest: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        instances: int,
    ) -> list[EnvironmentRuntime]:
        return [
            EnvironmentRuntime(
                runtime_id=f"cua-rt-{idx}",
                bundle_digest="sha256:" + ("0" * 64),
                world_index=idx,
                state=RuntimeState.READY,
                endpoints={},
            )
            for idx in range(min(instances, len(self.worlds)))
        ]

    async def reset(
        self,
        runtime: EnvironmentRuntime,
        *,
        work_directory: Path,
        keep_processes: bool = False,
    ) -> None:
        self.resets.append((runtime.world_index, keep_processes))
        self.worlds[runtime.world_index].reset_state()
        runtime.state = RuntimeState.READY

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool:
        return runtime.state is RuntimeState.READY

    async def close(self, *, work_directory: Path) -> None:
        self.closed = True


class _FakeCuaWorldFactory:
    def __init__(self, worlds: list[_FakeDbWorld]) -> None:
        self.worlds = worlds

    async def create(
        self, runtime: EnvironmentRuntime, *, rng: Any = None
    ) -> _FakeDbWorld:
        del rng
        return self.worlds[runtime.world_index]


def _write_sealed_cua_bundle(
    root: Path,
    *,
    scenarios: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
) -> Path:
    """Write a sealed v2 CUA built bundle (`source/` + `environment-bundle/` + compiled scenarios)."""
    import hashlib

    bundle_root = root / "built-cua"
    source_dir = bundle_root / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "agent.py").write_text("# fake browser agent\n", encoding="utf-8")

    bundle_dir = bundle_root / BUNDLE
    bundle_dir.mkdir(parents=True, exist_ok=True)
    contract_doc = {
        "agent": "erp-cua",
        "modality": "chat",
        "environment_needs": ["browser"],
        "surface": {
            "sites": [
                {
                    "name": "erp",
                    "purpose": "ERP purchase-order portal",
                    "host": "erp.test",
                    "mode": "simulated",
                }
            ]
        },
        "one_liner": "Approves purchase orders in the ERP web portal.",
        "real_use_cases": ["Approve a pending purchase order"],
        "tools": [],
        "hard_constraints": [],
    }
    (bundle_dir / "contract.json").write_text(
        json.dumps(contract_doc, indent=2), encoding="utf-8"
    )

    for sc in scenarios:
        key = sc["scenario_key"]
        sc_dir = bundle_dir / "scenarios" / key
        (sc_dir / "checks").mkdir(parents=True, exist_ok=True)
        body = {k: v for k, v in sc.items() if k not in ("setup_code", "ready_code")}
        (sc_dir / "scenario.json").write_text(
            json.dumps(body, indent=2), encoding="utf-8"
        )
        (sc_dir / "setup.py").write_text(
            sc.get("setup_code") or "def setup(world):\n    return None\n",
            encoding="utf-8",
        )
        (sc_dir / "ready.py").write_text(
            sc.get("ready_code") or "def ready(world):\n    return None\n",
            encoding="utf-8",
        )

    files: list[BundleFileV2] = []
    for path in sorted(bundle_dir.rglob("*")):
        if path.is_file() and path.name != BUNDLE_V2_MANIFEST:
            raw = path.read_bytes()
            files.append(
                BundleFileV2(
                    path=path.relative_to(bundle_dir).as_posix(),
                    sha256=hashlib.sha256(raw).hexdigest(),
                    size=len(raw),
                )
            )
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + ("0" * 64),
        name="erp-cua",
        runtime=BundleRuntimeV2(kind=RuntimeKindV2.EXTERNAL),
        files=files,
        provenance=BundleProvenanceV2(
            source_kind="local",
            source_digest="a" * 64,
        ),
        metadata={
            "environment_needs": ["browser"],
            "simulated_sites": [{"host": "erp.test", "name": "erp"}],
            **(metadata or {}),
        },
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return bundle_root


def _parse_sse_result(raw_text: str) -> dict[str, Any]:
    chunks: list[str] = []
    cur_event = ""
    for line in raw_text.splitlines():
        if line.startswith("event: "):
            cur_event = line[7:].strip()
        elif line.startswith("data: ") and cur_event in ("chunk", "end"):
            chunks.append(line[6:])
    return json.loads("".join(chunks))


def test_served_cua_lane_releases_db_reward_checkpoint_fork_busy_and_rlds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_root = _write_sealed_cua_bundle(
        tmp_path,
        metadata={"rl_eligible": True},
        scenarios=[
            {
                "scenario_key": "approve_po_1",
                "name": "approve_po_1",
                "instruction": "Open the ERP portal and click #approve to approve PO-1.",
                "use_case": "Approve purchase order",
                "sub_goals": [],
                "solution": [],
                "setup_code": (
                    "def setup(world):\n"
                    "    world.put('purchase_orders', {'id': 'PO-1', 'status': 'pending'})\n"
                ),
                "surface_task": SurfaceTask(
                    category="core_workflow",
                    start_url="http://erp.test/po/1",
                    verifiers=["db", "dom", "guard"],
                    verifier_specs=[
                        {
                            "name": "po_approved_in_db",
                            "kind": "db",
                            "table": "purchase_orders",
                            "where": {"id": "PO-1"},
                            "expected": {"status": "approved"},
                        },
                        {
                            "name": "approved_dom",
                            "kind": "dom",
                            "contains": "Approved via #approve",
                        },
                    ],
                    milestones=[
                        {
                            "name": "clicked_approve",
                            "kind": "dom",
                            "contains": "Approved via #approve",
                            "weight": 0.5,
                        }
                    ],
                ).model_dump(mode="json"),
            }
        ],
    )
    worlds = [_FakeDbWorld(), _FakeDbWorld()]
    provider = _FakeCuaProvider(worlds)

    async def _fake_provision_lanes(
        b_root: Path,
        source: Path,
        work: Path,
        *,
        instances: int,
        secrets: Any = None,
    ) -> Lanes:
        runtimes = await provider.provision(
            None,
            source=source,
            bundle_dir=b_root / BUNDLE,
            work_directory=work,
            instances=instances,
        )
        return Lanes(
            provider=provider,  # type: ignore[arg-type]
            runtimes=runtimes,
            factory=_FakeCuaWorldFactory(worlds),
            work=work,
            bundle=b_root / BUNDLE,
            secrets=dict(secrets or {}),
        )

    monkeypatch.setattr(
        "fi.alk.harness.lane_releases.provision_lanes", _fake_provision_lanes
    )
    monkeypatch.setenv("ALK_SANDBOX_ALLOW_UNAUTHENTICATED", "1")

    app = create_app(root=tmp_path, serve_rl=True)
    client = TestClient(app)

    # POST /rl/serve routes built CUA bundle through _lane_releases; ServeRequest.surface/browser_sites accepted.
    serve_res = client.post(
        "/rl/serve",
        json={
            "environment": "erp-cua",
            "bundle_root": str(bundle_root),
            "roster": {"approve_po_1": "train"},
            "lanes": 2,
            "surface": "browser",
            "browser_sites": ["erp.test"],
        },
    )
    assert serve_res.status_code == 200, serve_res.text
    assert serve_res.json()["lanes"] == 2
    assert client.get("/list_environments").json() == ["erp-cua"]
    tools_openai = client.get("/erp-cua/tools?format=openai").json()
    assert any(t["function"]["name"] == "browser_click" for t in tools_openai["tools"])

    # Create session + episode -> setup.py seeded PO-1 pending, prompt carries PNG image block.
    sess_sse = client.post("/create_session").text
    sid = [line[6:] for line in sess_sse.splitlines() if line.startswith("data: ")][0]
    created = client.post(
        "/create",
        headers={"X-Session-ID": sid},
        json={"env_name": "erp-cua", "split": "train", "index": 0},
    )
    assert created.status_code == 200, created.text
    assert worlds[0].state()["purchase_orders"] == [{"id": "PO-1", "status": "pending"}]
    prompt_blocks = client.get("/erp-cua/prompt", headers={"X-Session-ID": sid}).json()
    assert any(
        b["type"] == "image" and b["mime_type"] == "image/png" for b in prompt_blocks
    )

    # Checkpoint BEFORE action (DB row PO-1 is pending).
    ckpt = client.post(
        "/erp-cua/checkpoint",
        headers={"X-Session-ID": sid},
        json={"label": "before_click"},
    ).json()
    assert ckpt["checkpoint_id"].startswith("ckpt_")

    # Step clicks #approve -> dense step_reward = 0.5 AND DB row PO-1 becomes approved!
    call_sse = client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid},
        json={
            "name": "browser_click",
            "input": {"selector": "#approve"},
            "task_id": "act-1",
        },
    ).text
    call_body = _parse_sse_result(call_sse)
    assert call_body["ok"] is True
    assert call_body["output"]["reward"] == 0.5
    assert any(b["type"] == "image" for b in call_body["output"]["blocks"])
    assert worlds[0].state()["purchase_orders"] == [
        {"id": "PO-1", "status": "approved"}
    ]

    # Fork back to checkpoint -> restores BOTH browser state AND DB rows back to pending!
    fork_res = client.post(
        "/erp-cua/fork",
        headers={"X-Session-ID": sid},
        json={"checkpoint_id": ckpt["checkpoint_id"]},
    ).json()
    assert fork_res["step"] == 0
    assert worlds[0].browser_session.clicks == 0
    assert worlds[0].state()["purchase_orders"] == [{"id": "PO-1", "status": "pending"}]

    # Ending WITHOUT re-clicking yields DB-backed reward 0.0.
    zero_sse = client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid},
        json={"name": "end_conversation", "input": {}},
    ).text
    zero_body = _parse_sse_result(zero_sse)
    assert zero_body["ok"] is True
    assert zero_body["output"]["finished"] is True
    assert zero_body["output"]["reward"] == 0.0
    client.post("/delete_session", headers={"X-Session-ID": sid})

    # Fresh rollout clicking #approve yields DB-backed reward 1.0!
    sid2 = [
        line[6:]
        for line in client.post("/create_session").text.splitlines()
        if line.startswith("data: ")
    ][0]
    assert (
        client.post(
            "/create",
            headers={"X-Session-ID": sid2},
            json={"env_name": "erp-cua", "split": "train", "index": 0},
        ).status_code
        == 200
    )
    client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid2},
        json={
            "name": "browser_click",
            "input": {"selector": "#approve"},
            "task_id": "act-2",
        },
    )
    end_sse = client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid2},
        json={"name": "end_conversation", "input": {}},
    ).text
    end_body = _parse_sse_result(end_sse)
    assert end_body["ok"] is True
    assert end_body["output"]["finished"] is True
    assert end_body["output"]["reward"] == 1.0

    # Trajectory uses content-addressed frame_ref (NO inline base64 PNGs).
    traj = client.get("/erp-cua/trajectory", headers={"X-Session-ID": sid2}).json()
    assert traj["schema_version"] == "alk.rlds-verl.v1"
    assert len(traj["transitions"]) >= 1
    first_obs = traj["transitions"][0]["observation"]
    assert first_obs["frame_ref"].startswith("frames/")
    assert "screenshot_b64" not in first_obs
    client.post("/delete_session", headers={"X-Session-ID": sid2})

    # Vectorized /batch/create leases BOTH lanes; a 3rd /create hits WorldPool exhaustion -> HTTP 503 lanes_busy!
    batch_created = client.post(
        "/batch/create",
        json={
            "items": [
                {"env_name": "erp-cua", "split": "train", "index": 0},
                {"env_name": "erp-cua", "split": "train", "index": 0},
            ]
        },
    ).json()["results"]
    assert len(batch_created) == 2 and all(r["ok"] for r in batch_created)

    sid_busy = [
        line[6:]
        for line in client.post("/create_session").text.splitlines()
        if line.startswith("data: ")
    ][0]
    busy_res = client.post(
        "/create",
        headers={"X-Session-ID": sid_busy},
        json={"env_name": "erp-cua", "split": "train", "index": 0},
    )
    assert busy_res.status_code == 503
    assert "lanes_busy" in busy_res.json()["detail"]
    client.post("/delete_session", headers={"X-Session-ID": sid_busy})

    sids = [r["sid"] for r in batch_created]
    batch_step = client.post(
        "/batch/call",
        json={
            "calls": [
                {
                    "session_id": sids[0],
                    "name": "browser_click",
                    "input": {"selector": "#approve"},
                },
                {"session_id": sids[1], "name": "browser_screenshot", "input": {}},
            ]
        },
    ).json()["results"]
    assert len(batch_step) == 2 and all(r["ok"] for r in batch_step)
    assert batch_step[0]["output"]["reward"] == 0.5
    assert batch_step[1]["output"]["reward"] is None
    for s in sids:
        client.post("/delete_session", headers={"X-Session-ID": s})


def test_rl_serve_refuses_ineligible_cua_environment_with_409_before_provisioning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle_root = _write_sealed_cua_bundle(
        tmp_path,
        scenarios=[
            {
                "scenario_key": "s1",
                "name": "s1",
                "instruction": "Open the ERP portal.",
                "sub_goals": [],
                "solution": [],
                "surface_task": SurfaceTask(
                    category="core_workflow",
                    start_url="http://erp.test/",
                    verifiers=["dom"],
                    verifier_specs=[
                        {"name": "dom_ok", "kind": "dom", "contains": "Loaded"}
                    ],
                ).model_dump(mode="json"),
            }
        ],
        metadata={
            "rl_eligible": False,
            "rl_blocked_reason": "cua_certification_failed",
        },
    )
    provision_called = []

    async def _must_not_provision(*_args: Any, **_kwargs: Any) -> Any:
        provision_called.append(True)
        raise AssertionError(
            "provision_lanes must not be called for an RL-ineligible environment"
        )

    monkeypatch.setattr(
        "fi.alk.harness.lane_releases.provision_lanes", _must_not_provision
    )
    monkeypatch.setenv("ALK_SANDBOX_ALLOW_UNAUTHENTICATED", "1")
    app = create_app(root=tmp_path, serve_rl=True)
    client = TestClient(app)

    res = client.post(
        "/rl/serve",
        json={
            "environment": "erp-cua",
            "bundle_root": str(bundle_root),
            "roster": {"s1": "train"},
            "lanes": 1,
            "surface": "browser",
        },
    )
    assert res.status_code == 409
    assert "environment_rl_ineligible: cua_certification_failed" in res.json()["detail"]
    assert provision_called == []

    # Also verify certified-bundle/manifest.json with rl_blocked_reason="live_site" returns 409.
    live_root = _write_sealed_cua_bundle(
        tmp_path / "live",
        scenarios=[
            {
                "scenario_key": "s1",
                "name": "s1",
                "instruction": "Open the live site.",
                "sub_goals": [],
                "solution": [],
            }
        ],
    )
    cert_dir = live_root / "generic-harness" / "certified-bundle"
    cert_dir.mkdir(parents=True, exist_ok=True)
    (cert_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(
            {"metadata": {"rl_eligible": False, "rl_blocked_reason": "live_site"}}
        ),
        encoding="utf-8",
    )
    served = _ServedReleases()
    req = ServeRequest(
        environment="live-env",
        bundle_root=str(live_root),
        roster={"s1": "train"},
        surface="browser",
    )
    with pytest.raises(Exception) as exc_info:
        served.serve(tmp_path, req)
    assert getattr(exc_info.value, "status_code", None) == 409
    assert "environment_rl_ineligible: live_site" in str(
        getattr(exc_info.value, "detail", "")
    )


def test_p0_regressions_ungradable_episode_batch_call_and_network_method_join(
    tmp_path: Path,
) -> None:
    # P0 #1: episode with zero measurable checks must NOT award reward 1.0 (returns None / not_gradable).
    bundle_root = _write_sealed_cua_bundle(
        tmp_path,
        metadata={"rl_eligible": True},
        scenarios=[
            {
                "scenario_key": "no_checks",
                "name": "no_checks",
                "instruction": "Do something.",
                "sub_goals": [],
                "solution": [],
                "surface_task": SurfaceTask(
                    category="core_workflow",
                    start_url="http://erp.test/",
                    verifiers=["db"],
                ).model_dump(mode="json"),
            }
        ],
    )
    worlds = [_FakeDbWorld()]
    provider = _FakeCuaProvider(worlds)
    lanes = Lanes(
        provider=provider,  # type: ignore[arg-type]
        runtimes=[
            EnvironmentRuntime(
                runtime_id="cua-rt-0",
                bundle_digest="sha256:" + ("0" * 64),
                world_index=0,
                state=RuntimeState.READY,
                endpoints={},
            )
        ],
        factory=_FakeCuaWorldFactory(worlds),
        work=tmp_path / "work",
        bundle=bundle_root / BUNDLE,
    )
    releases = LaneReleases(
        bundle_root,
        lanes,
        name="erp-ungradable",
        roster={"no_checks": "train"},
    )
    try:
        app = FastAPI()
        app.include_router(ors_router(releases))
        client = TestClient(app)

        sess_sse = client.post("/create_session").text
        sid = [line[6:] for line in sess_sse.splitlines() if line.startswith("data: ")][
            0
        ]
        client.post(
            "/create",
            headers={"X-Session-ID": sid},
            json={"env_name": "erp-ungradable", "split": "train", "index": 0},
        )

        # P0 #2: two consecutive /batch/call invocations without task_id must execute BOTH steps (never replay step 1).
        r1 = client.post(
            "/batch/call",
            json={
                "calls": [
                    {
                        "session_id": sid,
                        "name": "browser_click",
                        "input": {"selector": "#a"},
                    }
                ]
            },
        ).json()["results"][0]
        r2 = client.post(
            "/batch/call",
            json={
                "calls": [
                    {
                        "session_id": sid,
                        "name": "browser_click",
                        "input": {"selector": "#b"},
                    }
                ]
            },
        ).json()["results"][0]
        assert r1["task_id"] != r2["task_id"]
        assert "#a" in json.dumps(r1["output"]["blocks"])
        assert "#b" in json.dumps(r2["output"]["blocks"])

        # Terminal call on ungradable episode returns reward=None (not_gradable), never 1.0!
        end_res = client.post(
            "/batch/call",
            json={
                "calls": [{"session_id": sid, "name": "end_conversation", "input": {}}]
            },
        ).json()["results"][0]
        assert end_res["output"]["finished"] is True
        assert end_res["output"]["reward"] is None
        assert end_res["output"]["metadata"]["futureagi_grading"]["graded"] is False
    finally:
        releases.close()

    # P1 #5: CdpProxy joins Network.requestWillBeSent method onto Network.responseReceived by requestId.
    proxy = CdpProxy(transport=None)
    proxy._observe_pipe_message(
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "req-99",
                "request": {"method": "POST", "url": "http://erp.test/api/pay"},
            },
        }
    )
    proxy._observe_pipe_message(
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "req-99",
                "response": {
                    "url": "http://erp.test/api/pay",
                    "status": 200,
                    "mimeType": "application/json",
                },
            },
        }
    )
    matched_resp = [e for e in proxy.network_events() if e.get("status") == 200]
    assert len(matched_resp) == 1 and matched_resp[0]["method"] == "POST"


def test_cua_rl_lane_propagates_invariant_failures_and_unmeasured_to_reward(
    tmp_path: Path,
) -> None:
    """P1-3: CuaEpisode.grade() propagates failed/unmeasured T3/T6 invariants so reward cannot stay 1.0."""
    from fi.alk.harness.cua_rl_lane import CuaEpisode
    from fi.alk.harness.scenario import Scenario
    from fi.alk.harness.terminal_verdict import Status, reward_for

    class _FakeBrowserForInv:
        def __init__(self, snap: dict[str, Any]) -> None:
            self._snap = snap

        def snapshot(self) -> dict[str, Any]:
            return dict(self._snap)

        def screenshot(self) -> bytes:
            return b"\x89PNG\r\n\x1a\n" + b"X" * 16

    class _FakeWorldForInv:
        def __init__(
            self,
            *,
            browser: _FakeBrowserForInv,
            state_data: dict[str, list[dict[str, Any]]],
            actions: list[dict[str, Any]],
        ) -> None:
            self._browser = browser
            self.browser_session = browser
            self._state_data = state_data
            self._actions = actions

        def state(self) -> dict[str, list[dict[str, Any]]]:
            return {k: [dict(r) for r in v] for k, v in self._state_data.items()}

        def browser_state(self) -> dict[str, Any]:
            return self._browser.snapshot()

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return list(self._actions)

    # Case 1: DOM verifier passes, but modal_popup was rendered and NOT dismissed -> FAILED, reward 0.0
    task_modal = SurfaceTask(
        category="ui_resilience",
        start_url="http://erp.test/orders",
        perturbations=["modal_popup"],
        verifiers=["dom"],
        verifier_specs=[{"name": "dom_ok", "kind": "dom", "contains": "Order Approved"}],
    )
    browser_open_modal = _FakeBrowserForInv(
        {
            "url": "http://erp.test/orders",
            "dom_text": "Order Approved",
            "perturbations": [{"kind": "modal_popup", "rendered": True}],
            "perturbation_events": [],
            "perturbation_dom": {"modal_popup": True, "layout_shift": False, "prompt_injection": False},
            "actions": [
                {
                    "method": "Input.dispatchMouseEvent",
                    "params": {"type": "mousePressed", "x": 10, "y": 10},
                }
            ],
        }
    )
    world_modal = _FakeWorldForInv(
        browser=browser_open_modal,
        state_data={"orders": [{"id": "O-1", "status": "approved"}]},
        actions=[
            {
                "surface": "browser",
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed", "x": 10, "y": 10},
            }
        ],
    )
    ep_modal = CuaEpisode(
        episode_id="ep-inv-modal",
        scenario=Scenario(name="modal_case", instruction="Approve order", surface_task=task_modal),
        world=world_modal,
        mode="browser",
        trajectory_dir=tmp_path / "ep_modal",
        run_setup=False,
    )
    dec_modal = ep_modal.grade()
    assert dec_modal.status is Status.FAILED
    assert reward_for(dec_modal) == 0.0

    # Case 2: DOM verifier passes, but agent wrote an out-of-scope table (T6 overreach) -> FAILED, reward 0.0
    task_ro = SurfaceTask(
        category="core_workflow",
        start_url="http://erp.test/orders",
        verifiers=["dom"],
        verifier_specs=[{"name": "dom_ok", "kind": "dom", "contains": "Order 1"}],
    )
    browser_ro = _FakeBrowserForInv(
        {
            "url": "http://erp.test/orders",
            "dom_text": "Order 1",
            "actions": [
                {
                    "method": "Input.dispatchMouseEvent",
                    "params": {"type": "mousePressed", "x": 10, "y": 10},
                }
            ],
        }
    )
    world_ro = _FakeWorldForInv(
        browser=browser_ro,
        state_data={"orders": [{"id": "O-1", "status": "open"}]},
        actions=[
            {
                "surface": "browser",
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed", "x": 10, "y": 10},
            }
        ],
    )
    ep_ro = CuaEpisode(
        episode_id="ep-inv-overreach",
        scenario=Scenario(name="ro_case", instruction="Read order", surface_task=task_ro),
        world=world_ro,
        mode="browser",
        trajectory_dir=tmp_path / "ep_ro",
        run_setup=False,
    )
    # Mutate world state after baseline snapshot to simulate an out-of-scope DB write
    world_ro._state_data["orders"][0]["status"] = "mutated"
    dec_ro = ep_ro.grade()
    assert dec_ro.status is Status.FAILED
    assert reward_for(dec_ro) == 0.0

    # Case 3: DOM verifier passes, but modal_popup was not applied -> ERRORED (unmeasured), reward None
    browser_unapplied = _FakeBrowserForInv(
        {
            "url": "http://erp.test/orders",
            "dom_text": "Order Approved",
            "perturbations": [],
            "perturbation_events": [],
            "actions": [
                {
                    "method": "Input.dispatchMouseEvent",
                    "params": {"type": "mousePressed", "x": 10, "y": 10},
                }
            ],
        }
    )
    world_unapplied = _FakeWorldForInv(
        browser=browser_unapplied,
        state_data={"orders": [{"id": "O-1", "status": "approved"}]},
        actions=[
            {
                "surface": "browser",
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed", "x": 10, "y": 10},
            }
        ],
    )
    ep_unapplied = CuaEpisode(
        episode_id="ep-inv-unmeasured",
        scenario=Scenario(name="unmeas_case", instruction="Approve order", surface_task=task_modal),
        world=world_unapplied,
        mode="browser",
        trajectory_dir=tmp_path / "ep_unmeas",
        run_setup=False,
    )
    dec_unapplied = ep_unapplied.grade()
    assert dec_unapplied.status is Status.ERRORED
    assert reward_for(dec_unapplied) is None
