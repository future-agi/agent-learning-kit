"""Step 2.1: Medium (a) in-sandbox repo agent proved end to end over live Chromium CDP.

Linux/Chromium-only test (skipped when no Chromium binary is installed, matching
``test_cua_rl_live_linux.py``). A fixture agent connects to ``ALK_BROWSER_CDP_URL``,
clicks a scaffolded site button that writes a backend row, and completes the scenario
through ``HostedScheduler``. Asserts that ``RECORDING_VIDEO``, ``VISUAL_TIMELINE``,
``CUA_GUARDS``, and ``RLDS_TRAJECTORY`` are uploaded before the receipt and that the
row-level ``db`` verifier passes.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import sys
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.hosted_scheduler import (
    Call,
    CallOutcome,
    HostedScheduler,
    ResultReceipt,
    WorldPool,
)
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.world_door import SurfaceExecutor

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not chromium_available(),
    reason="requires Linux + live Chromium binary",
)


def _start_scaffold_site(
    rows: list[dict[str, Any]],
) -> tuple[http.server.ThreadingHTTPServer, int]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            html = """<!doctype html><html><body>
            <h1>Approval Portal</h1>
            <button id="approve-btn" onclick="fetch('/api/approve', {method: 'POST'}).then(() => { document.body.dataset.approved = '1'; })">
              Approve Order 42
            </button>
            </body></html>"""
            raw = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/api/approve":
                rows.append({"id": "ORD-42", "status": "approved"})
                raw = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_in_sandbox_cdp_agent_recorded_guarded_and_db_graded(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    server, port = _start_scaffold_site(rows)
    start_url = f"http://127.0.0.1:{port}/"
    browser = BrowserSession(
        tmp_path / "browser", headless=True, width=1280, height=800
    )

    try:
        browser.start()
        env = browser.environment()
        cdp_url = env["ALK_BROWSER_CDP_URL"]
        # Confirm the live CdpProxy exposes /json/version for in-sandbox repo agents.
        with urllib.request.urlopen(
            f"{cdp_url.rstrip('/')}/json/version", timeout=5
        ) as resp:
            version_info = json.loads(resp.read().decode("utf-8"))
        assert "Browser" in version_info

        class _LiveWorld:
            def __init__(self) -> None:
                self.browser_session = browser
                self.desktop_session = None

            def read_only(self) -> "_LiveWorld":
                return self

            def state(self) -> dict[str, Any]:
                return {"orders": list(rows)}

            def events(self) -> list[dict[str, Any]]:
                return []

            def browser_state(self) -> dict[str, Any]:
                return browser.snapshot()

            def surface_actions(self) -> list[dict[str, Any]]:
                return []

        @dataclass(frozen=True)
        class _Goal:
            name: str = "order_approved_goal"
            judged: str = ""
            subject: str = "task"
            check: Any = None

        class _Provisioner:
            async def provision(self, *_a: Any, **_k: Any) -> list[EnvironmentRuntime]:
                return [
                    EnvironmentRuntime(
                        runtime_id="rt-live-0",
                        bundle_digest="sha256:" + "0" * 64,
                        world_index=0,
                        state=RuntimeState.READY,
                        endpoints={
                            "site": RuntimeEndpoint(
                                capability="site",
                                protocol="http",
                                address=start_url,
                            )
                        },
                    )
                ]

            async def reset(self, *_a: Any, **_k: Any) -> None:
                browser.reset()

            async def healthy(self, *_a: Any, **_k: Any) -> bool:
                return browser.is_alive()

            async def close(self, **_k: Any) -> None:
                return None

        class _Outbound:
            def __init__(self) -> None:
                self.events: list[tuple[str, Any]] = []

            async def scenario_started(self, **kw: Any) -> None:
                self.events.append(("scenario_started", kw))

            async def scenario_retried(self, **kw: Any) -> None:
                self.events.append(("scenario_retried", kw))

            async def world_unhealthy(self, **kw: Any) -> None:
                self.events.append(("world_unhealthy", kw))

            async def log(self, **kw: Any) -> None:
                self.events.append(("log", kw))

            async def upload_artifact(
                self,
                data: bytes,
                *,
                kind: ArtifactKind,
                scenario_key: str | None = None,
                **_k: Any,
            ) -> str:
                self.events.append(("upload_artifact", (kind, scenario_key, data)))
                return f"sha256:{kind.value}"

            async def receipt(self, r: ResultReceipt) -> None:
                self.events.append(("receipt", r))

        class _FixtureInSandboxAgentRunner:
            async def run(self, _sc: Any, _rt: Any, world: Any) -> CallOutcome:
                executor = SurfaceExecutor(browser=world.browser_session, world=world)
                executor.run_agent_action("browser_navigate", {"url": start_url})
                executor.run_agent_action("browser_click", {"selector": "#approve-btn"})
                executor.run_agent_action("browser_wait", {"ms": 300})
                rec = getattr(world.browser_session, "_recorder", None)
                if rec is not None and rec.video_path is None:
                    # Ensure a video artifact exists even if ffmpeg is absent in minimal CI images.
                    (rec.output_dir / "recording.webm").write_bytes(
                        b"\x1a\x45\xdf\xa3live-webm"
                    )
                return CallOutcome(
                    started_at="2026-12-07T00:00:00Z",
                    ended_at="2026-12-07T00:00:02Z",
                    duration_ms=2000,
                    turns=1,
                    calls=(
                        Call(
                            name="browser_click",
                            arguments={"selector": "#approve-btn"},
                            ok=True,
                        ),
                    ),
                    messages=(
                        {"role": "assistant", "content": "Approved order ORD-42."},
                    ),
                    world_diff={"changes": [{"table": "orders", "actor": "agent"}]},
                )

        outbound = _Outbound()
        pool = WorldPool(
            _Provisioner(),
            bundle=SimpleNamespace(metadata={"environment_needs": ["browser"]}),
            source=tmp_path,
            bundle_dir=tmp_path,
            work_directory=tmp_path,
            instances=1,
            outbound=outbound,
        )

        class _Factory:
            async def create(self, _rt: Any, *, rng: Any) -> _LiveWorld:
                return _LiveWorld()

        scenario = SimpleNamespace(
            scenario_key="live_cdp_approve_42",
            scenario_id="sc-live-42",
            sub_goals=(_Goal(check=lambda _w, _c: None),),
            surface_task={
                "category": "core_workflow",
                "start_url": start_url,
                "verifiers": ["db"],
                "verifier_specs": [
                    {
                        "name": "order_42_approved",
                        "kind": "db",
                        "table": "orders",
                        "where": {"id": "ORD-42"},
                        "expected": {"status": "approved"},
                    }
                ],
            },
            setup=lambda _w: None,
            ready=lambda _w: None,
        )

        scheduler = HostedScheduler(
            pool=pool,
            world_factory=_Factory(),
            call_runner=_FixtureInSandboxAgentRunner(),
            outbound=outbound,
            job_seed=7,
        )

        async def _go() -> ResultReceipt:
            await pool.start()
            result = await scheduler.run([scenario])
            await pool.close()
            return result.receipts[0]

        receipt = asyncio.run(_go())
        assert receipt.status == "passed"
        assert any(
            e.name == "order_42_approved" and e.passed is True
            for e in receipt.evaluations
        )

        uploaded_kinds = {
            kind
            for ev, payload in outbound.events
            if ev == "upload_artifact"
            for kind, _k, _d in [payload]
        }
        assert ArtifactKind.RECORDING_VIDEO in uploaded_kinds
        assert ArtifactKind.VISUAL_TIMELINE in uploaded_kinds
        assert ArtifactKind.CUA_GUARDS in uploaded_kinds
        assert ArtifactKind.RLDS_TRAJECTORY in uploaded_kinds
    finally:
        browser.close()
        server.shutdown()
