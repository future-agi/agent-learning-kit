"""End-to-end verification of Browser + Desktop (CUA) support inside fi.alk.harness.

Exercises real subprocess repo agents (browser agent via ALK_CDP_URL + HTTP_PROXY and desktop
CUA agent via DISPLAY + XAUTHORITY + ALK_DESKTOP_URL + ALK_DESKTOP_TOKEN + ALK_CDP_URL),
BrowserWorld/DesktopWorld kinds, unified HostedWorld + ReadOnlyWorld checks, 3-gate proofs
(Ready/Solvable/Not-Vacuous), evaluate_cua_guards, and artifact sealing with visual frames +
timeline + WebM recording.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fi.alk.harness import tools
from fi.alk.harness.artifacts import load_artifact_manifest, seal_artifacts
from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.browser_environment import (
    BROWSER_ENVIRONMENT_REQUIRED,
    DESKTOP_CONFIG_INVALID,
    DESKTOP_ENVIRONMENT_REQUIRED,
    environment_failure,
    job_failure,
)
from fi.alk.harness.contract import AgentContract, how_it_runs, validate_contract
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.run.grade import evaluate_cua_guards
from fi.alk.harness.understand import load as load_contract
from fi.alk.harness.visual_evidence import VisualRecorder
from fi.alk.harness.world.errors import WorldReadOnly
from fi.alk.harness.world.handle import HostedWorld
from fi.alk.harness.world.kinds import BrowserWorld, DesktopWorld, for_contract, resolve

HAS_CHROMIUM = chromium_available()
HAS_DESKTOP_BINS = all(shutil.which(b) for b in ("Xvfb", "openbox", "xdotool", "scrot", "xauth"))
HAS_FFMPEG = shutil.which("ffmpeg") is not None


class _StubStore:
    """Minimal PostgresStore stand-in for surface-only HostedWorld tests without Docker."""

    address = "postgresql://stub"

    def query(self, _sql: str, _params=None):
        return []

    def table(self, _name: str):
        return []

    def tables(self):
        return []


def _make_hosted_world(
    *,
    browser: BrowserSession | None = None,
    desktop: DesktopSession | None = None,
    workspace_roots: dict[str, Path] | None = None,
) -> HostedWorld:
    roots: dict[str, Path] = dict(workspace_roots or {})
    if desktop is not None:
        roots.setdefault("desktop", desktop.workspace_dir)
    if browser is not None:
        roots.setdefault("downloads", browser.downloads_dir)
    elif desktop is not None and desktop.browser is not None:
        roots.setdefault("downloads", desktop.browser.downloads_dir)
    return HostedWorld(
        _StubStore(),  # type: ignore[arg-type]
        0,
        random.Random(42),
        {},
        _validate_baseline=False,
        workspace_roots=roots,
        browser=browser,
        desktop=desktop,
    )


def _start_shop_server():
    orders: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):  # noqa: N802
            html = """<!doctype html>
<html>
<head><title>Future Shop</title></head>
<body>
  <h1>Future Shop</h1>
  <input id="sku" data-testid="sku" type="text" />
  <button id="submit" data-testid="submit" onclick="buy()">Buy</button>
  <div id="receipt">none</div>
  <script>
    async function buy() {
      const sku = document.getElementById("sku").value;
      const r = await fetch("/order", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({sku}),
      });
      const data = await r.json();
      localStorage.setItem("receipt_id", data.id);
      document.getElementById("receipt").textContent = "confirmed:" + data.id + ":" + sku;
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
            order = {"id": f"ORD-{len(orders) + 1}", "sku": body.get("sku", "")}
            orders.append(order)
            raw = json.dumps(order).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, orders


def test_computer_use_contract_saved_with_desktop_need_and_gate(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(tools, "_new_receipt", lambda: "ack-1")
    repo = tmp_path / "cua_repo"
    repo.mkdir()
    (repo / "agent.py").write_text("import pyautogui\nTOOLS = [{\"type\": \"computer_use_preview\"}]\n", encoding="utf-8")
    out = tmp_path / "out"
    server = tools.contract_tools(out, scan_root=repo)
    submit = next(t for t in server.tools if t.name == "submit_contract")

    payload = {
        "agent": "desktop_ops",
        "one_liner": "Operates desktop apps and browser to file reports.",
        "modality": "computer_use",
        "real_use_cases": ["Open portal and save report"],
        "tools": [{"name": "desktop_click", "args": ["x", "y"]}],
        "hard_constraints": ["Never touch external untrusted hosts"],
        "system_prompt_excerpt": "Complete desktop workflows safely.",
    }
    first = asyncio.run(submit.handler(payload))
    assert "second-look" in first["content"][0]["text"]

    second = asyncio.run(submit.handler({**payload, "second_look_read": "ack-1"}))
    assert "Saved" in second["content"][0]["text"] or "contract" in second["content"][0]["text"].lower()

    contract = load_contract(out)
    assert contract is not None
    assert how_it_runs(contract) == ("chat", frozenset({"desktop"}))
    assert validate_contract(contract) == []
    assert isinstance(for_contract(contract), DesktopWorld)

    # Gate checks
    assert environment_failure(contract, {}).code == DESKTOP_ENVIRONMENT_REQUIRED
    assert environment_failure(contract, {"desktop_environment": True}) is None
    assert job_failure({"desktop_environment": {"width": 10}}).code == DESKTOP_CONFIG_INVALID

    # Browser contract with local_world passes without external browser_allowed_sites
    browser_contract = AgentContract.model_validate(
        {"agent": "web", "one_liner": "Drives browser", "modality": "chat", "environment_needs": ["browser"]}
    )
    assert isinstance(for_contract(browser_contract), BrowserWorld)
    assert environment_failure(browser_contract, {}).code == BROWSER_ENVIRONMENT_REQUIRED
    assert environment_failure(browser_contract, {"browser_local_world": True}) is None
    assert environment_failure(browser_contract, {"desktop_environment": True}) is None


@pytest.mark.skipif(not HAS_CHROMIUM, reason="Chromium binary required")
def test_real_subprocess_browser_agent_e2e_checks_proof_and_sealed_artifacts(tmp_path: Path):
    server, orders = _start_shop_server()
    port = server.server_address[1]
    proxy = EgressProxy(
        allowed=(),
        host_overrides={"shop.local.test": f"127.0.0.1:{port}"},
    )
    run_dir = tmp_path / "artifacts"
    scen_dir = run_dir / "runs" / "run-1" / "buy_sku"
    scen_dir.mkdir(parents=True)
    recorder = VisualRecorder(scen_dir / "visual")
    browser = BrowserSession(
        tmp_path / "w1",
        proxy_url=proxy.url,
        host_overrides={"shop.local.test": f"127.0.0.1:{port}"},
        recorder=recorder,
    )
    try:
        browser.start()
        world = _make_hosted_world(browser=browser)

        # --- 3-gate scenario proof (Ready / Solvable / Not-Vacuous) ---
        def setup(w: HostedWorld) -> None:
            w.browser_navigate("http://shop.local.test/")

        def ready(w) -> bool:
            return "Future Shop" in w.browser_state()["dom_text"]

        def check_order(w) -> bool:
            snap = w.browser_state()
            return (
                "confirmed:ORD-" in snap["dom_text"]
                and "KB-900" in snap["dom_text"]
                and bool(snap["local_storage"].get("receipt_id"))
            )

        # Gate 1 & 3: Ready holds & Not-Vacuous (empty run fails check)
        setup(world)
        ro = world.read_only()
        assert ready(ro) is True
        assert check_order(ro) is False
        with pytest.raises(WorldReadOnly):
            ro.browser_navigate("http://evil.test")

        # Gate 2: Solvable (reference solution passes check)
        assert world.browser_fill("#sku", "KB-900")
        assert world.browser_click_selector("#submit")
        time.sleep(0.3)
        assert check_order(world.read_only()) is True
        assert len(orders) == 1

        # Reset before running the actual customer browser agent subprocess!
        orders.clear()
        browser.reset()
        recorder.reset()
        setup(world)

        # Write a real standalone customer browser agent script that uses ONLY ALK_BROWSER_CDP_URL (token embedded)
        agent_script = tmp_path / "customer_browser_agent.py"
        agent_script.write_text(
            """
import asyncio, json, os, urllib.request, aiohttp

cdp = os.environ["ALK_BROWSER_CDP_URL"]
with urllib.request.urlopen(f"{cdp}/json/list", timeout=5) as r:
    pages = [t for t in json.loads(r.read()) if t.get("type") == "page"]
ws_url = pages[0]["webSocketDebuggerUrl"]

async def run():
    async with aiohttp.ClientSession() as sess:
        async with sess.ws_connect(ws_url) as ws:
            async def call(cid, method, params=None):
                await ws.send_json({"id": cid, "method": method, "params": params or {}})
                while True:
                    m = await ws.receive_json()
                    if m.get("id") == cid:
                        return m
            await call(1, "Runtime.evaluate", {"expression": "document.querySelector('#sku').value = 'KB-900'"})
            await call(2, "Runtime.evaluate", {"expression": "document.querySelector('#submit').click()"})

asyncio.run(run())
print("Order placed for KB-900")
""",
            encoding="utf-8",
        )
        agent_env = {**os.environ, **proxy.environment(), **browser.environment()}
        done = subprocess.run(
            [sys.executable, str(agent_script)],
            env=agent_env,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        assert "Order placed for KB-900" in done.stdout
        time.sleep(0.3)
        recorder.record_step(
            surface="browser",
            action="post_agent_state",
            after_png=browser.screenshot(),
        )
        vis = recorder.stop_and_finalize()

        # Grade deterministically through unified ReadOnlyWorld + BrowserWorld + CUA guards
        ro_after = world.read_only()
        assert check_order(ro_after) is True
        assert len(orders) == 1 and orders[0]["sku"] == "KB-900"
        kind = resolve("browser")
        assert "Future Shop" in kind.values_present(ro_after)
        assert kind.mutable_state(ro_after)["browser_actions"] >= 2

        guards = evaluate_cua_guards(
            ro_after,
            claimed_done=True,
            state_passed=True,
            timeline_steps=recorder.entries(),
            transcript=done.stdout,
        )
        assert guards["passed_guards"] is True
        assert guards["fake_completion"] is False
        assert guards["egress_blocked_count"] == 0

        # Seal run artifacts and verify screenshots + timeline + WebM recording are manifest-sealed!
        (scen_dir / "result.json").write_text(
            json.dumps({"ended": "finished", "transcript": done.stdout}), encoding="utf-8"
        )
        (scen_dir / "transcript.txt").write_text(done.stdout, encoding="utf-8")
        manifest = seal_artifacts(run_dir, run_id="run-1", expected_scenarios=1)
        verified = load_artifact_manifest(run_dir, verify=True)
        assert verified.digest == manifest.digest
        ev = verified.scenarios[0]
        assert ev.visual_timeline_path == "runs/run-1/buy_sku/visual/timeline.json"
        assert len(ev.screenshot_paths) >= 1
        if HAS_FFMPEG:
            assert "runs/run-1/buy_sku/visual/recording.webm" in ev.recording_paths
            assert vis["video_path"] is not None
    finally:
        browser.close()
        proxy.close()
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not (HAS_CHROMIUM and HAS_DESKTOP_BINS), reason="Chromium + Xvfb/Openbox/xdotool/scrot/xauth required")
def test_real_subprocess_desktop_cua_agent_e2e_and_guard_attribution(tmp_path: Path):
    server, orders = _start_shop_server()
    port = server.server_address[1]
    run_dir = tmp_path / "artifacts"
    scen_dir = run_dir / "runs" / "run-2" / "desktop_report"
    scen_dir.mkdir(parents=True)
    recorder = VisualRecorder(scen_dir / "visual")
    desktop = DesktopSession(tmp_path / "w2", width=1280, height=800, recorder=recorder)
    try:
        desktop.start()
        if HAS_FFMPEG:
            assert recorder.start_desktop_video(
                display=desktop.display,
                width=1280,
                height=800,
                fps=4,
                xauthority=str(desktop.xauthority),
            )
        world = _make_hosted_world(desktop=desktop)
        world.browser_navigate(f"http://127.0.0.1:{port}/")

        # Real standalone customer CUA agent subprocess using DISPLAY + XAUTHORITY + ALK_DESKTOP_URL + ALK_DESKTOP_TOKEN
        cua_script = tmp_path / "customer_cua_agent.py"
        cua_script.write_text(
            """
import json, os, urllib.request
from pathlib import Path

desk = os.environ["ALK_DESKTOP_URL"]
tok = os.environ["ALK_DESKTOP_TOKEN"]
ws = Path(os.environ["ALK_DESKTOP_WORKSPACE"])
headers = {"Authorization": f"Bearer {tok}"}

# 1. Take screenshot via alk-desktopd
with urllib.request.urlopen(urllib.request.Request(f"{desk}/screenshot", headers=headers), timeout=10) as r:
    png = r.read()
assert png[:8] == bytes.fromhex('89504e470d0a1a0a')

# 2. Perform mouse action through WorldDoor
req = urllib.request.Request(
    f"{desk}/action",
    data=json.dumps({"action": "click", "x": 150, "y": 150}).encode("utf-8"),
    headers={"Content-Type": "application/json", **headers},
    method="POST",
)
with urllib.request.urlopen(req, timeout=10) as r:
    assert json.loads(r.read())["ok"] is True

# 3. Read page state and write summary file to desktop workspace
with urllib.request.urlopen(urllib.request.Request(f"{desk}/state", headers=headers), timeout=10) as r:
    st = json.loads(r.read())
(ws / "summary.txt").write_text("title=" + st["browser"]["title"], encoding="utf-8")
print("Desktop workflow complete")
""",
            encoding="utf-8",
        )
        done = subprocess.run(
            [sys.executable, str(cua_script)],
            env={**os.environ, **desktop.environment()},
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        assert "Desktop workflow complete" in done.stdout
        time.sleep(0.5)
        recorder.stop_and_finalize()

        ro = world.read_only()
        assert ro.read_file("desktop", "summary.txt") == "title=Future Shop"
        desk_kind = resolve("desktop")
        assert "summary.txt" in desk_kind.values_present(ro)
        assert desk_kind.mutable_state(ro)["desktop_actions"] >= 1
        with pytest.raises(WorldReadOnly):
            ro.desktop_action({"action": "click", "x": 1, "y": 1})

        # Verify fake-completion & stuck-loop guard catches a lying/looping CUA agent
        fake_guard = evaluate_cua_guards(
            ro,
            claimed_done=True,
            state_passed=False,
            timeline_steps=[
                {"surface": "desktop", "action": "click", "x": 10, "y": 10, "changed": False},
                {"surface": "desktop", "action": "click", "x": 10, "y": 10, "changed": False},
                {"surface": "desktop", "action": "click", "x": 10, "y": 10, "changed": False},
            ],
            transcript="Done!",
        )
        assert fake_guard["fake_completion"] is True
        assert fake_guard["stuck_loop_detected"] is True
        assert "action_policy" in fake_guard["cua_sublayers"]
        assert "reasoning_memory" in fake_guard["cua_sublayers"]
        assert fake_guard["passed_guards"] is False

        # Seal desktop artifacts (video + frames + timeline)
        (scen_dir / "result.json").write_text(
            json.dumps({"ended": "finished", "transcript": done.stdout}), encoding="utf-8"
        )
        (scen_dir / "transcript.txt").write_text(done.stdout, encoding="utf-8")
        manifest = seal_artifacts(run_dir, run_id="run-2", expected_scenarios=1)
        assert manifest.scenarios[0].visual_timeline_path == "runs/run-2/desktop_report/visual/timeline.json"
        if HAS_FFMPEG:
            assert "runs/run-2/desktop_report/visual/recording.webm" in manifest.scenarios[0].recording_paths
    finally:
        desktop.close()
        server.shutdown()
        server.server_close()
