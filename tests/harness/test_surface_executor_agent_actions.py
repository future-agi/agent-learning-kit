"""Tests for Step 1.6: unified SurfaceExecutor agent action dispatch and observation."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from fi.alk.harness.episode_driver import PublicTool, ToolNotPermitted
from fi.alk.harness.world_door import (
    AGENT,
    BROWSER_CUA_TOOLS,
    DESKTOP_CUA_TOOLS,
    SurfaceExecutor,
)

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeBrowser:
    def __init__(self, width: int = 1280, height: int = 800) -> None:
        self.width = width
        self.height = height
        self.url = "https://portal.acme.test/inbox?token=secret123"
        self.calls: list[tuple[str, Any]] = []

    def navigate(self, url: str) -> dict[str, Any]:
        self.url = url
        self.calls.append(("navigate", url))
        return {"ok": True, "url": url}

    def click_selector(self, selector: str) -> bool:
        self.calls.append(("click_selector", selector))
        return True

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        self.calls.append(("click", (x, y, button)))

    def fill_selector(self, selector: str, text: str) -> bool:
        self.calls.append(("fill_selector", (selector, text)))
        return True

    def cdp_call(
        self, method: str, params: dict[str, Any], *, internal: bool = True
    ) -> dict[str, Any]:
        self.calls.append(("cdp_call", (method, params, internal)))
        return {}

    def evaluate(self, script: str, *, internal: bool = True) -> Any:
        self.calls.append(("evaluate", (script, internal)))
        return None

    def screenshot(self) -> bytes:
        return _PNG_1X1

    def current_url(self) -> str:
        return self.url

    def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
        self.calls.append(("a11y_tree", max_nodes))
        return [{"role": "button", "name": "Approve"}]


class _FakeDesktop:
    def __init__(self, width: int = 1440, height: int = 900) -> None:
        self.width = width
        self.height = height
        self.actions: list[tuple[dict[str, Any], str]] = []
        self.browser = None

    def execute_action(
        self, payload: dict[str, Any], *, actor: str = "harness"
    ) -> dict[str, Any]:
        self.actions.append((dict(payload), actor))
        if payload.get("action") == "screenshot":
            return {
                "ok": True,
                "action": "screenshot",
                "image_base64": base64.b64encode(_PNG_1X1).decode("ascii"),
                "width": self.width,
                "height": self.height,
            }
        return {"ok": True, "action": payload.get("action")}

    def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
        return [{"role": "window", "name": "Files"}]


def test_cua_tool_tuples_are_public_tools_without_open_app() -> None:
    assert all(isinstance(t, PublicTool) for t in BROWSER_CUA_TOOLS)
    assert all(isinstance(t, PublicTool) for t in DESKTOP_CUA_TOOLS)
    desktop_names = {t.name for t in DESKTOP_CUA_TOOLS}
    assert "desktop_open_app" not in desktop_names
    assert "open_app" not in desktop_names


def test_every_browser_cua_tool_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(
        "fi.alk.harness.world_door.time.sleep", lambda s: sleeps.append(s)
    )

    browser = _FakeBrowser(width=1000, height=500)
    executor = SurfaceExecutor(browser=browser)

    sample_args: dict[str, dict[str, Any]] = {
        "browser_navigate": {"url": "https://portal.acme.test/orders"},
        "browser_click": {"selector": "#approve"},
        "browser_drag": {"x1": 10, "y1": 20, "x2": 210, "y2": 120},
        "browser_type": {"text": "hello", "submit": True},
        "browser_press_key": {"key": "Tab"},
        "browser_scroll": {"dx": 10, "dy": 250},
        "browser_screenshot": {},
        "browser_wait": {"ms": 12000},  # clamped to 5000 ms
        "browser_back": {},
    }
    assert set(sample_args) == {t.name for t in BROWSER_CUA_TOOLS}

    for tool in BROWSER_CUA_TOOLS:
        res = executor.run_agent_action(tool.name, sample_args[tool.name])
        assert res["ok"] is True

    # browser_wait clamped to 5000 ms (5.0 s)
    assert 5.0 in sleeps

    # Agent input CDP calls MUST keep internal=False so guards attribute them to the agent.
    cdp_calls = [payload for kind, payload in browser.calls if kind == "cdp_call"]
    assert cdp_calls, "expected CDP input calls for browser_type/browser_press_key"
    assert all(internal is False for _method, _params, internal in cdp_calls)


def test_browser_click_normalized_1000_scaling_and_validation() -> None:
    browser = _FakeBrowser(width=1280, height=800)
    executor = SurfaceExecutor(browser=browser)

    res = executor.run_agent_action(
        "browser_click",
        {"x": 500, "y": 250, "coord_space": "normalized_1000", "button": "right"},
    )
    assert res == {"ok": True, "x": 640.0, "y": 200.0}
    mouse_calls = [
        payload
        for kind, payload in browser.calls
        if kind == "cdp_call" and payload[0] == "Input.dispatchMouseEvent"
    ]
    assert [p[1]["type"] for p in mouse_calls] == [
        "mouseMoved",
        "mousePressed",
        "mouseReleased",
    ]
    assert all(p[2] is False for p in mouse_calls)
    assert mouse_calls[1][1]["x"] == 640.0
    assert mouse_calls[1][1]["y"] == 200.0
    assert mouse_calls[1][1]["button"] == "right"

    with pytest.raises(ValueError, match="requires selector or"):
        executor.run_agent_action("browser_click", {})


def test_every_desktop_cua_tool_dispatches_as_agent() -> None:
    desktop = _FakeDesktop()
    executor = SurfaceExecutor(desktop=desktop)

    sample_args: dict[str, dict[str, Any]] = {
        "desktop_click": {"x": 100, "y": 200},
        "desktop_type": {"text": "abc"},
        "desktop_key": {"key": "Return"},
        "desktop_drag": {"x1": 10, "y1": 20, "x2": 30, "y2": 40},
        "desktop_scroll": {"dx": 0, "dy": -3},
        "desktop_screenshot": {},
        "desktop_wait": {"ms": 100},
        "desktop_get_screen_size": {},
        "desktop_terminate": {"status": "success"},
    }
    assert set(sample_args) == {t.name for t in DESKTOP_CUA_TOOLS}

    for tool in DESKTOP_CUA_TOOLS:
        res = executor.run_agent_action(tool.name, sample_args[tool.name])
        assert res["ok"] is True

    assert len(desktop.actions) == len(DESKTOP_CUA_TOOLS)
    assert all(actor == AGENT for _payload, actor in desktop.actions)


def test_unknown_tool_and_missing_surface_errors() -> None:
    executor = SurfaceExecutor(browser=_FakeBrowser())
    with pytest.raises(ToolNotPermitted, match="unknown CUA tool"):
        executor.run_agent_action("browser_eval_js", {"code": "1+1"})
    with pytest.raises(ToolNotPermitted, match="unknown CUA tool"):
        executor.run_agent_action("desktop_open_app", {"app": "bash"})

    empty = SurfaceExecutor()
    with pytest.raises(RuntimeError, match="no browser session attached"):
        empty.run_agent_action("browser_click", {"selector": "#btn"})
    with pytest.raises(
        RuntimeError, match="desktop tool called on non-desktop episode"
    ):
        empty.run_agent_action("desktop_click", {"x": 1, "y": 2})

    # Navigation enforces validate_safe_url
    with pytest.raises(ValueError):
        executor.run_agent_action("browser_navigate", {"url": "file:///etc/passwd"})


def test_surface_executor_observe_browser_and_desktop() -> None:
    browser = _FakeBrowser(width=1280, height=800)
    b_obs = SurfaceExecutor(browser=browser).observe(a11y_nodes=120)
    assert b_obs["screenshot_png"] == _PNG_1X1
    assert "secret123" not in b_obs["url"]
    assert b_obs["url"].startswith("https://portal.acme.test/inbox")
    assert b_obs["a11y_tree"] == [{"role": "button", "name": "Approve"}]
    assert b_obs["viewport"] == {"width": 1280, "height": 800}
    assert ("a11y_tree", 120) in browser.calls

    desktop = _FakeDesktop(width=1440, height=900)
    d_obs = SurfaceExecutor(desktop=desktop).observe(a11y_nodes=80)
    assert d_obs["screenshot_png"] == _PNG_1X1
    assert d_obs["a11y_tree"] == [{"role": "window", "name": "Files"}]
    assert d_obs["viewport"] == {"width": 1440, "height": 900}
    assert desktop.actions == [({"action": "screenshot"}, AGENT)]


def test_surface_executor_observe_uses_readonly_screenshot_when_desktop_terminated(
    tmp_path: Any,
) -> None:
    from fi.alk.harness.desktop_door import DesktopSession

    ds = DesktopSession(tmp_path / "desk_obs_term", width=1280, height=720, start_browser=False)
    ds.screenshot = lambda: _PNG_1X1  # type: ignore[method-assign]
    try:
        executor = SurfaceExecutor(desktop=ds)
        term = executor.run_agent_action("desktop_terminate", {"status": "success"})
        assert term["terminated"] is True
        assert len(ds.actions()) == 1

        # Read-only observe succeeds via desktop.screenshot() without logging an AGENT screenshot row.
        obs = executor.observe(a11y_nodes=0)
        assert obs["screenshot_png"] == _PNG_1X1
        assert obs["viewport"] == {"width": 1280, "height": 720}
        assert len(ds.actions()) == 1

        # Subsequent agent actions remain strictly blocked.
        with pytest.raises(ValueError, match="terminated"):
            executor.run_agent_action("desktop_get_screen_size", {})
    finally:
        ds.close()
