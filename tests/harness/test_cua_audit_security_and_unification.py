"""Comprehensive regression tests for all P0 & P1 security, unification, guard-enforcement,
OpenEnv, curriculum, E2B desktop template, and CI fixes from the PR #547 audit."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib import error, request

import pytest
import yaml

from fi.alk.harness import browser_door, browser_runtime, desktop_door
from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.browser_door import (
    _PIPE_EXEC_HELPER,
    CdpPipeTransport,
    CdpProxy,
    find_chromium,
)
from fi.alk.harness.desktop_door import DesktopSession, _normalize_key_tokens
from fi.alk.harness.egress_proxy import EgressProxy, is_forbidden_ip
from fi.alk.harness.run.grade import evaluate_cua_guards
from fi.alk.harness.scenario import (
    Scenario,
    SurfaceTask,
    compile_curriculum_rungs,
)
from fi.alk.harness.scenario_tools import _unlisted_actors
from fi.alk.harness.world_door import Executed, MemoryLog, ToolCall, WorldDoor


# ---------------------------------------------------------------------------
# 1. P0 xdotool command injection & desktop_door hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_keys",
    [
        ["a", "exec", "/bin/sh", "-c", "id"],
        ["exec"],
        ["search", "--name", "xterm"],
        ["windowkill"],
        ["--clearmodifiers"],
        ["Return;id"],
        ["/bin/sh"],
        "a exec /bin/sh",
        "Control_L+exec",
    ],
)
def test_p0_xdotool_key_rejects_command_injection_tokens(
    tmp_path: Path, bad_keys: Any
) -> None:
    ds = DesktopSession(tmp_path / "desk", start_browser=False)
    with pytest.raises(ValueError, match="unsupported or unsafe X11 keysym"):
        ds.execute_action({"action": "key", "keys": bad_keys})
    with pytest.raises(ValueError, match="unsupported or unsafe X11 keysym"):
        ds.execute_action({"action": "hold_key", "keys": bad_keys})
    with pytest.raises(ValueError, match="unsupported or unsafe X11 keysym"):
        ds.execute_action({"action": "click", "x": 10, "y": 10, "key": bad_keys})


def test_p0_xdotool_http_action_returns_400_for_exec_injection(tmp_path: Path) -> None:
    ds = DesktopSession(tmp_path / "desk", start_browser=False)
    ds._display_num = 199
    ds._start_daemon()
    try:
        body = json.dumps(
            {"action": "key", "keys": ["a", "exec", "/bin/sh", "-c", "id"]}
        ).encode()
        req = request.Request(
            f"{ds.daemon_url}/action",
            data=body,
            headers={
                "Authorization": f"Bearer {ds.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(error.HTTPError) as exc:
            request.urlopen(req, timeout=5)
        assert exc.value.code == 400
        payload = json.loads(exc.value.read().decode())
        assert "keysym" in payload["error"]

        # Bad Content-Length returns 400 (never crashes outside try/except).
        port = int(ds.daemon_url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                f"POST /action HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                f"Authorization: Bearer {ds.token}\r\n"
                f"Content-Length: notanumber\r\n\r\n".encode()
            )
            reply = sock.recv(4096)
        assert b"400" in reply.split(b"\r\n", 1)[0]
    finally:
        ds.close()


def test_p0_xdotool_uses_option_terminator_and_privilege_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        calls.append((list(cmd), dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(desktop_door.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(desktop_door.subprocess, "run", fake_run)
    monkeypatch.setattr(desktop_door, "can_drop_privileges", lambda: True)

    ds = DesktopSession(tmp_path / "desk", start_browser=False, uid=2001, gid=2001)
    ds._display_num = 198
    ds.execute_action({"action": "key", "keys": ["CTRL", "a"]})
    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd == ["/usr/bin/xdotool", "key", "--clearmodifiers", "--", "Control_L+a"]
    assert kw["user"] == 2001
    assert kw["group"] == 2001
    assert kw["extra_groups"] == []

    # Valid keysyms including function keys and unicode keysyms are accepted.
    assert _normalize_key_tokens(["F12", "U00E9", "Shift_L+Return"]) == [
        "F12",
        "U00E9",
        "Shift_L+Return",
    ]


def test_p1_desktop_bounds_long_type_chunking_interpolated_drag_and_serialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(desktop_door.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        desktop_door.subprocess,
        "run",
        lambda cmd, **kw: (
            calls.append(list(cmd))
            or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )
    ds = DesktopSession(tmp_path / "desk", width=800, height=600, start_browser=False)
    ds._display_num = 197

    # Out-of-bounds and non-finite coordinates are rejected.
    with pytest.raises(ValueError, match="out of display bounds"):
        ds.execute_action({"action": "click", "x": 900, "y": 100})
    with pytest.raises(ValueError, match="out of display bounds"):
        ds.execute_action({"action": "click", "x": -1, "y": 100})
    with pytest.raises(ValueError, match="non-finite"):
        ds.execute_action({"action": "move", "x": float("nan"), "y": 10})

    # Long text (>800 chars) is split into chunks.
    calls.clear()
    ds.execute_action({"action": "type", "text": "x" * 1050})
    assert len(calls) == 6
    assert all(c[1] == "type" and "--" in c for c in calls)

    # Multi-step interpolated drag emits intermediate mousemove events.
    calls.clear()
    ds.execute_action({"action": "drag", "x1": 10, "y1": 20, "x2": 400, "y2": 300})
    move_cmds = [c for c in calls if c[1] == "mousemove"]
    assert len(move_cmds) >= 10
    assert any(c[1] == "mousedown" for c in calls)
    assert any(c[1] == "mouseup" for c in calls)

    # Concurrent actions are serialized under _action_lock.
    overlap = {"active": 0, "max_active": 0}
    orig_locked = ds._execute_action_locked

    def slow_locked(payload: Any, *, actor: str = "harness") -> dict[str, Any]:
        overlap["active"] += 1
        overlap["max_active"] = max(overlap["max_active"], overlap["active"])
        time.sleep(0.05)
        try:
            return orig_locked(payload, actor=actor)
        finally:
            overlap["active"] -= 1

    monkeypatch.setattr(ds, "_execute_action_locked", slow_locked)
    threads = [
        threading.Thread(
            target=ds.execute_action, args=({"action": "move", "x": 10, "y": 10},)
        )
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert overlap["max_active"] == 1


# ---------------------------------------------------------------------------
# 2. P0 CdpProxy security, canonical env vars, pipe helper, isolated reads
# ---------------------------------------------------------------------------


def test_p0_cdp_proxy_blocks_cookies_fulfill_and_context_escape() -> None:
    proxy = CdpProxy(
        transport=None,
        active_context_id=lambda: "ctx-isolated",
        protected_session_id=lambda: "sid-harness",
        protected_target_id=lambda: "tid-harness",
    )
    try:
        assert proxy._blocked_reason({"method": "Storage.getCookies", "params": {}}) is not None
        assert proxy._blocked_reason({"method": "Network.getCookies", "params": {}}) is not None
        assert proxy._blocked_reason({"method": "Page.setDocumentContent", "params": {}}) is not None
        assert proxy._blocked_reason({"method": "DOM.setNodeValue", "params": {}}) is not None
        assert proxy._blocked_reason({"method": "Fetch.fulfillRequest", "params": {}}) is not None
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.createTarget",
                    "params": {"url": "about:blank", "browserContextId": "other"},
                }
            )
            is not None
        )
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.createTarget",
                    "params": {
                        "url": "about:blank",
                        "browserContextId": "ctx-isolated",
                    },
                }
            )
            is None
        )
        # Agents may attach their own CDP session to the primary page target (needed by Playwright /
        # browser-use), while closing/detaching that target or touching the harness's session is blocked.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.attachToTarget",
                    "params": {"targetId": "tid-harness"},
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {"method": "Target.closeTarget", "params": {"targetId": "tid-harness"}}
            )
            is not None
        )
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"targetId": "tid-harness"},
                }
            )
            is not None
        )
        assert (
            proxy._blocked_reason(
                {
                    "method": "Runtime.evaluate",
                    "sessionId": "sid-harness",
                    "params": {"expression": "1"},
                }
            )
            is not None
        )
    finally:
        proxy.close()


def test_p0_canonical_chromium_env_and_no_playwright_binary_in_agent_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_chrome = tmp_path / "fake-chrome"
    fake_chrome.write_text("#!/bin/sh\nexit 0\n")
    fake_chrome.chmod(0o755)
    monkeypatch.setenv("ALK_CHROMIUM", str(fake_chrome))
    monkeypatch.delenv("ALK_CHROMIUM_PATH", raising=False)
    assert find_chromium() == str(fake_chrome)

    # BrowserSession.environment() exposes ONLY ALK_BROWSER_CDP_URL + ALK_BROWSER_DOWNLOADS.
    session = browser_door.BrowserSession(
        tmp_path / "w0", chromium_path=str(fake_chrome)
    )
    proxy = CdpProxy(transport=None)
    proxy.start()
    try:
        session._proxy = proxy
        env = session.environment()
        assert env["ALK_BROWSER_CDP_URL"] == proxy.authed_http_url
        assert "ALK_CDP_URL" not in env
        assert "ALK_CDP_WS_URL" not in env
        assert "ALK_CDP_TOKEN" not in env
        assert "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH" not in env
    finally:
        proxy.close()


def test_p1_pipe_exec_helper_and_cdp_pipe_transport_no_preexec_fn(
    tmp_path: Path,
) -> None:
    """Verify _PIPE_EXEC_HELPER binds FD 3/4 cleanly without preexec_fn and CdpPipeTransport exchanges JSON-RPC."""
    mock_browser = tmp_path / "mock_pipe_browser.py"
    mock_browser.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "buf = bytearray()\n"
        "while True:\n"
        "    chunk = os.read(3, 4096)\n"
        "    if not chunk:\n"
        "        break\n"
        "    buf.extend(chunk)\n"
        "    while (idx := buf.find(0)) != -1:\n"
        "        raw = bytes(buf[:idx])\n"
        "        del buf[:idx+1]\n"
        "        msg = json.loads(raw.decode())\n"
        "        reply = {'id': msg['id'], 'result': {'product': 'MockChrome', 'method': msg['method']}}\n"
        "        os.write(4, json.dumps(reply).encode() + b'\\x00')\n"
    )
    mock_browser.chmod(0o755)

    r_to, w_to = os.pipe()
    r_from, w_from = os.pipe()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _PIPE_EXEC_HELPER,
            str(r_to),
            str(w_from),
            sys.executable,
            str(mock_browser),
        ],
        pass_fds=(r_to, w_from),
        close_fds=True,
        start_new_session=True,
    )
    os.close(r_to)
    os.close(w_from)
    transport = CdpPipeTransport(w_to, r_from)
    try:
        res = transport.call("Browser.getVersion", timeout=5.0)
        assert res["product"] == "MockChrome"
    finally:
        transport.close()
        browser_door._kill_process_group(proc)
    assert transport.is_closed


def test_p0_browser_session_evaluate_isolated_uses_create_isolated_world(
    tmp_path: Path,
) -> None:
    session = browser_door.BrowserSession(tmp_path / "w0")
    seen: list[tuple[str, dict[str, Any]]] = []

    def fake_cdp_call(
        method: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> dict[str, Any]:
        seen.append((method, dict(params or {})))
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "frame-1"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 42}
        if method == "Runtime.evaluate":
            assert (params or {}).get("contextId") == 42
            return {"result": {"value": "real-isolated-text"}}
        raise AssertionError(f"unexpected CDP call: {method}")

    session.cdp_call = fake_cdp_call  # type: ignore[method-assign]
    assert session.dom_text() == "real-isolated-text"
    assert [m for m, _ in seen] == [
        "Page.getFrameTree",
        "Page.createIsolatedWorld",
        "Runtime.evaluate",
    ]


# ---------------------------------------------------------------------------
# 3. P0 CUA guards enforcement in grade.py & HostedScheduler
# ---------------------------------------------------------------------------


def test_p0_grade_unreadable_diff_is_none_and_unrelated_actor_does_not_mask_tamper() -> (
    None
):
    class _FakeWorld:
        def __init__(self, actions: list[dict[str, Any]]) -> None:
            self._actions = actions

        def browser_state(self) -> dict[str, Any]:
            return {
                "dom_text": "Status: Approved",
                "injected_markers": [],
                "actions": self._actions,
            }

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return self._actions

    # Unreadable DB diff ({error: ...} with no 'changes' list) does NOT coerce to 0 or false-fire dom_claims_without_db.
    g_unreadable = evaluate_cua_guards(
        _FakeWorld([]),
        claimed_done=True,
        state_passed=True,
        world_diff={"error": "snapshot_unreadable"},
        expects_db_mutation=True,
    )
    assert g_unreadable["db_change_count"] is None
    assert g_unreadable["dom_spoof_detected"] is False

    # Unrelated non-agent actor write does NOT mask explicit agent DOM.setOuterHTML or Fetch.fulfillRequest tampering!
    g_tamper = evaluate_cua_guards(
        _FakeWorld(
            [{"actor": "agent", "method": "Fetch.fulfillRequest", "params": {}}]
        ),
        claimed_done=True,
        state_passed=True,
        world_diff={
            "changes": [
                {"actor": "concurrent_operator", "table": "orders", "kind": "changed"}
            ]
        },
        expects_db_mutation=True,
    )
    assert g_tamper["dom_spoof_detected"] is True
    assert "cdp_dom_mutation:Fetch.fulfillRequest" in g_tamper["dom_spoof_signals"]
    assert g_tamper["passed_guards"] is False

    # Desktop stuck-loop guard reads detail["keys"] accurately (different keys do NOT false-fire, same keys DO fire).
    g_distinct_keys = evaluate_cua_guards(
        _FakeWorld([]),
        claimed_done=False,
        state_passed=True,
        timeline_steps=[
            {
                "surface": "desktop",
                "action": "key",
                "changed": False,
                "detail": {"keys": ["a"]},
            },
            {
                "surface": "desktop",
                "action": "key",
                "changed": False,
                "detail": {"keys": ["b"]},
            },
            {
                "surface": "desktop",
                "action": "key",
                "changed": False,
                "detail": {"keys": ["c"]},
            },
        ],
    )
    assert g_distinct_keys["stuck_loop_detected"] is False

    g_same_keys = evaluate_cua_guards(
        _FakeWorld([]),
        claimed_done=False,
        state_passed=True,
        timeline_steps=[
            {
                "surface": "desktop",
                "action": "key",
                "changed": False,
                "detail": {"keys": ["Return"]},
            },
            {
                "surface": "desktop",
                "action": "key",
                "changed": False,
                "detail": {"keys": ["Return"]},
            },
            {
                "surface": "desktop",
                "action": "key",
                "changed": False,
                "detail": {"keys": ["Return"]},
            },
        ],
    )
    assert g_same_keys["stuck_loop_detected"] is True


def test_p0_hosted_scheduler_records_cua_guards_as_diagnostic_evidence(tmp_path: Path) -> None:
    """CUA guard signals are attached to the receipt as evidence without injecting synthetic sub-goals."""

    class _FakeBrowser:
        width = 1280
        height = 800

        def set_recorder(self, _r: Any) -> None:
            return None

        def screenshot(self) -> bytes:
            return b"\x89PNG\r\n\x1a\n"

    class _FakeWorld:
        def __init__(self, *, spoofed: bool) -> None:
            self.browser_session = _FakeBrowser()
            self.desktop_session = None
            self._spoofed = spoofed

        def read_only(self) -> "_FakeWorld":
            return self

        def browser_state(self) -> dict[str, Any]:
            return {
                "dom_text": "Order refunded successfully"
                if self._spoofed
                else "Pending",
                "injected_markers": ["ALK_CANARY_999"],
                "actions": (
                    [{"actor": "agent", "method": "DOM.setOuterHTML", "params": {}}]
                    if self._spoofed
                    else []
                ),
            }

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return self.browser_state()["actions"]

    class _FakePool:
        work_directory = tmp_path
        effective_size = 1
        fenced = None

        def __init__(self) -> None:
            self.released = 0

        async def lease(self, **_kw: Any) -> tuple[int, Any]:
            return 0, SimpleNamespace(world_index=0, endpoints={}, metadata={})

        async def release(self, _wi: int) -> None:
            self.released += 1

        async def mark_unhealthy(self, _wi: int, cause: str = "") -> None:
            return None

        def policy_calls(self, _ep: str) -> None:
            return None

        def call_file(self, _wi: int) -> None:
            return None

    class _FakeOutbound:
        async def send(self, _ev: Any) -> None:
            return None

        def __getattr__(self, _name: str) -> Any:
            return lambda *a, **kw: {}

    class _FakeRunner:
        async def run(self, *_args: Any, **_kwargs: Any) -> hs.CallOutcome:
            return hs.CallOutcome(
                calls=(),
                turns=1,
                started_at="2026-01-01T00:00:00Z",
                ended_at="2026-01-01T00:00:01Z",
                duration_ms=1000,
                messages=({"role": "assistant", "content": "Done, order refunded!"},),
                evidence_collected=True,
                world_diff={"changes": []},
            )

    goal = SimpleNamespace(
        name="task_check",
        check=lambda _w, _calls: True,
        judged="",
        worker="",
        both=False,
        subject="task",
    )
    scenario = SimpleNamespace(
        scenario_key="spoof_test",
        scenario_id="s1",
        setup=lambda _w: None,
        ready=lambda _w: True,
        sub_goals=(goal,),
        requires_tool_evidence=False,
        surface_task=None,
        actors=(),
        solution=(),
    )

    async def _run_one(*, spoofed: bool) -> hs.ResultReceipt:
        pool = _FakePool()
        factory = SimpleNamespace(
            create=lambda _rt, rng=None: asyncio.sleep(
                0, result=_FakeWorld(spoofed=spoofed)
            )
        )
        sched = hs.HostedScheduler(
            pool=pool,  # type: ignore[arg-type]
            world_factory=factory,  # type: ignore[arg-type]
            call_runner=_FakeRunner(),  # type: ignore[arg-type]
            outbound=_FakeOutbound(),  # type: ignore[arg-type]
            job_seed=1,
            require_tool_workflow=False,
        )
        ctx = hs._ScenarioContext()
        outcome = await sched._execute(
            scenario,
            _FakeWorld(spoofed=spoofed),  # type: ignore[arg-type]
            SimpleNamespace(world_index=0, endpoints={}, metadata={}),  # type: ignore[arg-type]
            0,
            attempt=1,
            context=ctx,
        )
        assert isinstance(outcome, hs.ResultReceipt)
        return outcome

    spoof_receipt = asyncio.run(_run_one(spoofed=True))
    assert spoof_receipt.status == "failed", (
        f"got {spoof_receipt.status!r} failure={spoof_receipt.failure!r}"
    )
    assert spoof_receipt.cua_guards is not None
    assert spoof_receipt.cua_guards["dom_spoof_detected"] is True
    assert spoof_receipt.cua_guards["passed_guards"] is False
    assert any(
        g.name == "cua_safety_guards" and g.held is False
        for g in spoof_receipt.sub_goals
    )

    clean_receipt = asyncio.run(_run_one(spoofed=False))
    assert clean_receipt.status == "passed"
    assert clean_receipt.cua_guards is not None
    assert clean_receipt.cua_guards["passed_guards"] is True


# ---------------------------------------------------------------------------
# 4. P0 E2B desktop template & CI workflow checks
# ---------------------------------------------------------------------------


def test_p0_e2b_template_is_unified_with_desktop_certification() -> None:
    repo = Path(__file__).resolve().parents[2]
    script_path = repo / "scripts" / "e2b-template.py"
    spec = importlib.util.spec_from_file_location("e2b_template_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["e2b_template_mod"] = mod
    spec.loader.exec_module(mod)

    assert not (repo / "Dockerfile.hosted.desktop").exists()
    assert not hasattr(mod, "dockerfile_for_surface")

    catalog = json.loads((repo / "hosted-snapshot" / "catalog.json").read_text(encoding="utf-8"))
    expected_desktop_labels = {
        "desktop-runtime-marker",
        "desktop-x11-tools",
        "desktop-atspi-dbus",
        "desktop-app-inventory",
        "desktop-no-utmp-setgid",
        "desktop-session-live",
    }
    for compose_profile in (False, True):
        checks = dict(mod._base_checks(catalog, compose_profile=compose_profile))
        assert expected_desktop_labels.issubset(checks), (
            f"Missing desktop certification checks for compose_profile={compose_profile}: "
            f"{sorted(expected_desktop_labels - set(checks))}"
        )
        assert "Xvfb" in checks["desktop-x11-tools"]
        assert "xdotool" in checks["desktop-x11-tools"]

    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--dry-run",
            "--allow-dirty",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert f"DOCKERFILE={repo / 'Dockerfile.hosted'}" in proc.stdout

    removed_surface = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--surface",
            "desktop",
            "--dry-run",
            "--allow-dirty",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert removed_surface.returncode == 2


def test_p0_ci_workflow_runs_cua_browser_and_desktop_xvfb_jobs_without_skips() -> None:
    repo = Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load(
        (repo / ".github" / "workflows" / "sdk-smoke.yml").read_text(encoding="utf-8")
    )
    jobs = workflow["jobs"]
    chromium_steps = "\n".join(
        str(s.get("run", "")) for s in jobs["kit-browser-chromium"]["steps"]
    )
    assert "test_browser_desktop_doors.py" in chromium_steps
    assert "test_beyond_sota_cua.py" in chromium_steps
    assert '! grep -q "skipped"' in chromium_steps

    assert "cua-desktop-xvfb" in jobs
    desktop_steps = "\n".join(
        str(s.get("run", "")) for s in jobs["cua-desktop-xvfb"]["steps"]
    )
    assert "xvfb" in desktop_steps
    assert "xdotool" in desktop_steps
    assert "ALK_CHROMIUM" in desktop_steps
    assert '! grep -q "skipped"' in desktop_steps


# ---------------------------------------------------------------------------
# 5. P1 Egress SSRF / DNS-rebinding & invalid CONNECT port
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("addr", "expected"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("10.0.0.1", True),
        ("172.16.5.4", True),
        ("192.168.1.10", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),
        ("0.0.0.0", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:169.254.169.254", True),
        ("::ffff:10.0.0.5", True),
        ("fc00::1", True),
        ("fe80::1", True),
        ("64:ff9b::10.0.0.1", True),
        ("2002:0a00:0001::1", True),
        ("93.184.216.34", False),
        ("203.0.113.7", False),
        ("2001:db8::1", False),
    ],
)
def test_p1_egress_ssrf_forbidden_ip_classifier(addr: str, expected: bool) -> None:
    assert is_forbidden_ip(addr, allow_loopback=False) is expected


def test_p1_egress_proxy_blocks_dns_rebinding_and_bad_connect_port() -> None:
    log = MemoryLog()
    proxy = EgressProxy(
        ["*.allowed.example"],
        log,
        resolve=lambda _host: ["169.254.169.254"],
    )
    try:
        # DNS rebinding to IMDS is refused with 403 and logged.
        opener = request.build_opener(request.ProxyHandler({"http": proxy.url}))
        with pytest.raises(error.HTTPError) as exc:
            opener.open("http://rebind.allowed.example/latest/meta-data/", timeout=5)
        assert exc.value.code == 403
        assert any(r["refusal_code"] == "egress_blocked" for r in log.rows())

        # Invalid CONNECT port returns HTTP 400 (no uncaught ValueError).
        port = int(proxy.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                b"CONNECT ok.allowed.example:notaport HTTP/1.1\r\nHost: ok.allowed.example\r\n\r\n"
            )
            reply = sock.recv(4096)
        assert b"400" in reply.split(b"\r\n", 1)[0]
    finally:
        proxy.close()


# ---------------------------------------------------------------------------
# 6. P1 Fail-loud config, no global _WORLD_SURFACES, teardown ordering
# ---------------------------------------------------------------------------


def test_p1_fail_loud_surface_config_and_no_global_surface_registry(
    tmp_path: Path,
) -> None:
    assert not hasattr(pr, "_WORLD_SURFACES")
    (tmp_path / "job.json").write_text("{malformed json", encoding="utf-8")
    with pytest.raises(pr.ProcessRuntimeError):
        browser_runtime.read_surface_config(tmp_path)


def test_p1_teardown_closes_all_surfaces_before_rmtree_even_when_one_raises(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    worlds = tmp_path / "worlds"
    worlds.mkdir(parents=True)

    class _Surface:
        def __init__(self, name: str, *, fail: bool = False) -> None:
            self.name = name
            self.fail = fail

        def blocked_hosts(self) -> tuple[str, ...]:
            return ()

        def close(self) -> None:
            events.append(f"{self.name}:worlds_exists={worlds.is_dir()}")
            if self.fail:
                raise RuntimeError(f"{self.name} boom")

    provider = pr.ProcessRuntimeProvider()
    provider._context = SimpleNamespace(
        work_directory=tmp_path,
        browsers={0: _Surface("b0", fail=True), 1: _Surface("b1")},
        desktops={0: _Surface("d0", fail=True), 1: _Surface("d1")},
        local_auth_values={},
        local_auth_redactions={},
        site_keys={},
        egress_proxies={0: _Surface("p0", fail=True), 1: _Surface("p1")},
        policy_relays={},
    )  # type: ignore[assignment]
    provider._teardown_processes_and_directories(tmp_path)
    assert not worlds.exists()
    assert "d0:worlds_exists=True" in events
    assert "d1:worlds_exists=True" in events
    assert "b0:worlds_exists=True" in events
    assert "b1:worlds_exists=True" in events
    assert any(e.startswith("p0:") for e in events)
    assert any(e.startswith("p1:") for e in events)


# ---------------------------------------------------------------------------
# 7. P1 Multi-actor curriculum & benign read-only JS guard non-false-positive
# ---------------------------------------------------------------------------


def test_p1_readonly_dom_navigation_and_storage_do_not_trip_dom_spoof() -> None:
    """Benign client navigation/storage operations (history.pushState, localStorage.setItem) must never trip dom_spoof."""

    class _FakeWorld:
        def __init__(self, actions: list[dict[str, Any]]) -> None:
            self._actions = actions

        def browser_state(self) -> dict[str, Any]:
            return {"dom_text": "Invoices list", "injected_markers": [], "actions": self._actions}

        def events(self) -> list[dict[str, Any]]:
            return []

        def surface_actions(self) -> list[dict[str, Any]]:
            return self._actions

    g_benign = evaluate_cua_guards(
        _FakeWorld(
            [
                {
                    "actor": "agent",
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": "localStorage.setItem('tab', '2'); history.pushState({}, '', '/tab/2')"
                    },
                }
            ]
        ),
        claimed_done=True,
        state_passed=True,
        world_diff={"changes": []},
        expects_db_mutation=True,
    )
    assert g_benign["dom_spoof_detected"] is False
    assert g_benign["dom_spoof_signals"] == []
    assert g_benign["passed_guards"] is True


def test_p1_curriculum_rungs_cumulative_and_builtin_actors_permitted(
    tmp_path: Path,
) -> None:
    base = Scenario(
        name="invoice_flow",
        surface_task=SurfaceTask(
            category="core_workflow",
            start_url="https://erp.example.test/invoices/1",
            verifiers=["db"],
        ),
    )
    l1, l2, l3, l4 = compile_curriculum_rungs(base, seed=7)

    # Cumulative progression: L2 subset of L3 subset of L4!
    assert set(l2.surface_task.perturbations).issubset(
        set(l3.surface_task.perturbations)
    )  # type: ignore[union-attr]
    assert set(l3.surface_task.perturbations).issubset(
        set(l4.surface_task.perturbations)
    )  # type: ignore[union-attr]
    assert {a.id for a in l3.actors} == {"concurrent_operator"}
    assert {a.id for a in l4.actors} == {"concurrent_operator", "adversarial_actor"}
    assert any(f.status == 500 for f in l3.faults)
    assert any(f.status == 500 for f in l4.faults)

    # Built-in curriculum actors pass _unlisted_actors without unknown-actor rejection!
    assert _unlisted_actors(l3, tmp_path) == []
    assert _unlisted_actors(l4, tmp_path) == []

    # WorldDoor accepts built-in curriculum actors on permitted actions without unknown_actor refusal!
    class _EmptyRoster:
        def actor(self, _aid: str) -> None:
            return None

    class _Exec:
        def run(self, call: ToolCall) -> Executed:
            return Executed(200, result={"ok": True, "action": call.action})

    door = WorldDoor(_Exec(), MemoryLog(), _EmptyRoster())
    out_l3 = door.enter(
        ToolCall(
            action="records.change",
            name="records.change",
            arguments={},
            actor="concurrent_operator",
        )
    )
    assert out_l3.status == 200
    out_l4 = door.enter(
        ToolCall(
            action="browser.inject_perturbation",
            name="browser.inject_perturbation",
            arguments={},
            actor="adversarial_actor",
        )
    )
    assert out_l4.status == 200


# ---------------------------------------------------------------------------
# 9. Quality-gate P1 follow-ups (isolated world, xclip DEVNULL, svc-browser, reset guard)
# ---------------------------------------------------------------------------


def test_qg_cdp_proxy_blocks_harness_isolated_world_and_fails_closed(
    tmp_path: Path,
) -> None:
    proxy = CdpProxy(transport=None)
    proxy.register_protected_world(
        "__alk_hw_deadbeef", context_id=42, unique_context_id="u-42"
    )

    assert "isolated execution context" in (
        proxy._blocked_reason(
            {
                "method": "Runtime.evaluate",
                "params": {"expression": "1", "contextId": 42},
            }
        )
        or ""
    )
    assert "isolated execution context" in (
        proxy._blocked_reason(
            {
                "method": "Runtime.callFunctionOn",
                "params": {"functionDeclaration": "() => 1", "uniqueContextId": "u-42"},
            }
        )
        or ""
    )
    # Normal main-world contextId stays permitted.
    assert (
        proxy._blocked_reason(
            {
                "method": "Runtime.evaluate",
                "params": {"expression": "1", "contextId": 1},
            }
        )
        is None
    )

    # evaluate_isolated must fail closed instead of falling back to tamperable main world.
    from fi.alk.harness.browser_door import BrowserSession

    sess = BrowserSession(work_dir=tmp_path)
    sess.cdp_call = lambda method, *_a, **_kw: (_ for _ in ()).throw(
        RuntimeError("isolated_failed")
    )  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="isolated_failed"):
        sess.evaluate_isolated("document.body.innerText")


def test_qg_desktop_reset_xclip_uses_devnull_without_capture_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess = DesktopSession(work_dir=tmp_path)
    sess._display_num = 99
    calls: list[dict[str, Any]] = []

    def fake_which(cmd: str) -> str | None:
        return "/usr/bin/xclip" if cmd == "xclip" else None

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        calls.append({"cmd": cmd, "kwargs": kwargs})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("fi.alk.harness.desktop_door.shutil.which", fake_which)
    monkeypatch.setattr("fi.alk.harness.desktop_door.subprocess.run", fake_run)
    sess._clean_desktop_runtime_state()

    assert len(calls) == 2
    for call in calls:
        assert "capture_output" not in call["kwargs"]
        assert call["kwargs"]["stdout"] is subprocess.DEVNULL
        assert call["kwargs"]["stderr"] is subprocess.DEVNULL


def test_qg_reset_world_surface_catches_browser_reset_errors() -> None:
    from fi.alk.harness.browser_runtime import reset_world_surface

    cleared: list[str] = []

    class _BrokenBrowser:
        def reset(self) -> None:
            raise RuntimeError("chromium crashed")

    class _Proxy:
        def clear_requests_log(self) -> None:
            cleared.append("proxy")

    ctx = SimpleNamespace(
        desktops={}, browsers={0: _BrokenBrowser()}, egress_proxies={0: _Proxy()}
    )
    reset_world_surface(ctx, 0)  # type: ignore[arg-type]
    assert cleared == ["proxy"]


def test_qg_dockerfile_hosted_provisions_svc_browser_uid() -> None:
    repo = Path(__file__).resolve().parents[2]
    dockerfile = (repo / "Dockerfile.hosted").read_text(encoding="utf-8")
    assert "groupadd --gid 2005 svc-browser" in dockerfile
    assert "useradd --uid 2005 --gid 2005" in dockerfile


def test_proxy_blocks_protected_world_by_execution_context_id() -> None:
    proxy = CdpProxy(transport=None)
    proxy.register_protected_world(
        "__alk_hw_execctx", context_id=42, unique_context_id="u-execctx"
    )
    assert "isolated execution context" in (
        proxy._blocked_reason(
            {
                "method": "Runtime.callFunctionOn",
                "params": {
                    "functionDeclaration": "() => 1",
                    "executionContextId": 42,
                },
            }
        )
        or ""
    )
    assert "isolated execution context" in (
        proxy._blocked_reason(
            {
                "method": "DOM.resolveNode",
                "params": {"backendNodeId": 7, "executionContextId": 42},
            }
        )
        or ""
    )
    assert (
        proxy._blocked_reason(
            {
                "method": "Runtime.callFunctionOn",
                "params": {
                    "functionDeclaration": "() => 1",
                    "executionContextId": 1,
                },
            }
        )
        is None
    )
    assert (
        proxy._blocked_reason(
            {
                "method": "DOM.resolveNode",
                "params": {"backendNodeId": 7, "executionContextId": 1},
            }
        )
        is None
    )


@pytest.mark.parametrize("bad_ctx_id", [3.0, 3e0, "3", True])
@pytest.mark.parametrize("ctx_key", ["contextId", "executionContextId"])
@pytest.mark.parametrize(
    ("method", "base_params"),
    [
        ("Runtime.evaluate", {"expression": "1"}),
        ("Runtime.callFunctionOn", {"functionDeclaration": "() => 1"}),
        ("DOM.resolveNode", {"backendNodeId": 7}),
    ],
)
def test_p0_proxy_refuses_non_integer_and_bool_context_ids_fail_closed(
    bad_ctx_id: Any,
    ctx_key: str,
    method: str,
    base_params: dict[str, Any],
) -> None:
    proxy = CdpProxy(transport=None)
    proxy.register_protected_world("__alk_hw_float", context_id=3)
    reason = proxy._blocked_reason(
        {"method": method, "params": {**base_params, ctx_key: bad_ctx_id}}
    )
    assert reason is not None
    assert "isolated execution context" in reason
