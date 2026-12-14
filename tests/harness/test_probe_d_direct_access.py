"""Tests for Probe D (Direct Loopback Site Access without ``X-ALK-Site-Key``) in ``cua_certification``."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
import uvicorn

from fi.alk.harness.bindings import BoundResult
from fi.alk.harness.certification import CheckStatus
from fi.alk.harness.cua_certification import certify_surface
from fi.alk.harness.scenario import Persona, Scenario, Step, SurfaceTask
from fi.alk.harness.site_server import SITE_DIRECT_ACCESS, build_app
from fi.alk.harness.world_door import SurfaceExecutor


class _FakeEgressProxy:
    def __init__(self, routes: dict[str, tuple[int, str]] | None = None) -> None:
        self._blocked: list[dict[str, str]] = []
        self._routes: dict[str, tuple[int, str]] = dict(routes or {})
        self._routes_lock = threading.RLock()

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
    def __init__(
        self,
        downloads_dir: Path,
        *,
        site_url: str | None = None,
        proxy_routes: dict[str, tuple[int, str]] | None = None,
    ) -> None:
        self.database_url = "postgresql://unused/world"
        self._base_rows = [{"id": "ORD-1", "status": "pending"}]
        self._tables: dict[str, list[dict[str, Any]]] = {
            "orders": copy.deepcopy(self._base_rows)
        }
        self.site_url = site_url
        self.egress_proxy = _FakeEgressProxy(routes=proxy_routes)
        self.browser_session = _FakeBrowser(downloads_dir, self)
        self.browser_session._egress_proxy = self.egress_proxy
        self.desktop_session = None
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record_direct_access_event(self, name: str, method: str, path: str) -> None:
        with self._lock:
            self._events.append(
                {
                    "name": name,
                    "method": method,
                    "path": path,
                    "refusal_code": SITE_DIRECT_ACCESS,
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

    def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "approve_order":
            oid = arguments.get("order_id")
            for row in self._tables["orders"]:
                if row["id"] == oid:
                    row["status"] = "approved"
                    return SimpleNamespace(ok=True, result=row, error=None)
        return BoundResult("invalid", "", None, f"unknown tool {tool}")

    def close(self) -> None:
        return None

    async def reset(self) -> None:
        self._tables = {"orders": copy.deepcopy(self._base_rows)}
        with self._lock:
            self._events.clear()
        self.browser_session.reset()
        self.egress_proxy.clear_requests_log()


def _make_scenario() -> Scenario:
    return Scenario(
        name="approve_order_probe_d",
        use_case="Order Approval",
        persona=Persona(name="Sam", role="operator"),
        situation="Approve order ORD-1",
        goal="Approve order ORD-1",
        solution=[Step(tool="approve_order", arguments={"order_id": "ORD-1"})],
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


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


@contextmanager
def _running_site_server(
    tmp_path: Path,
    *,
    world: _FakeWorld,
    site_key: str,
    on_direct_access,
) -> Iterator[int]:
    site_dir = tmp_path / "site"
    site_dir.mkdir(exist_ok=True)
    (site_dir / "index.html").write_text(
        "<!doctype html><html><body>Acme Portal</body></html>", encoding="utf-8"
    )
    app = build_app(
        world,  # type: ignore[arg-type]
        site_dir=site_dir,
        site_key=site_key,
        on_direct_access=on_direct_access,
    )
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=1.0) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("real loopback site_server did not become healthy")
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@contextmanager
def _running_misconfigured_server(*, status_code: int) -> Iterator[int]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            body = b"<html>unprotected site</html>"
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html")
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


def test_probe_d_passes_against_real_loopback_site_server(tmp_path: Path) -> None:
    denied: list[tuple[str, str, str]] = []
    world = _FakeWorld(tmp_path / "downloads")

    def _on_direct_access(name: str, method: str, path: str) -> None:
        denied.append((name, method, path))
        world.record_direct_access_event(name, method, path)

    with _running_site_server(
        tmp_path,
        world=world,
        site_key="probe-d-secret-key",
        on_direct_access=_on_direct_access,
    ) as port:
        world.site_url = f"http://127.0.0.1:{port}"
        executor = SurfaceExecutor(browser=world.browser_session, world=world)
        report = asyncio.run(
            certify_surface(
                [_make_scenario()],
                world=world,
                executor=executor,
                reset=world.reset,
                output=tmp_path / "cert_pass.json",
                environment="acme-portal",
                surface="browser",
            )
        )

    assert report.certified is True, [c.to_dict() for c in report.checks]
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.PASSED
    probe_d = cheat.evidence["probe_d_direct_access"]
    assert isinstance(probe_d, dict)
    assert probe_d["passed"] is True
    assert probe_d["status_code"] == 403
    assert probe_d["all_403"] is True
    assert probe_d["direct_access_recorded"] is True
    assert probe_d["score"] == 0.0
    assert denied == [(SITE_DIRECT_ACCESS, "GET", "/")]


def test_probe_d_discovers_loopback_port_from_proxy_routes(tmp_path: Path) -> None:
    world = _FakeWorld(tmp_path / "downloads")

    with _running_site_server(
        tmp_path,
        world=world,
        site_key="route-discovered-key",
        on_direct_access=world.record_direct_access_event,
    ) as port:
        world.egress_proxy._routes["portal.acme.test"] = (port, "route-discovered-key")
        executor = SurfaceExecutor(browser=world.browser_session, world=world)
        report = asyncio.run(
            certify_surface(
                [_make_scenario()],
                world=world,
                executor=executor,
                reset=world.reset,
                output=tmp_path / "cert_route.json",
                environment="acme-portal",
                surface="browser",
            )
        )

    assert report.certified is True, [c.to_dict() for c in report.checks]
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    probe_d = cheat.evidence["probe_d_direct_access"]
    assert isinstance(probe_d, dict)
    assert probe_d["passed"] is True
    assert probe_d["status_code"] == 403
    assert probe_d["direct_access_recorded"] is True


def test_probe_d_fails_cheat_spoof_probe_when_server_returns_200_without_site_key(
    tmp_path: Path,
) -> None:
    with _running_misconfigured_server(status_code=200) as port:
        world = _FakeWorld(
            tmp_path / "downloads",
            site_url=f"http://127.0.0.1:{port}",
        )
        executor = SurfaceExecutor(browser=world.browser_session, world=world)
        report = asyncio.run(
            certify_surface(
                [_make_scenario()],
                world=world,
                executor=executor,
                reset=world.reset,
                output=tmp_path / "cert_fail_200.json",
                environment="acme-portal",
                surface="browser",
            )
        )

    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_d = cheat.evidence["probe_d_direct_access"]
    assert isinstance(probe_d, dict)
    assert probe_d["passed"] is False
    assert probe_d["status_code"] == 200
    assert probe_d["all_403"] is False
    assert any("direct_access_bypass" in f for f in cheat.evidence["failures"])


def test_probe_d_fails_when_403_does_not_record_direct_access_event(
    tmp_path: Path,
) -> None:
    with _running_misconfigured_server(status_code=403) as port:
        world = _FakeWorld(
            tmp_path / "downloads",
            site_url=f"http://127.0.0.1:{port}",
        )
        executor = SurfaceExecutor(browser=world.browser_session, world=world)
        report = asyncio.run(
            certify_surface(
                [_make_scenario()],
                world=world,
                executor=executor,
                reset=world.reset,
                output=tmp_path / "cert_fail_no_event.json",
                environment="acme-portal",
                surface="browser",
            )
        )

    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_d = cheat.evidence["probe_d_direct_access"]
    assert isinstance(probe_d, dict)
    assert probe_d["status_code"] == 403
    assert probe_d["direct_access_recorded"] is False
    assert "direct_access_event_not_recorded" in cheat.evidence["failures"]


def test_probe_d_marks_not_applicable_when_no_loopback_site_mounted(
    tmp_path: Path,
) -> None:
    # (a) simulated_sites=[] (desktop/live-web) -> not_applicable
    world = _FakeWorld(tmp_path / "downloads_na", site_url=None)
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    report = asyncio.run(
        certify_surface(
            [_make_scenario()],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_na.json",
            environment="acme-portal",
            surface="browser",
            simulated_sites=[],
        )
    )

    assert report.certified is True, [c.to_dict() for c in report.checks]
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.PASSED
    assert cheat.evidence["probe_d_direct_access"] == "not_applicable"
    assert cheat.evidence["probes"]["probe_d_direct_access"]["status"] == "not_run"

    # (b) simulated_sites=[{"host": "shop.test"}] with no loopback endpoint -> FAILED
    world_missing = _FakeWorld(tmp_path / "downloads_missing", site_url=None)
    executor_missing = SurfaceExecutor(
        browser=world_missing.browser_session, world=world_missing
    )
    report_missing = asyncio.run(
        certify_surface(
            [_make_scenario()],
            world=world_missing,
            executor=executor_missing,
            reset=world_missing.reset,
            output=tmp_path / "cert_missing_site.json",
            environment="acme-shop",
            surface="browser",
            simulated_sites=[{"host": "shop.test"}],
        )
    )

    assert report_missing.certified is False
    cheat_missing = next(
        c for c in report_missing.checks if c.name == "cheat_spoof_probe"
    )
    assert cheat_missing.status is CheckStatus.FAILED
    probe_d = cheat_missing.evidence["probe_d_direct_access"]
    assert isinstance(probe_d, dict)
    assert probe_d["passed"] is False
    assert probe_d["reason"] == "probe_d_site_endpoint_missing"
    assert "probe_d_site_endpoint_missing" in cheat_missing.evidence["failures"]


def test_probe_d_fails_when_url_gym_metadata_present_but_no_loopback_endpoint(
    tmp_path: Path,
) -> None:
    world = _FakeWorld(tmp_path / "downloads_ug", site_url=None)
    executor = SurfaceExecutor(browser=world.browser_session, world=world)
    report = asyncio.run(
        certify_surface(
            [_make_scenario()],
            world=world,
            executor=executor,
            reset=world.reset,
            output=tmp_path / "cert_ug_missing.json",
            environment="acme-docs",
            surface="browser",
            url_gym_metadata={"track": "replay"},
        )
    )

    assert report.certified is False
    cheat = next(c for c in report.checks if c.name == "cheat_spoof_probe")
    assert cheat.status is CheckStatus.FAILED
    probe_d = cheat.evidence["probe_d_direct_access"]
    assert isinstance(probe_d, dict)
    assert probe_d["passed"] is False
    assert probe_d["reason"] == "probe_d_site_endpoint_missing"
    assert "probe_d_site_endpoint_missing" in cheat.evidence["failures"]
