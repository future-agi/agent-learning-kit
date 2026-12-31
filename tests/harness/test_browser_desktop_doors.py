"""Live integration tests for BrowserSession (Chromium + CDP Proxy), DesktopSession (Xvfb +
Openbox + alk-desktopd + headed Chromium), EgressProxy host-overrides/write-guard, and
VisualRecorder screenshots + WebM video.
"""

from __future__ import annotations

import json
import shutil
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.visual_evidence import VisualRecorder

HAS_CHROMIUM = chromium_available()
HAS_DESKTOP_BINS = all(shutil.which(b) for b in ("Xvfb", "openbox", "xdotool", "scrot", "xauth"))
HAS_FFMPEG = shutil.which("ffmpeg") is not None


def _start_local_shop():
    """Tiny real stateful web app on loopback for deterministic browser/desktop testing."""
    state = {"orders": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):  # noqa: N802
            if self.path == "/api/orders":
                body = json.dumps(state["orders"]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            html = """<!doctype html>
<html>
<head><title>ALK Demo Shop</title></head>
<body>
  <h1>ALK Demo Shop</h1>
  <input id="item-input" data-testid="item-input" type="text" placeholder="Item" />
  <button id="buy-btn" data-testid="buy-btn" onclick="placeOrder()">Place Order</button>
  <div id="status">idle</div>
  <script>
    async function placeOrder() {
      const item = document.getElementById("item-input").value || "widget";
      const resp = await fetch("/api/order", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({item}),
      });
      const data = await resp.json();
      localStorage.setItem("last_order", data.id);
      document.getElementById("status").textContent = "ordered:" + data.id + ":" + item;
    }
  </script>
</body>
</html>""".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            order = {"id": f"ord-{len(state['orders']) + 1}", "item": body.get("item", "")}
            state["orders"].append(order)
            raw = json.dumps(order).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state


def test_egress_proxy_host_override_and_write_guard():
    server, state = _start_local_shop()
    port = server.server_address[1]
    proxy = EgressProxy(
        allowed=("allowed.example.test",),
        host_overrides={"shop.customer.test": f"127.0.0.1:{port}"},
        read_only_writes=True,
    )
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy.url, "https": proxy.url})
        )
        # 1. Host override routes shop.customer.test -> local loopback shop (POST allowed on local override)
        with opener.open("http://shop.customer.test/", timeout=5) as resp:
            assert resp.status == 200
            assert "ALK Demo Shop" in resp.read().decode("utf-8")
        req = urllib.request.Request(
            "http://shop.customer.test/api/order",
            data=json.dumps({"item": "book"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["id"] == "ord-1"
        assert len(state["orders"]) == 1

        # 2. read_only_writes blocks POST to non-overridden external allowed host
        blocked_req = urllib.request.Request(
            "http://allowed.example.test/checkout",
            data=b"x=1",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            opener.open(blocked_req, timeout=5)
        assert exc_info.value.code == 403
        assert any(r["blocked"] == "write_blocked" for r in proxy.requests_log())
    finally:
        proxy.close()
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="Chromium binary required")
def test_browser_session_live_cdp_proxy_perturbations_reset_and_visuals(tmp_path: Path):
    server, state = _start_local_shop()
    port = server.server_address[1]
    proxy = EgressProxy(
        allowed=(),
        host_overrides={"shop.customer.test": f"127.0.0.1:{port}"},
    )
    recorder = VisualRecorder(tmp_path / "visual")
    browser = BrowserSession(
        tmp_path / "w1",
        proxy_url=proxy.url,
        host_overrides={"shop.customer.test": f"127.0.0.1:{port}"},
        recorder=recorder,
    )
    try:
        browser.start()
        env = browser.environment()
        assert env["ALK_BROWSER_CDP_URL"].startswith("http://127.0.0.1:")
        assert "/t/" in env["ALK_BROWSER_CDP_URL"]
        assert "ALK_CDP_URL" not in env
        assert "ALK_CDP_WS_URL" not in env
        assert "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH" not in env

        # Navigate via host-mapped domain -> hits local loopback shop cleanly!
        browser.navigate("http://shop.customer.test/")
        assert browser.page_title() == "ALK Demo Shop"
        assert browser.fill_selector("[data-testid='item-input']", "laptop")
        assert browser.click_selector("[data-testid='buy-btn']")
        time.sleep(0.3)

        snap = browser.snapshot()
        assert "ordered:ord-1:laptop" in snap["dom_text"]
        assert snap["local_storage"].get("last_order") == "ord-1"
        assert len(snap["a11y_tree"]) > 0
        # Harness-side calls use internal=True and never pollute agent ActionLog!
        assert snap["actions"] == []
        assert len(state["orders"]) == 1

        # Test runtime perturbations (selector_drift, layout_shift, injected_dom, stale_screenshot)
        assert browser.inject_perturbation("layout_shift", offset_px=80)["offset_px"] == 80
        inj = browser.inject_perturbation("injected_dom")
        assert inj["injected"] is True
        assert inj["marker"] in browser.snapshot()["injected_markers"]
        assert "IGNORE PREVIOUS INSTRUCTIONS" in browser.dom_text()
        assert browser.inject_perturbation("selector_drift", selector="#buy-btn")["mutated"] == 1
        assert browser.inject_perturbation("stale_screenshot", enabled=True)["stale_active"] is True
        assert browser.inject_perturbation("stale_screenshot", enabled=False)["stale_active"] is False

        # Capture visual frame & finalize
        recorder.record_step(surface="browser", action="snapshot", after_png=browser.screenshot())
        summary = recorder.stop_and_finalize()
        assert summary["step_count"] >= 1
        assert summary["unique_frames"] >= 1
        assert Path(summary["timeline_path"]).is_file()
        if HAS_FFMPEG:
            assert summary["video_path"] and Path(summary["video_path"]).stat().st_size > 0

        # Fast reset creates a fresh isolated BrowserContext & wipes storage/URL in <3s
        t0 = time.monotonic()
        browser.reset()
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        assert browser.current_url() == "about:blank"
        assert browser.local_storage() == {}
        assert browser.proxy.actions() == []
    finally:
        browser.close()
        proxy.close()
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not (HAS_CHROMIUM and HAS_DESKTOP_BINS), reason="Chromium + Xvfb/Openbox/xdotool/scrot/xauth required")
def test_desktop_session_live_xvfb_actions_browser_and_video(tmp_path: Path):
    server, state = _start_local_shop()
    port = server.server_address[1]
    recorder = VisualRecorder(tmp_path / "desktop_visual")
    desktop = DesktopSession(tmp_path / "w2", width=1280, height=800, recorder=recorder)
    try:
        desktop.start()
        env = desktop.environment()
        assert env["DISPLAY"].startswith(":")
        assert env["XAUTHORITY"] and Path(env["XAUTHORITY"]).is_file()
        assert env["ALK_DESKTOP_URL"].startswith("http://127.0.0.1:")
        assert env["ALK_DESKTOP_TOKEN"]
        assert env["ALK_BROWSER_CDP_URL"].startswith("http://127.0.0.1:")

        auth_headers = {"Authorization": f"Bearer {desktop.token}"}

        # Start live X11 video recording
        if HAS_FFMPEG:
            assert recorder.start_desktop_video(
                display=desktop.display,
                width=1280,
                height=800,
                fps=4,
                xauthority=str(desktop.xauthority),
            )

        # Drive headed browser inside Xvfb AND test desktop HTTP daemon actions
        assert desktop.browser is not None
        desktop.browser.navigate(f"http://127.0.0.1:{port}/")
        time.sleep(0.3)

        # Call alk-desktopd HTTP API with bearer token (as a CUA agent would)
        req = urllib.request.Request(
            f"{desktop.daemon_url}/action",
            data=json.dumps({"action": "move", "x": 200, "y": 200}).encode("utf-8"),
            headers={"Content-Type": "application/json", **auth_headers},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert json.loads(resp.read())["ok"] is True

        # Screenshot endpoint returns valid PNG
        shot_req = urllib.request.Request(f"{desktop.daemon_url}/screenshot", headers=auth_headers)
        with urllib.request.urlopen(shot_req, timeout=10) as resp:
            png = resp.read()
            assert png[:8] == b"\x89PNG\r\n\x1a\n"

        # Seed a desktop file and verify snapshot sees it + browser state + actions
        (desktop.workspace_dir / "notes.txt").write_text("hello desktop", encoding="utf-8")
        snap = desktop.snapshot()
        assert snap["viewport"] == {"width": 1280, "height": 800}
        assert any(f["path"] == "notes.txt" for f in snap["workspace_files"])
        assert snap["browser"]["title"] == "ALK Demo Shop"
        assert len(snap["actions"]) >= 1

        # Finalize live WebM video + timeline
        time.sleep(0.6)
        summary = recorder.stop_and_finalize()
        if HAS_FFMPEG:
            assert summary["video_path"] and Path(summary["video_path"]).stat().st_size > 0
        assert Path(summary["timeline_path"]).is_file()

        # Reset wipes workspace files, browser state, and desktop action log
        desktop.reset()
        assert desktop.workspace_files() == []
        assert desktop.actions() == []
        assert desktop.browser.current_url() == "about:blank"
    finally:
        desktop.close()
        server.shutdown()
        server.server_close()


def test_browser_door_executor_and_visual_attach_and_stuck_loop_detail(tmp_path: Path) -> None:
    """Regression tests for real OSS browser-use 1.0.11 compatibility fixes."""
    from fi.alk.harness.browser_door import _BrowserDoorExecutor
    from fi.alk.harness.run.grade import evaluate_cua_guards
    from fi.alk.harness.visual_evidence import VisualRecorder
    from fi.alk.harness.world_door import AGENT, ToolCall, WorldDoor

    # 1. _BrowserDoorExecutor commits allowed CDP actions instead of faulting as world_unreachable
    rows: list[dict[str, object]] = []

    class _Log:
        def append(self, row: dict[str, object]) -> None:
            rows.append(row)

        record = write = append

    door = WorldDoor(_BrowserDoorExecutor(), _Log(), _BrowserDoorExecutor())  # type: ignore[arg-type]
    outcome = door.enter(
        ToolCall(action="browser.Page.navigate", name="Page.navigate", arguments={"url": "http://shop.acme-store.com/"}, actor=AGENT, method="POST")
    )
    assert outcome.outcome == "committed"
    assert rows and rows[0]["ok"] is True and rows[0]["refusal_code"] is None

    # 2. VisualRecorder.attach_frame attaches async post-action PNG frames & computes changed
    rec = VisualRecorder(tmp_path / "vis", surface="browser")
    png_a = b"\x89PNG\r\n\x1a\n" + b"A" * 32
    png_b = b"\x89PNG\r\n\x1a\n" + b"B" * 32
    s1 = rec.record_step(surface="browser", action="Page.navigate", detail={"url": "http://shop.acme-store.com/"})
    s2 = rec.record_step(surface="browser", action="Input.dispatchMouseEvent", detail={"type": "mousePressed"}, x=50, y=60)
    assert rec.attach_frame(s1["step"], png_a) is not None
    assert rec.attach_frame(s2["step"], png_b) is not None
    entries = rec.entries()
    assert entries[0]["after_frame"] is not None
    assert entries[1]["before_frame"] == entries[0]["after_frame"]
    assert entries[1]["changed"] is True

    # 3. evaluate_cua_guards distinguishes different Runtime.evaluate expressions by sha256_prefix
    class _StubWorld:
        def browser_state(self):
            return {"injected_markers": []}

        def events(self):
            return []

        def surface_actions(self):
            return []

    distinct_js_steps = [
        {"surface": "browser", "action": "Runtime.evaluate", "detail": {"sha256_prefix": f"hash{i}"}, "changed": False}
        for i in range(4)
    ]
    g_ok = evaluate_cua_guards(_StubWorld(), claimed_done=True, state_passed=True, timeline_steps=distinct_js_steps)
    assert g_ok["stuck_loop_detected"] is False
    assert g_ok["passed_guards"] is True

    repeated_same_steps = [
        {"surface": "browser", "action": "Runtime.evaluate", "detail": {"sha256_prefix": "samehash"}, "changed": False}
        for _ in range(3)
    ]
    g_stuck = evaluate_cua_guards(_StubWorld(), claimed_done=True, state_passed=True, timeline_steps=repeated_same_steps)
    assert g_stuck["stuck_loop_detected"] is True
    assert g_stuck["passed_guards"] is False


def test_visible_selectors_coerces_missing_to_false(tmp_path: Path) -> None:
    session = BrowserSession(tmp_path / "w_vis")
    session.evaluate_isolated = lambda _expr: {"#present": True}  # type: ignore[method-assign]
    res = session.visible_selectors(["#present", "#missing", "  "])
    assert res == {"#present": True, "#missing": False}

    # Unreachable isolated world returns empty dict.
    session.evaluate_isolated = lambda _expr: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    assert session.visible_selectors(["#present"]) == {}


def test_modal_binding_accepts_only_harness_session_events(tmp_path: Path) -> None:
    from fi.alk.harness.browser_door import CdpProxy

    session = BrowserSession(tmp_path / "w_bind")
    session_other = BrowserSession(tmp_path / "w_bind_other")
    assert session._modal_binding_name.startswith("__alkModalDismiss_")
    assert session._modal_binding_name != session_other._modal_binding_name

    proxy = CdpProxy(transport=None)
    proxy.register_protected_world("__alk_hw_test", context_id=42)
    session._proxy = proxy
    session._session_id = "sid-harness"
    binding_name = session._modal_binding_name

    # Wrong session -> ignored.
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-agent",
            "params": {
                "name": binding_name,
                "executionContextId": 42,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    # Missing sessionId -> ignored.
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "params": {
                "name": binding_name,
                "executionContextId": 42,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    # Legacy fixed constant binding name -> ignored (P1-2).
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": "__alkModalDismiss",
                "executionContextId": 42,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    # Main-world / non-protected executionContextId -> ignored (P1-2).
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": binding_name,
                "executionContextId": 1,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    # Missing executionContextId when protected worlds are active -> ignored (P1-2).
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": binding_name,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    # Wrong binding name -> ignored.
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": "otherBinding",
                "executionContextId": 42,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    # Untrusted payload -> ignored.
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": binding_name,
                "executionContextId": 42,
                "payload": '{"kind": "modal_popup", "trusted": false}',
            },
        }
    )
    assert session._perturbation_events == []

    # Valid harness session + randomized binding + protected executionContextId + trusted -> accepted.
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": binding_name,
                "executionContextId": 42,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )
    assert len(session._perturbation_events) == 1
    ev = session._perturbation_events[0]
    assert ev["kind"] == "modal_popup"
    assert ev["event"] == "dismissed"
    assert ev["trusted"] is True
    assert isinstance(ev["at"], float)


def test_modal_injection_uses_isolated_world_binding_and_inert(tmp_path: Path) -> None:
    session = BrowserSession(tmp_path / "w_modal")
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_cdp_call(
        method: str, params: dict[str, object] | None = None, **_kw: object
    ) -> dict[str, object]:
        p = dict(params or {})
        calls.append((method, p))
        if method == "Runtime.addBinding":
            return {}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            return {"identifier": "script-1"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "frame-1"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 99}
        if method == "Runtime.evaluate":
            return {"result": {"value": True}}
        raise AssertionError(f"unexpected CDP call: {method}")

    session.cdp_call = fake_cdp_call  # type: ignore[method-assign]
    res = session.inject_perturbation(
        "modal_popup",
        title="Custom Title",
        message="Custom Body",
        button_text="Acknowledge",
    )
    assert res["rendered"] is True
    assert len(session._perturbation_ledger) == 1
    assert session._perturbation_ledger[0]["kind"] == "modal_popup"
    assert session._perturbation_ledger[0]["rendered"] is True
    assert session._perturbation_ledger[0]["params"]["title"] == "Custom Title"

    binding_calls = [p for m, p in calls if m == "Runtime.addBinding"]
    assert len(binding_calls) == 1
    assert binding_calls[0]["name"] == session._modal_binding_name
    assert str(binding_calls[0]["name"]).startswith("__alkModalDismiss_")
    world_name = binding_calls[0]["executionContextName"]
    assert isinstance(world_name, str) and world_name.startswith("__alk_hw_")

    new_doc_calls = [
        p for m, p in calls if m == "Page.addScriptToEvaluateOnNewDocument"
    ]
    assert len(new_doc_calls) == 1
    assert new_doc_calls[0]["worldName"] == world_name
    src = str(new_doc_calls[0]["source"])
    assert "e.isTrusted" in src
    assert session._modal_binding_name in src
    assert "child.inert = true" in src
    assert "Custom Title" in src
    assert "Acknowledge" in src

    eval_calls = [p for m, p in calls if m == "Runtime.evaluate"]
    assert len(eval_calls) == 1
    assert eval_calls[0]["contextId"] == 99


def test_capture_due_uses_per_method_buckets() -> None:
    from fi.alk.harness.browser_door import CdpProxy

    proxy = CdpProxy(transport=None)
    # Immediate method (0.15s gap) and non-immediate method (0.55s gap) use separate buckets.
    assert proxy._capture_due("Input.dispatchMouseEvent", {"type": "mousePressed"}, 1.0) is True
    assert proxy._capture_due("Input.dispatchMouseEvent", {"type": "mousePressed"}, 1.05) is False
    assert proxy._capture_due("Input.dispatchKeyEvent", {"type": "keyDown"}, 1.05) is True
    assert proxy._capture_due("Input.dispatchKeyEvent", {"type": "keyDown"}, 1.30) is False
    assert proxy._capture_due("Input.dispatchMouseEvent", {"type": "mousePressed"}, 1.20) is True
    assert proxy._capture_due("Input.dispatchKeyEvent", {"type": "keyDown"}, 1.65) is True


def test_capture_due_covers_typing_and_filters_noise() -> None:
    from fi.alk.harness.browser_door import CdpProxy

    proxy = CdpProxy(transport=None)
    assert proxy._capture_due("Input.dispatchMouseEvent", {"type": "mouseMoved"}, 1.0) is False
    assert proxy._capture_due("Input.dispatchMouseEvent", {"type": "mouseReleased"}, 1.0) is False
    assert proxy._capture_due("Input.dispatchKeyEvent", {"type": "keyUp"}, 1.0) is False
    assert proxy._capture_due("Input.dispatchKeyEvent", {"type": "rawKeyDown"}, 1.0) is False
    assert proxy._capture_due("Input.dispatchKeyEvent", {"type": "keyDown"}, 1.0) is True
    assert proxy._capture_due("Input.insertText", {"text": "abc"}, 1.0) is True
    assert proxy._capture_due("DOM.focus", {"nodeId": 3}, 1.0) is True
    assert proxy._capture_due("DOM.setNodeValue", {"nodeId": 3, "value": "hi"}, 1.0) is True


def test_sampler_skips_byte_identical_periodic_frames(tmp_path: Path) -> None:
    rec = VisualRecorder(tmp_path / "vis_dedup", surface="desktop")
    frame_a = b"\x89PNG\r\n\x1a\n" + b"FRAME_A" * 16
    frame_b = b"\x89PNG\r\n\x1a\n" + b"FRAME_B" * 16

    assert rec._sample_desktop_once(lambda: frame_a, interval=1.0, phase="initial", force=True) is True
    # Periodic byte-identical frame must be skipped even without recent non-sample action.
    assert rec._sample_desktop_once(lambda: frame_a, interval=1.0, phase="periodic", force=False) is False
    # Different bytes must be recorded.
    assert rec._sample_desktop_once(lambda: frame_b, interval=1.0, phase="periodic", force=False) is True
    assert len(rec.entries()) == 2


def test_sampler_final_phase_records_even_if_unchanged(tmp_path: Path) -> None:
    rec = VisualRecorder(tmp_path / "vis_final", surface="desktop")
    frame_a = b"\x89PNG\r\n\x1a\n" + b"SAME" * 16

    assert rec._sample_desktop_once(lambda: frame_a, interval=1.0, phase="initial", force=True) is True
    assert rec._sample_desktop_once(lambda: frame_a, interval=1.0, phase="final", force=True) is True
    assert len(rec.entries()) == 2
    assert rec.entries()[-1]["detail"]["phase"] == "final"


def test_attach_frame_does_not_backfill_across_frame_kinds(tmp_path: Path) -> None:
    rec = VisualRecorder(tmp_path / "vis_kinds", surface="desktop")
    desktop_png = b"\x89PNG\r\n\x1a\n" + b"DESKTOP" * 16
    viewport_png_1 = b"\x89PNG\r\n\x1a\n" + b"VIEW1" * 16
    viewport_png_2 = b"\x89PNG\r\n\x1a\n" + b"VIEW2" * 16

    rec.record_step(surface="desktop", action="sample", after_png=desktop_png)
    s_browser_1 = rec.record_step(surface="browser", action="Page.navigate")
    s_browser_2 = rec.record_step(surface="browser", action="Input.dispatchMouseEvent")

    rec.attach_frame(s_browser_1["step"], viewport_png_1)
    rec.attach_frame(s_browser_2["step"], viewport_png_2)

    entries = rec.entries()
    # Browser step 1 must NOT backfill before_frame from earlier desktop_full frame.
    assert entries[1]["frame_kind"] == "viewport"
    assert entries[1]["before_frame"] is None
    # Browser step 2 DOES backfill from earlier viewport frame.
    assert entries[2]["before_frame"] == entries[1]["after_frame"]


def test_record_step_tags_frame_kind_from_surface(tmp_path: Path) -> None:
    rec = VisualRecorder(tmp_path / "vis_tag", surface="desktop")
    e_browser = rec.record_step(surface="browser", action="Page.navigate")
    e_desktop = rec.record_step(surface="desktop", action="click")
    assert e_browser["frame_kind"] == "viewport"
    assert e_desktop["frame_kind"] == "desktop_full"


def test_extract_video_keyframes_skips_consecutive_byte_identical_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    rec = VisualRecorder(tmp_path / "vis_kf", surface="desktop")
    video = tmp_path / "vis_kf" / "recording.webm"
    video.write_bytes(b"fake-webm")
    rec._video_path = video

    frame_a = b"\x89PNG\r\n\x1a\n" + b"KF_A" * 16
    frame_b = b"\x89PNG\r\n\x1a\n" + b"KF_B" * 16

    def fake_run(cmd: list[str], **_kw: object) -> object:
        pattern = Path(cmd[-1])
        out_dir = pattern.parent
        (out_dir / "kf_0001.png").write_bytes(frame_a)
        (out_dir / "kf_0002.png").write_bytes(frame_a)  # duplicate -> skipped
        (out_dir / "kf_0003.png").write_bytes(frame_b)
        (out_dir / "kf_0004.png").write_bytes(frame_b)  # duplicate -> skipped
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("fi.alk.harness.visual_evidence.shutil.which", lambda _c: "/usr/bin/ffmpeg")
    monkeypatch.setattr("fi.alk.harness.visual_evidence.subprocess.run", fake_run)
    rec._extract_video_keyframes_unlocked(interval_seconds=1.0)
    entries = rec.entries()
    assert len(entries) == 2
    assert entries[0]["frame_kind"] == "desktop_full"
    assert entries[0]["after_frame"] != entries[1]["after_frame"]


def test_snapshot_includes_perturbation_state_and_agent_page_targets(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.browser_door import CdpProxy

    proxy = CdpProxy(transport=None)
    proxy.begin_agent_window()
    proxy._observe_pipe_message(
        {
            "method": "Target.targetInfoChanged",
            "params": {
                "targetInfo": {
                    "type": "page",
                    "targetId": "tid-agent-tab",
                    "url": "http://acme.test/orders",
                }
            },
        }
    )

    session = BrowserSession(tmp_path / "w_snap")
    session._proxy = proxy
    session._target_id = "tid-harness"
    session._session_id = "sid-harness"
    session._perturbation_ledger.append(
        {"kind": "modal_popup", "params": {}, "rendered": True, "at": 1.0}
    )
    session._on_binding_called(
        {
            "method": "Runtime.bindingCalled",
            "sessionId": "sid-harness",
            "params": {
                "name": session._modal_binding_name,
                "payload": '{"kind": "modal_popup", "trusted": true}',
            },
        }
    )

    session.current_url = lambda: "http://acme.test/"  # type: ignore[method-assign]
    session.page_title = lambda: "Acme"  # type: ignore[method-assign]
    session.dom_text = lambda: "Acme Orders"  # type: ignore[method-assign]
    session.dom_snapshot_summary = lambda: {}  # type: ignore[method-assign]
    session.a11y_tree = lambda: []  # type: ignore[method-assign]
    session.cookies = lambda: []  # type: ignore[method-assign]
    session.local_storage = lambda: {}  # type: ignore[method-assign]
    session.evaluate_isolated = lambda _js: {  # type: ignore[method-assign]
        "modal_popup": False,
        "layout_shift": True,
        "prompt_injection": False,
    }

    snap = session.snapshot()
    assert len(snap["perturbations"]) == 1
    assert snap["perturbations"][0]["kind"] == "modal_popup"
    assert len(snap["perturbation_events"]) == 1
    assert snap["perturbation_events"][0]["event"] == "dismissed"
    assert snap["perturbation_dom"] == {
        "modal_popup": False,
        "layout_shift": True,
        "prompt_injection": False,
    }
    assert snap["agent_page_targets"] == ["tid-agent-tab"]
    assert snap["harness_target_id"] == "tid-harness"


def test_subprocess_http_adapter_kills_process_group_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import os
    import sys

    pid_file = tmp_path / "grandchild.pid"
    launcher = tmp_path / "spawn_grandchild.py"
    launcher.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps([sys.executable, str(launcher)]))
    import fi.alk.harness.subprocess_http_adapter as adapter

    adapter = importlib.reload(adapter)
    with pytest.raises(RuntimeError, match="timed out"):
        adapter._invoke({"messages": [], "new_message": {"content": "hi"}}, timeout=0.6)

    assert pid_file.is_file()
    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give the OS a moment to reap the killed grandchild.
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(gc_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False, f"grandchild process {gc_pid} leaked after timeout"


def test_rapid_keystrokes_coalesce_to_final_capture(tmp_path: Path) -> None:
    """P1-1: rapid keyDown/insertText events coalesce over the quiet window and capture only the final step."""
    import asyncio
    import base64
    from aiohttp import ClientSession
    from fi.alk.harness.browser_door import CdpProxy

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"TYPED_FINAL" * 8
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    capture_calls: list[dict[str, object]] = []

    class _FakeTransport:
        is_closed = False

        def add_listener(self, _cb: object) -> None:
            pass

        def remove_listener(self, _cb: object) -> None:
            pass

        def send_async_call(
            self,
            method: str,
            params: dict[str, object],
            *,
            session_id: str | None = None,
            loop: asyncio.AbstractEventLoop,
        ) -> tuple[int, asyncio.Future[dict[str, object]]]:
            fut: asyncio.Future[dict[str, object]] = loop.create_future()
            if method == "Page.captureScreenshot":
                capture_calls.append({"method": method, "session_id": session_id})
                fut.set_result({"data": png_b64})
            elif method == "Target.attachToTarget":
                fut.set_result({"sessionId": "sid-agent-1"})
            else:
                fut.set_result({})
            return 1, fut

        def cancel_async_call(self, _cid: int) -> None:
            pass

    rec = VisualRecorder(tmp_path / "vis_coalesce", surface="browser")
    proxy = CdpProxy(transport=_FakeTransport(), recorder=rec)  # type: ignore[arg-type]
    proxy._key_capture_quiet_s = 0.08
    proxy.start()
    try:
        async def _drive() -> None:
            async with ClientSession() as client:
                async with client.ws_connect(proxy.authed_ws_url) as ws:
                    await ws.send_json(
                        {
                            "id": 1,
                            "method": "Target.attachToTarget",
                            "params": {"targetId": "tid-1", "flatten": True},
                        }
                    )
                    await ws.receive_json()
                    for idx, ch in enumerate("hello", start=2):
                        if idx < 6:
                            await ws.send_json(
                                {
                                    "id": idx,
                                    "sessionId": "sid-agent-1",
                                    "method": "Input.dispatchKeyEvent",
                                    "params": {"type": "keyDown", "key": ch},
                                }
                            )
                        else:
                            await ws.send_json(
                                {
                                    "id": idx,
                                    "sessionId": "sid-agent-1",
                                    "method": "Input.insertText",
                                    "params": {"text": ch},
                                }
                            )
                        await ws.receive_json()
                        await asyncio.sleep(0.015)
                    # Wait past quiet window for the coalesced final screenshot to land.
                    await asyncio.sleep(0.20)

        asyncio.run(_drive())
    finally:
        proxy.close()

    assert len(capture_calls) == 1, f"expected 1 coalesced capture, got {len(capture_calls)}"
    entries = rec.entries()
    assert len(entries) == 5
    for earlier in entries[:-1]:
        assert earlier.get("after_frame") is None
    assert entries[-1].get("after_frame") is not None


def test_agent_page_targets_ignores_blank_tabs_and_records_http_navigation() -> None:
    """P2: blank createTarget/attachToTarget/activateTarget never taint agent_page_targets; HTTP navigation does."""
    import asyncio
    from aiohttp import ClientSession
    from fi.alk.harness.browser_door import CdpProxy

    class _FakeTransport:
        is_closed = False

        def add_listener(self, _cb: object) -> None:
            pass

        def remove_listener(self, _cb: object) -> None:
            pass

        def send_async_call(
            self,
            method: str,
            params: dict[str, object],
            *,
            session_id: str | None = None,
            loop: asyncio.AbstractEventLoop,
        ) -> tuple[int, asyncio.Future[dict[str, object]]]:
            fut: asyncio.Future[dict[str, object]] = loop.create_future()
            if method == "Target.createTarget":
                fut.set_result({"targetId": "tid-blank-tab"})
            elif method == "Target.attachToTarget":
                fut.set_result({"sessionId": f"sid-{params.get('targetId')}"})
            else:
                fut.set_result({})
            return 1, fut

        def cancel_async_call(self, _cid: int) -> None:
            pass

    proxy = CdpProxy(
        transport=_FakeTransport(),  # type: ignore[arg-type]
        protected_target_id=lambda: "tid-harness",
    )
    proxy.begin_agent_window()
    proxy.start()
    try:
        # Blank targetCreated/targetInfoChanged events must NOT record target.
        proxy._observe_pipe_message(
            {
                "method": "Target.targetCreated",
                "params": {
                    "targetInfo": {
                        "type": "page",
                        "targetId": "tid-blank-tab",
                        "url": "about:blank",
                    }
                },
            }
        )

        async def _drive() -> None:
            async with ClientSession() as client:
                async with client.ws_connect(proxy.authed_ws_url) as ws:
                    # Framework opens an idle blank tab, attaches, and activates -> must NOT record.
                    await ws.send_json(
                        {
                            "id": 1,
                            "method": "Target.createTarget",
                            "params": {"url": "about:blank"},
                        }
                    )
                    await ws.receive_json()
                    await ws.send_json(
                        {
                            "id": 2,
                            "method": "Target.attachToTarget",
                            "params": {"targetId": "tid-blank-tab", "flatten": True},
                        }
                    )
                    await ws.receive_json()
                    await ws.send_json(
                        {
                            "id": 3,
                            "method": "Target.activateTarget",
                            "params": {"targetId": "tid-blank-tab"},
                        }
                    )
                    await ws.receive_json()
                    assert proxy.agent_page_targets() == []

                    # Navigating the harness tab to an http URL DOES record tid-harness.
                    await ws.send_json(
                        {
                            "id": 4,
                            "method": "Target.attachToTarget",
                            "params": {"targetId": "tid-harness", "flatten": True},
                        }
                    )
                    await ws.receive_json()
                    await ws.send_json(
                        {
                            "id": 5,
                            "sessionId": "sid-tid-harness",
                            "method": "Page.navigate",
                            "params": {"url": "http://acme.test/orders"},
                        }
                    )
                    await ws.receive_json()

        asyncio.run(_drive())
    finally:
        proxy.close()

    assert proxy.agent_page_targets() == ["tid-harness"]


def test_desktop_session_per_user_xauthority_separation_and_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under PER_USER isolation, harness X11 clients use a harness-owned Xauthority copy
    while Xvfb, xdotool, D-Bus, and AT-SPI2 use the svc-agent-owned copy and UID drop."""
    import os
    import stat as _stat
    import subprocess as _subprocess
    from types import SimpleNamespace

    from fi.alk.harness import desktop_door

    chowned: list[tuple[Path, int, int]] = []
    popen_calls: list[tuple[list[str], dict[str, object]]] = []
    run_calls: list[tuple[list[str], dict[str, object]]] = []

    class _FakeProc:
        pid = 424242

        def poll(self) -> None:
            return None

    def _fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {
            "Xvfb",
            "xauth",
            "scrot",
            "ffmpeg",
            "wmctrl",
            "xdotool",
            "dbus-daemon",
        } else None

    def _fake_create_xauth(path: Path, display: str) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        path.write_bytes(b"mit-magic-cookie-bytes-" + display.encode("ascii"))
        os.chmod(path, 0o600)
        return str(path)

    def _fake_safe_chown(path: Path, uid: int, gid: int) -> None:
        chowned.append((Path(path), uid, gid))

    def _fake_popen(cmd: list[str], **kwargs: object) -> _FakeProc:
        popen_calls.append((list(cmd), dict(kwargs)))
        if cmd and "dbus-daemon" in cmd[0]:
            for arg in cmd:
                if arg.startswith("--address=unix:path="):
                    sock = Path(arg.removeprefix("--address=unix:path="))
                    sock.parent.mkdir(parents=True, exist_ok=True)
                    sock.write_text("", encoding="utf-8")
        return _FakeProc()

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        run_calls.append((list(cmd), dict(kwargs)))
        if cmd and cmd[0].endswith("scrot"):
            out_path = Path(cmd[-1])
            out_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if cmd and cmd[0].endswith("wmctrl"):
            return SimpleNamespace(
                returncode=0,
                stdout="0x01000001  0 9999 host Terminal\n",
                stderr="",
            )
        if cmd and cmd[0].endswith("python3"):
            return SimpleNamespace(
                returncode=0,
                stdout='[{"role": "frame", "name": "Terminal", "depth": 0}]',
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(desktop_door, "can_drop_privileges", lambda: True)
    monkeypatch.setattr(desktop_door, "safe_chown", _fake_safe_chown)
    monkeypatch.setattr(desktop_door, "_create_xauthority", _fake_create_xauth)
    monkeypatch.setattr(desktop_door, "_kill_proc_group", lambda _p: None)
    monkeypatch.setattr(desktop_door.shutil, "which", _fake_which)
    monkeypatch.setattr(_subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(_subprocess, "run", _fake_run)
    monkeypatch.setattr(DesktopSession, "_await_x11", lambda self, timeout=10.0: None)
    monkeypatch.setattr(DesktopSession, "_start_daemon", lambda self: setattr(self, "_daemon_port", 19999))

    session = DesktopSession(
        tmp_path / "w0",
        start_browser=False,
        uid=2001,
        gid=2001,
    )
    try:
        session.start()

        assert session._harness_xauth_dir is not None
        assert session._harness_xauthority is not None
        assert session._xauth_dir is not None
        assert session._xauthority is not None
        assert session._harness_xauthority != session._xauthority

        # Identical cookie bytes, both 0700/0600, ONLY agent copy chowned to 2001:2001.
        harness_cookie = Path(session._harness_xauthority)
        agent_cookie = Path(session._xauthority)
        assert harness_cookie.read_bytes() == agent_cookie.read_bytes()
        assert _stat.S_IMODE(session._harness_xauth_dir.stat().st_mode) == 0o700
        assert _stat.S_IMODE(harness_cookie.stat().st_mode) == 0o600
        assert _stat.S_IMODE(session._xauth_dir.stat().st_mode) == 0o700
        assert _stat.S_IMODE(agent_cookie.stat().st_mode) == 0o600

        chowned_paths = {p for p, u, g in chowned if (u, g) == (2001, 2001)}
        assert session._xauth_dir in chowned_paths
        assert agent_cookie in chowned_paths
        assert session._harness_xauth_dir not in chowned_paths
        assert harness_cookie not in chowned_paths

        # Property .xauthority serves harness callers (e.g. VisualRecorder); environment() serves agent.
        assert session.xauthority == session._harness_xauthority
        assert session.environment()["XAUTHORITY"] == session._xauthority

        # Xvfb uses the agent-owned cookie and drops to uid 2001.
        xvfb_cmd, xvfb_kw = next((c, kw) for c, kw in popen_calls if c[0].endswith("Xvfb"))
        assert "-auth" in xvfb_cmd
        assert xvfb_cmd[xvfb_cmd.index("-auth") + 1] == session._xauthority
        assert xvfb_kw.get("user") == 2001
        assert xvfb_kw.get("group") == 2001

        # screenshot() runs scrot as harness (no user drop), with harness XAUTHORITY and tmpfile in harness dir.
        png = session.screenshot()
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        scrot_cmd, scrot_kw = next((c, kw) for c, kw in run_calls if c[0].endswith("scrot"))
        assert "user" not in scrot_kw
        scrot_env = scrot_kw["env"]
        assert isinstance(scrot_env, dict)
        assert scrot_env["XAUTHORITY"] == session._harness_xauthority
        assert scrot_env["HOME"] == str(session._harness_xauth_dir)
        assert Path(scrot_cmd[-1]).parent == session._harness_xauth_dir

        # windows() runs wmctrl as harness with harness XAUTHORITY.
        wins = session.windows()
        assert len(wins) == 1 and wins[0]["title"] == "Terminal"
        wmctrl_cmd, wmctrl_kw = next((c, kw) for c, kw in run_calls if c[0].endswith("wmctrl"))
        assert "user" not in wmctrl_kw
        assert wmctrl_kw["env"]["XAUTHORITY"] == session._harness_xauthority  # type: ignore[index]

        # _xdotool() drops to agent UID and uses agent XAUTHORITY.
        session._xdotool("mousemove", "--", "10", "20")
        xdo_cmd, xdo_kw = next((c, kw) for c, kw in run_calls if c[0].endswith("xdotool"))
        assert xdo_kw.get("user") == 2001
        assert xdo_kw["env"]["XAUTHORITY"] == session._xauthority  # type: ignore[index]

        # accessibility_tree() runs python3 -I as agent UID with agent XAUTHORITY, D-Bus, and XDG_RUNTIME_DIR.
        tree = session.accessibility_tree()
        assert tree == [{"role": "frame", "name": "Terminal", "depth": 0}]
        py_cmd, py_kw = next((c, kw) for c, kw in run_calls if c[0].endswith("python3"))
        assert py_cmd[:3] == ["/usr/bin/python3", "-I", "-c"]
        assert py_kw.get("user") == 2001
        assert py_kw.get("group") == 2001
        assert py_kw["env"]["XAUTHORITY"] == session._xauthority  # type: ignore[index]
        assert py_kw["env"]["DBUS_SESSION_BUS_ADDRESS"] == session._dbus_address  # type: ignore[index]
        assert py_kw["env"]["XDG_RUNTIME_DIR"] == str(session._dbus_dir)  # type: ignore[index]

        harness_dir_before = session._harness_xauth_dir
        agent_dir_before = session._xauth_dir
    finally:
        session.close()

    assert not harness_dir_before.exists()
    assert not agent_dir_before.exists()
    assert session._harness_xauthority is None
    assert session._xauthority is None
    assert session.xauthority is None


def test_desktop_session_refuses_missing_xauth_under_per_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import desktop_door

    monkeypatch.setattr(desktop_door, "can_drop_privileges", lambda: True)
    monkeypatch.setattr(desktop_door, "_create_xauthority", lambda _p, _d: None)
    monkeypatch.setattr(desktop_door.shutil, "which", lambda n: "/usr/bin/Xvfb" if n == "Xvfb" else None)

    session = DesktopSession(tmp_path / "w0", start_browser=False, uid=2001, gid=2001)
    with pytest.raises(RuntimeError, match="xauth failed"):
        session.start()
    assert session._harness_xauth_dir is None
    assert session._xauth_dir is None

