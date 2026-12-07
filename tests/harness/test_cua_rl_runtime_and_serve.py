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
from fi.alk.harness.browser_door import BrowserSession, CdpProxy, _build_isomorphic_ui_script
from fi.alk.harness.cua_rl_lane import (
    CuaLaneReleases,
    CuaTaskSpec,
)
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.hosted_scheduler import apply_surface_task_setup
from fi.alk.harness.openenv_bridge import AlkOpenEnv, OpenEnvHttpServer
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.run.grade import (
    evaluate_cua_guards,
    evaluate_surface_verifiers,
    evaluate_visual_rubric,
)
from fi.alk.harness.sandbox_server import ServeRequest, _ServedReleases
from fi.alk.harness.scenario import BROWSER_LIVE_PERTURBATIONS, SURFACE_PERTURBATIONS, SurfaceTask
from fi.alk.harness.visual_evidence import (
    VisualRecorder,
    compute_dhash,
    hamming_distance,
    perceptually_changed,
)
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


def test_perceptual_dhash_ignores_tiny_cursor_blink_but_detects_real_change(tmp_path: Path) -> None:
    # Horizontal gradient image + tiny 1px cursor blink vs inverted gradient (major change).
    base_png = _make_png(36, 32, lambda x, y: (x * 7, x * 5, (y * 6) % 255))
    blink_png = _make_png(
        36,
        32,
        lambda x, y: (255, 255, 255) if (x == 0 and y == 0) else (x * 7, x * 5, (y * 6) % 255),
    )
    major_png = _make_png(36, 32, lambda x, y: ((35 - x) * 7, (35 - x) * 5, (31 - y) * 7))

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
    s1 = rec.record_step(surface="browser", action="click", x=10, y=10, before_png=base_png, after_png=blink_png)
    s2 = rec.record_step(surface="browser", action="click", x=10, y=10, before_png=blink_png, after_png=base_png)
    s3 = rec.record_step(surface="browser", action="click", x=10, y=10, before_png=base_png, after_png=blink_png)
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
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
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
        apply_surface_task_setup(scenario, surface_browser=_FakeBrowser(), egress_proxy=_FakeProxy())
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
        {"method": "Network.webSocketCreated", "params": {"requestId": "ws1", "url": "ws://erp.test/live?token=secret"}}
    )
    proxy._observe_pipe_message(
        {
            "method": "Network.webSocketFrameReceived",
            "params": {"requestId": "ws1", "response": {"opcode": 1, "payloadData": "Authorization: Bearer supersecret"}},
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
                "network_events": [{"method": "GET", "url": "http://erp.test/", "status": 200}],
            }

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return []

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
    assert "dom_claims_without_network_or_db" in guards["dom_spoof_signals"]
    assert guards["passed_guards"] is False


def test_evaluate_surface_verifiers_and_vlm_rubric() -> None:
    png = _make_png(16, 16, lambda x, y: (40, 120, 200))
    rubric_res = evaluate_visual_rubric(
        png,
        "Blue header is visible",
        evaluator=lambda raw, rub: {"passed": len(raw) > 20 and "Blue" in rub, "reason": "matched"},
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
                "verified_downloads": [{"name": "receipt.pdf", "verified": True, "size": 128}],
                "network_events": [{"method": "POST", "url": "http://erp.test/api/approve", "status": 200}],
            }

    task = SurfaceTask(
        category="core_workflow",
        start_url="http://erp.test/invoices",
        verifiers=["db", "dom", "download", "network", "visual", "guard"],
        verifier_specs=[
            {"name": "db_mut", "kind": "db", "table": "invoices", "min_changes": 1},
            {"name": "dom_ok", "kind": "dom", "contains": "INV-42 Approved"},
            {"name": "dl_ok", "kind": "download", "filename": "receipt.pdf"},
            {"name": "net_ok", "kind": "network", "url_contains": "/api/approve", "method": "POST", "status": 200},
            {"name": "vis_ok", "kind": "visual", "rubric": "Shows approved badge"},
        ],
        milestones=[
            {"name": "opened_invoice", "kind": "dom", "url_contains": "/invoices/42", "weight": 0.4},
            {"name": "downloaded_pdf", "kind": "download", "filename": "receipt.pdf", "weight": 0.6},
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

    async def _act(actor: str, action: str, arguments: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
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


def test_postgres_cow_template_sql_and_identifier_guard(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr("fi.alk.harness.world.stores.postgres._psycopg", lambda: _FakePsycopg)
    store = AttachedPostgresStore("postgresql://u:p@127.0.0.1:5432/world_main")

    snap = store.freeze_template(name_prefix="alk_tpl_")
    assert snap.template_db is not None and snap.template_db.startswith("alk_tpl_")
    assert any("CREATE DATABASE" in q and 'WITH TEMPLATE "world_main"' in q for q in executed)

    clone_name, clone_dsn = store.clone_from_template(snap.template_db, target_db="alk_fork_a")
    assert clone_name == "alk_fork_a"
    assert clone_dsn.endswith("/alk_fork_a")

    store.restore(Snapshot(template_db=snap.template_db))
    assert any('DROP DATABASE IF EXISTS "world_main" WITH (FORCE)' in q for q in executed)
    assert any('REVOKE ALL ON DATABASE' in q and 'FROM PUBLIC' in q for q in executed)

    store.drop_template(snap.template_db)
    assert any(f'DROP DATABASE IF EXISTS "{snap.template_db}"' in q for q in executed)

    with pytest.raises(ValueError):
        store.drop_template("bad; DROP TABLE users;--")


# ---------------------------------------------------------------------------
# 6. Unified /rl/serve + ORS Multimodal Browser CUA Lanes, Checkpoints, Fork, Batch & RLDS
# ---------------------------------------------------------------------------


class _FakeCuaBrowser:
    width = 1280
    height = 800

    def __init__(self) -> None:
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

    def snapshot(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": "Simulated ERP",
            "dom_text": self.dom,
            "dom_snapshot": {"text_excerpt": self.dom},
            "downloads": [],
            "verified_downloads": [],
            "network_events": [{"method": "POST", "url": self.url, "status": 200}] if self.clicks else [],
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


def _parse_sse_result(raw_text: str) -> dict[str, Any]:
    chunks: list[str] = []
    cur_event = ""
    for line in raw_text.splitlines():
        if line.startswith("event: "):
            cur_event = line[7:].strip()
        elif line.startswith("data: ") and cur_event in ("chunk", "end"):
            chunks.append(line[6:])
    return json.loads("".join(chunks))


def test_unified_ors_cua_lane_multimodal_checkpoint_fork_batch_and_rlds(tmp_path: Path) -> None:
    lanes = [_FakeCuaBrowser(), _FakeCuaBrowser()]
    task = CuaTaskSpec(
        task_id="approve_po_1",
        prompt="Open the ERP portal and click #approve.",
        split="train",
        start_url="http://erp.test/po/1",
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url="http://erp.test/po/1",
            verifiers=["dom", "guard"],
            verifier_specs=[{"name": "approved", "kind": "dom", "contains": "Approved via #approve"}],
            milestones=[{"name": "clicked_approve", "kind": "dom", "contains": "Approved via #approve", "weight": 0.5}],
        ),
    )
    releases = CuaLaneReleases(
        name="erp-cua",
        mode="browser",
        tasks=[task],
        surfaces=lanes,  # type: ignore[arg-type]
        trajectory_root=tmp_path / "traj",
    )
    app = FastAPI()
    app.include_router(ors_router(releases))
    client = TestClient(app)

    assert client.get("/list_environments").json() == ["erp-cua"]
    tools_openai = client.get("/erp-cua/tools?format=openai").json()
    assert any(t["function"]["name"] == "browser_click" for t in tools_openai["tools"])

    # Create session + episode + inspect multimodal prompt blocks (text + PNG image!).
    sess_sse = client.post("/create_session").text
    sid = [line[6:] for line in sess_sse.splitlines() if line.startswith("data: ")][0]
    assert client.post("/create", headers={"X-Session-ID": sid}, json={"env_name": "erp-cua", "split": "train", "index": 0}).status_code == 200
    prompt_blocks = client.get("/erp-cua/prompt", headers={"X-Session-ID": sid}).json()
    assert any(b["type"] == "image" and b["mime_type"] == "image/png" for b in prompt_blocks)

    # Checkpoint before action, click #approve -> dense step_reward = 0.5, then fork back!
    ckpt = client.post("/erp-cua/checkpoint", headers={"X-Session-ID": sid}, json={"label": "before_click"}).json()
    assert ckpt["checkpoint_id"].startswith("ckpt_")

    call_sse = client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid},
        json={"name": "browser_click", "input": {"selector": "#approve"}, "task_id": "act-1"},
    ).text
    call_body = _parse_sse_result(call_sse)
    assert call_body["ok"] is True
    assert call_body["output"]["reward"] == 0.5
    assert any(b["type"] == "image" for b in call_body["output"]["blocks"])

    # Fork back to checkpoint -> state rewinds cleanly to 0 clicks.
    fork_res = client.post(
        "/erp-cua/fork", headers={"X-Session-ID": sid}, json={"checkpoint_id": ckpt["checkpoint_id"]}
    ).json()
    assert fork_res["step"] == 0

    # Re-apply click and finish episode via terminal tool -> terminal reward = 1.0.
    client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid},
        json={"name": "browser_click", "input": {"selector": "#approve"}, "task_id": "act-2"},
    )
    end_sse = client.post(
        "/erp-cua/call",
        headers={"X-Session-ID": sid},
        json={"name": "end_conversation", "input": {}},
    ).text
    end_body = _parse_sse_result(end_sse)
    assert end_body["ok"] is True
    assert end_body["output"]["finished"] is True
    assert end_body["output"]["reward"] == 1.0

    # Trajectory uses content-addressed frame_ref (NO inline base64 PNGs!).
    traj = client.get("/erp-cua/trajectory", headers={"X-Session-ID": sid}).json()
    assert traj["schema_version"] == "alk.rlds-verl.v1"
    assert len(traj["transitions"]) >= 1
    first_obs = traj["transitions"][0]["observation"]
    assert first_obs["frame_ref"].startswith("frames/")
    assert "screenshot_b64" not in first_obs

    # Clean up first session, then verify vectorized /batch/create & /batch/call across BOTH lanes!
    client.post("/delete_session", headers={"X-Session-ID": sid})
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
    sids = [r["sid"] for r in batch_created]
    batch_step = client.post(
        "/batch/call",
        json={
            "calls": [
                {"session_id": sids[0], "name": "browser_click", "input": {"selector": "#approve"}},
                {"session_id": sids[1], "name": "browser_screenshot", "input": {}},
            ]
        },
    ).json()["results"]
    assert len(batch_step) == 2 and all(r["ok"] for r in batch_step)
    assert batch_step[0]["output"]["reward"] == 0.5
    assert batch_step[1]["output"]["reward"] is None


def test_serve_request_detects_browser_and_desktop_cua_modes(tmp_path: Path) -> None:
    req_browser = ServeRequest(
        environment="shop",
        bundle_root=str(tmp_path),
        roster={"s1": "train"},
        surface="browser",
        browser_sites=["shop.test"],
    )
    assert _ServedReleases._detect_cua_mode(tmp_path, req_browser) == "browser"

    req_desktop = ServeRequest(
        environment="desk",
        bundle_root=str(tmp_path),
        roster={"s1": "train"},
        desktop_environment={"width": 1280, "height": 800},
    )
    assert _ServedReleases._detect_cua_mode(tmp_path, req_desktop) == "desktop"


def test_openenv_multi_session_batch_and_rlds_export(tmp_path: Path) -> None:
    def _factory() -> AlkOpenEnv:
        return AlkOpenEnv(
            _FakeCuaBrowser(),  # type: ignore[arg-type]
            start_url="http://erp.test/po/1",
            mode="browser",
        )

    server = OpenEnvHttpServer(session_factory=_factory, token="tok-multi").start()
    try:
        headers = {"Authorization": "Bearer tok-multi", "Content-Type": "application/json"}

        def _post(path: str, body: dict[str, Any], extra: dict[str, str] | None = None) -> dict[str, Any]:
            req = urllib.request.Request(
                f"{server.base_url}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={**headers, **(extra or {})},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        s1 = _post("/sessions", {"session_id": "worker-1"})["session_id"]
        s2 = _post("/sessions", {"session_id": "worker-2"})["session_id"]
        assert s1 == "worker-1" and s2 == "worker-2"

        batch_reset = _post(
            "/batch/reset",
            {"items": [{"session_id": "worker-1", "seed": 1}, {"session_id": "worker-2", "seed": 2}]},
        )
        assert len(batch_reset["results"]) == 2

        batch_step = _post(
            "/batch/step",
            {
                "items": [
                    {"session_id": "worker-1", "action": {"type": "click", "selector": "#approve"}},
                    {"session_id": "worker-2", "action": {"type": "wait", "ms": 1}},
                ]
            },
        )
        assert len(batch_step["results"]) == 2
        assert batch_step["results"][0]["observation"]["dom_text"].startswith("Approved")

        # Export content-addressed RLDS JSONL from worker-1.
        out_path = server._resolve_env("worker-1").export_rlds_jsonl(tmp_path / "rlds" / "ep1.jsonl")
        lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) == 1
        frame_ref = lines[0]["observation"]["frame_ref"]
        assert (tmp_path / "rlds" / frame_ref).is_file()
        assert "screenshot_b64" not in lines[0]["observation"]

        # P1 #9 regression: missing X-Session-ID without explicit "default" must 404, never hijack worker-1!
        req_missing = urllib.request.Request(
            f"{server.base_url}/state", headers={"Authorization": "Bearer tok-multi"}, method="GET"
        )
        with pytest.raises(urllib.error.HTTPError) as exc_404:
            urllib.request.urlopen(req_missing, timeout=5.0)
        assert exc_404.value.code == 404
    finally:
        server.close()


def test_p0_regressions_ungradable_episode_batch_call_and_network_method_join(tmp_path: Path) -> None:
    # P0 #1: episode with zero measurable checks must NOT award reward 1.0 (returns None / not_gradable).
    task_ungradable = CuaTaskSpec(
        task_id="no_checks",
        prompt="Do something.",
        split="train",
        start_url="http://erp.test/",
        surface_task=SurfaceTask(category="core_workflow", start_url="http://erp.test/", verifiers=["db"]),
    )
    releases = CuaLaneReleases(
        name="erp-ungradable",
        mode="browser",
        tasks=[task_ungradable],
        surfaces=[_FakeCuaBrowser()],  # type: ignore[arg-type]
    )
    app = FastAPI()
    app.include_router(ors_router(releases))
    client = TestClient(app)

    sess_sse = client.post("/create_session").text
    sid = [line[6:] for line in sess_sse.splitlines() if line.startswith("data: ")][0]
    client.post("/create", headers={"X-Session-ID": sid}, json={"env_name": "erp-ungradable", "split": "train", "index": 0})

    # P0 #2: two consecutive /batch/call invocations without task_id must execute BOTH steps (never replay step 1).
    r1 = client.post(
        "/batch/call",
        json={"calls": [{"session_id": sid, "name": "browser_click", "input": {"selector": "#a"}}]},
    ).json()["results"][0]
    r2 = client.post(
        "/batch/call",
        json={"calls": [{"session_id": sid, "name": "browser_click", "input": {"selector": "#b"}}]},
    ).json()["results"][0]
    assert r1["task_id"] != r2["task_id"]
    assert "#a" in json.dumps(r1["output"]["blocks"])
    assert "#b" in json.dumps(r2["output"]["blocks"])

    # Terminal call on ungradable episode returns reward=None (not_gradable), never 1.0!
    end_res = client.post(
        "/batch/call",
        json={"calls": [{"session_id": sid, "name": "end_conversation", "input": {}}]},
    ).json()["results"][0]
    assert end_res["output"]["finished"] is True
    assert end_res["output"]["reward"] is None
    assert end_res["output"]["metadata"]["futureagi_grading"]["graded"] is False

    # P1 #5: CdpProxy joins Network.requestWillBeSent method onto Network.responseReceived by requestId.
    proxy = CdpProxy(transport=None)
    proxy._observe_pipe_message(
        {"method": "Network.requestWillBeSent", "params": {"requestId": "req-99", "request": {"method": "POST", "url": "http://erp.test/api/pay"}}}
    )
    proxy._observe_pipe_message(
        {"method": "Network.responseReceived", "params": {"requestId": "req-99", "response": {"url": "http://erp.test/api/pay", "status": 200, "mimeType": "application/json"}}}
    )
    matched_resp = [e for e in proxy.network_events() if e.get("status") == 200]
    assert len(matched_resp) == 1 and matched_resp[0]["method"] == "POST"
