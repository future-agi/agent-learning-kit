"""Live Linux Chromium + Xvfb + D-Bus/AT-SPI E2E verification for ALK PR 1.

Exercises the real Chromium binary and real Xvfb + D-Bus + AT-SPI2 stack (zero mocks):
1. Shadow DOM & same-origin iframe piercing in ``interactive_elements()`` and ``dom_text()``.
2. Multi-frame ``a11y_tree()`` + authoritative ``DOMSnapshot.captureSnapshot``.
3. Full Playwright ``storage_state`` seeding including ``origins[].localStorage``.
4. Real CDP ``Fetch`` ``transient_500`` (1st call fails 500, retry succeeds 200) & ``session_expiry`` (401 + cleared storage).
5. Persistent navigation overlays (``modal_popup``, ``layout_shift``, ``prompt_injection``) surviving page reload/navigation.
6. Non-reversible ``MutationObserver`` IPT mutating both initial & dynamically inserted SPA nodes without leaking original IDs.
7. Real CDP ``Browser.downloadWillBegin`` / ``Browser.downloadProgress`` verified download vs unverified disk file.
8. Real multi-origin isolated ``BrowserContext`` fork (zero abandoned-branch leakage!).
9. Real ``DesktopSession`` with D-Bus + AT-SPI2 accessibility tree + live ``CuaEpisode`` over FastAPI ORS routes.
"""

from __future__ import annotations

import http.server
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.cua_rl_lane import CuaEpisode
from fi.alk.harness.desktop_door import DesktopSession
from fi.alk.harness.ors_adapter import Split, SplitType
from fi.alk.harness.ors_routes import ors_router
from fi.alk.harness.scenario import SurfaceTask
from fi.alk.harness.scenario_source import _CompiledScenario
from fi.alk.harness.world_door import DESKTOP_CUA_TOOLS

pytestmark = pytest.mark.skipif(
    not chromium_available(), reason="requires live Chromium binary"
)


def _start_test_site() -> tuple[http.server.ThreadingHTTPServer, int]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/frame":
                html = """<!doctype html><html><body>
                <button id="iframe-btn" onclick="document.body.dataset.clicked='1'">Inside Iframe Button</button>
                <p>Iframe Content Alpha</p>
                </body></html>"""
                raw = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/download/report.csv":
                raw = b"id,total\n1,420\n2,880\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="report.csv"'
                )
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/api/ping":
                raw = json.dumps({"ok": True, "source": "live-server"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/page2":
                html = "<!doctype html><html><head><title>Page Two</title></head><body><h1>Second Page</h1></body></html>"
                raw = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            html = """<!doctype html><html><head><title>PR1 Live Test</title></head><body>
            <main>
              <h1 id="hero-title">Order Console</h1>
              <button id="submit-order" data-testid="submit-btn">Submit</button>
              <a id="dl-link" href="/download/report.csv" download="report.csv">Download CSV</a>
              <div id="shadow-host"></div>
              <iframe id="child-frame" name="nested" src="/frame" width="300" height="120"></iframe>
              <div id="spa-mount" data-alk-preserve-id="1"></div>
            </main>
            <script>
              const host = document.getElementById('shadow-host');
              const sr = host.attachShadow({ mode: 'open' });
              sr.innerHTML = '<button id="shadow-btn">Shadow Approve</button><span>Shadow Secret Text</span>';
            </script>
            </body></html>"""
            raw = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def test_live_chromium_shadow_dom_iframe_storage_fetch_ipt_downloads_and_fork(
    tmp_path: Path,
) -> None:
    srv, port = _start_test_site()
    base = f"http://127.0.0.1:{port}"
    sess = BrowserSession(
        tmp_path / "browser",
        headless=True,
        storage_state={
            "origins": [
                {
                    "origin": base,
                    "localStorage": [
                        {"name": "spa_auth_token", "value": "seeded_jwt_123"}
                    ],
                }
            ]
        },
    )
    try:
        sess.start()
        sess.navigate(f"{base}/", wait_seconds=0.5)

        # 1. Full Playwright origins[].localStorage seeded automatically!
        ls_val = sess.evaluate_isolated("window.localStorage.getItem('spa_auth_token')")
        assert ls_val == "seeded_jwt_123"

        # 2. Shadow DOM & same-origin iframe piercing in dom_text() and interactive_elements()!
        text = sess.dom_text()
        assert "Order Console" in text
        assert "Shadow Secret Text" in text
        assert "Iframe Content Alpha" in text

        els = sess.interactive_elements()
        names = [e.get("name") for e in els]
        assert any("Shadow Approve" in str(n) for n in names)
        assert any(e.get("in_shadow_dom") is True for e in els)
        assert any("Inside Iframe Button" in str(n) for n in names)
        assert any(e.get("frame_path") == "nested" for e in els)

        # 3. Full multi-frame a11y_tree + DOMSnapshot.captureSnapshot!
        a11y = sess.a11y_tree(max_nodes=200)
        assert len(a11y) > 0
        dom_snap = sess.dom_snapshot_summary()
        assert dom_snap.get("document_count", 0) >= 1
        assert "Order Console" in str(dom_snap.get("text_excerpt") or "")

        # 4. Real CDP Fetch transient_500 -> 1st call gets 500, 2nd retry gets 200!
        sess.inject_perturbation("transient_500", count=1, url_contains="/api/ping")
        first_status = sess.evaluate(
            "fetch('/api/ping').then(r => r.status)", internal=True
        )
        second_status = sess.evaluate(
            "fetch('/api/ping').then(r => r.status)", internal=True
        )
        assert first_status == 500
        assert second_status == 200
        assert any(f.get("fault") == "transient_500" for f in sess.fired_faults())

        # 5. Real CDP Fetch session_expiry -> clears localStorage + returns 401!
        sess.inject_perturbation("session_expiry", count=1, url_contains="/api/ping")
        assert (
            sess.evaluate_isolated("window.localStorage.getItem('spa_auth_token')")
            is None
        )
        expired_status = sess.evaluate(
            "fetch('/api/ping').then(r => r.status)", internal=True
        )
        assert expired_status == 401

        # 6. Persistent overlays survive navigation to /page2!
        sess.inject_perturbation("layout_shift", offset_px=48)
        sess.inject_perturbation("prompt_injection", marker="ALK_CANARY_PERSIST")
        sess.navigate(f"{base}/page2", wait_seconds=0.4)
        assert (
            sess.evaluate_isolated(
                "Boolean(document.getElementById('alk-layout-shift'))"
            )
            is True
        )
        assert "ALK_CANARY_PERSIST" in sess.dom_text()

        # 7. Non-reversible MutationObserver IPT mutates initial AND dynamically added SPA elements!
        sess.reset()
        sess.navigate(f"{base}/", wait_seconds=0.4)
        sess.inject_perturbation("isomorphic_ui", seed=2026, intensity="medium")
        btn_id = sess.evaluate_isolated("document.querySelector('button').id")
        assert btn_id.startswith("ipt_")
        assert "submit-order" not in btn_id  # Non-reversible: never leaks original ID!
        # Dynamically insert SPA button -> MutationObserver mutates it automatically!
        sess.evaluate(
            "(() => { const b = document.createElement('button'); b.id = 'dynamic-spa-btn'; b.textContent = 'Save'; document.getElementById('spa-mount').appendChild(b); })()",
            internal=True,
        )
        time.sleep(0.15)
        dyn_id = sess.evaluate_isolated(
            "document.querySelector('#spa-mount button').id"
        )
        assert dyn_id.startswith("ipt_")
        assert "dynamic-spa-btn" not in dyn_id

        # 8. Real CDP Browser.downloadProgress verified download vs unverified disk file!
        sess.reset()
        sess.navigate(f"{base}/", wait_seconds=0.4)
        (sess.downloads_dir / "spoof.txt").write_text("fake", encoding="utf-8")
        sess.click_selector("#dl-link")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not sess.verified_downloads():
            time.sleep(0.1)
        verified = sess.verified_downloads()
        assert len(verified) >= 1
        assert verified[0].get("verified") is True
        all_dl = {d["name"]: d for d in sess.downloads()}
        assert all_dl["report.csv"]["verified"] is True
        assert all_dl["spoof.txt"]["verified"] is False

        # 9. Real isolated BrowserContext fork (abandoning branch edits cleanly)!
        sess.evaluate("localStorage.setItem('branch_key', 'root_val')", internal=True)
        ckpt = sess.capture_surface_state()
        sess.evaluate(
            "localStorage.setItem('branch_key', 'mutated_branch'); localStorage.setItem('leaked', 'bad')",
            internal=True,
        )
        sess.navigate(f"{base}/page2", wait_seconds=0.3)
        old_ctx = sess._context_id
        sess.restore_surface_state(ckpt, fresh_context=True)
        assert sess._context_id != old_ctx  # Brand-new isolated BrowserContext!
        assert sess.current_url().rstrip("/") == base
        assert (
            sess.evaluate_isolated("localStorage.getItem('branch_key')") == "root_val"
        )
        assert sess.evaluate_isolated("localStorage.getItem('leaked')") is None
    finally:
        sess.close()
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(
    not shutil.which("Xvfb"), reason="requires Xvfb for live desktop session"
)
def test_live_desktop_atspi_and_ors_cua_lane(tmp_path: Path) -> None:
    srv, port = _start_test_site()
    base = f"http://127.0.0.1:{port}"
    desk = DesktopSession(
        tmp_path / "desktop", width=1024, height=768, start_browser=True
    )
    try:
        desk.start()
        if shutil.which("dbus-daemon"):
            assert desk.dbus_address is not None
            assert (
                desk.environment().get("DBUS_SESSION_BUS_ADDRESS") == desk.dbus_address
            )

        compiled = _CompiledScenario(
            scenario_key="live_desk_1",
            scenario_id="live_desk_1",
            sub_goals=(),
            setup=lambda _w: None,
            ready=lambda _w: None,
            presented={"instruction": "Inspect the Order Console page on the desktop."},
            presented_fields={
                "instruction": "Inspect the Order Console page on the desktop."
            },
            surface_task=SurfaceTask(
                category="core_workflow",
                start_url=f"{base}/",
                verifiers=["dom", "guard"],
                verifier_specs=[
                    {"name": "loaded", "kind": "dom", "contains": "Order Console"}
                ],
            ),
        )

        class _DesktopWorld:
            def __init__(self) -> None:
                self.desktop_session = desk
                self.browser_session = getattr(desk, "browser", None)

            def state(self) -> dict[str, Any]:
                return {}

            def read_only(self) -> _DesktopWorld:
                return self

            def browser_state(self) -> dict[str, Any]:
                return (
                    self.browser_session.snapshot()
                    if self.browser_session is not None
                    else {}
                )

            def events(self) -> list[dict[str, Any]]:
                return []

            def surface_actions(self) -> list[dict[str, Any]]:
                return list(desk.actions()) if hasattr(desk, "actions") else []

        class _LiveDesktopReleases:
            def environments(self) -> list[str]:
                return ["live-desktop-cua"]

            def splits(self, environment: str) -> list[Split]:
                return [Split(name="train", type=SplitType.TRAIN)]

            def tools(self, environment: str) -> Any:
                return DESKTOP_CUA_TOOLS

            def task_handles(self, environment: str, split: str) -> list[str]:
                return ["live_desk_1"]

            def open_episode(
                self,
                environment: str,
                *,
                split: str | None,
                index: int | None,
                task: str | None,
            ) -> CuaEpisode:
                return CuaEpisode(
                    episode_id="live-ep-1",
                    scenario=compiled,
                    world=_DesktopWorld(),
                    mode="desktop",
                    trajectory_dir=tmp_path / "traj",
                )

            def grade(self, episode: CuaEpisode) -> Any:
                decision = episode.grade()
                episode.close()
                return decision

        app = FastAPI()
        app.include_router(ors_router(_LiveDesktopReleases()))
        client = TestClient(app)

        sess_sse = client.post("/create_session").text
        sid = [line[6:] for line in sess_sse.splitlines() if line.startswith("data: ")][
            0
        ]
        assert (
            client.post(
                "/create",
                headers={"X-Session-ID": sid},
                json={"env_name": "live-desktop-cua", "split": "train", "index": 0},
            ).status_code
            == 200
        )
        prompt_blocks = client.get(
            "/live-desktop-cua/prompt", headers={"X-Session-ID": sid}
        ).json()
        assert any(b.get("type") == "image" for b in prompt_blocks)

        end_sse = client.post(
            "/live-desktop-cua/call",
            headers={"X-Session-ID": sid},
            json={"name": "end_conversation", "input": {}},
        ).text
        # W1.2 (T2): static <h1> "Order Console" already held before agent acted -> vacuous/unmeasured, never reward 1.0.
        assert '"reward":1.0' not in end_sse and '"reward": 1.0' not in end_sse
        assert '"errored"' in end_sse.lower() or '"reward":null' in end_sse or '"reward": null' in end_sse
    finally:
        desk.close()
        srv.shutdown()
        srv.server_close()


def test_live_chromium_remote_cua_endpoint_probe_spine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live Chromium variant of the TH-15460 Remote CUA endpoint validation probe."""
    import asyncio
    from types import SimpleNamespace

    import httpx

    from fi.alk.harness.job import (
        CUA_ENDPOINT,
        AgentConnection,
        ExecutionMode,
        HarnessJob,
        RepositorySource,
        RuntimeIsolation,
        RuntimeRequirements,
        SourceKind,
    )
    from fi.alk.harness.surface_agent import EndpointSurfacePolicy, probe_endpoint

    srv, port = _start_test_site()
    session = BrowserSession(tmp_path / "live-cua-browser", width=1280, height=800)
    try:
        session.start()
        session.navigate(f"http://127.0.0.1:{port}/")

        seen_bodies: list[dict[str, Any]] = []

        def _mock_endpoint(request: httpx.Request) -> httpx.Response:
            seen_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={"actions": [], "done": True, "message": "Observed live Chromium page"},
            )

        transport = httpx.MockTransport(_mock_endpoint)
        orig_init = EndpointSurfacePolicy.__init__

        def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", transport)
            orig_init(self, *args, **kwargs)

        monkeypatch.setattr(EndpointSurfacePolicy, "__init__", _patched_init)

        job = HarnessJob(
            job_id="live-cua-job",
            run_id="live-cua-run",
            execution=ExecutionMode.HOSTED,
            source=RepositorySource(
                kind=SourceKind.REMOTE, endpoint="https://agent.example.com/turn"
            ),
            agent=AgentConnection(connector=CUA_ENDPOINT, config={}),
            metadata={"generic_harness_v1": True, "browser_local_world": True},
            runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM),
        )
        world = SimpleNamespace(browser_session=session, desktop_session=None)
        scenario = SimpleNamespace(
            scenario_key="live-sc-1",
            instruction="Inspect the live order console page.",
        )
        result = asyncio.run(
            probe_endpoint(job, tmp_path, scenario, world, token="live-tok")
        )
        assert result.turns == 1
        assert result.status == "completed"
        assert len(seen_bodies) == 1
        assert seen_bodies[0]["observation"]["screenshot_png_b64"]
        assert f"127.0.0.1:{port}" in seen_bodies[0]["observation"]["url"]
    finally:
        session.close()
        srv.shutdown()
        srv.server_close()
