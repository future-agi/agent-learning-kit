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
