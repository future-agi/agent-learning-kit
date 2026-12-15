"""Unit and real-Chromium tests for ``BrowserSession`` remote CDP mode."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.browser_door import (
    BrowserSession,
    CdpProxy,
    chromium_available,
    find_chromium,
)
from fi.alk.harness.cdp_transport import (
    CdpTransport,
    CdpWebSocketTransport,
    _CdpProtocolError,
)

HAS_CHROMIUM = chromium_available()


class _FakeRemoteTransport:
    """Minimal in-memory ``CdpTransport`` stub for deterministic remote lifecycle tests."""

    def __init__(
        self,
        *,
        refuse_create_context: bool = False,
        existing_pages: list[dict[str, Any]] | None = None,
    ) -> None:
        self.refuse_create_context = refuse_create_context
        self.existing_pages = (
            list(existing_pages)
            if existing_pages is not None
            else [{"targetId": "default-page-1", "type": "page", "url": "about:blank"}]
        )
        self._closed = False
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._next_id = 1
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.close_count = 0

    @property
    def is_closed(self) -> bool:
        return self._closed

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners = [cb for cb in self._listeners if cb is not fn]

    def send_raw(self, payload: dict[str, Any]) -> None:
        if self._closed:
            raise ConnectionError("CDP WebSocket closed")

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if self._closed:
            raise ConnectionError("CDP WebSocket closed")
        p = dict(params or {})
        self.calls.append((method, p, session_id))
        if method == "Browser.getVersion":
            return {"product": "FakeRemoteChrome", "protocolVersion": "1.3"}
        if method == "Target.createBrowserContext":
            if self.refuse_create_context:
                raise _CdpProtocolError(
                    method, {"code": -32000, "message": "context creation disabled"}
                )
            return {"browserContextId": "ctx-remote-1"}
        if method == "Target.getTargets":
            return {"targetInfos": list(self.existing_pages)}
        if method == "Target.createTarget":
            return {"targetId": "created-target-1"}
        if method == "Target.attachToTarget":
            return {"sessionId": f"sess-{p.get('targetId')}"}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            return {"identifier": "seed-script-1"}
        return {}

    def send_async_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        if self._closed:
            raise ConnectionError("CDP WebSocket closed")
        cid = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        res = self.call(method, params, session_id=session_id)
        loop.call_soon_threadsafe(lambda: not fut.done() and fut.set_result(res))
        return cid, fut

    def cancel_async_call(self, cid: int) -> None:
        return None

    def close(self) -> None:
        self._closed = True
        self.close_count += 1


class _RefusingCreateContextWrapper:
    """Delegates all ``CdpTransport`` calls to a real transport while refusing ``Target.createBrowserContext``."""

    def __init__(self, inner: CdpTransport) -> None:
        self._inner = inner

    @property
    def is_closed(self) -> bool:
        return self._inner.is_closed

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._inner.add_listener(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._inner.remove_listener(fn)

    def send_raw(self, payload: dict[str, Any]) -> None:
        self._inner.send_raw(payload)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if method == "Target.createBrowserContext":
            raise _CdpProtocolError(
                method,
                {"code": -32000, "message": "createBrowserContext not supported"},
            )
        return self._inner.call(method, params, session_id=session_id, timeout=timeout)

    def send_async_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        return self._inner.send_async_call(
            method, params, session_id=session_id, loop=loop
        )

    def cancel_async_call(self, cid: int) -> None:
        self._inner.cancel_async_call(cid)

    def close(self) -> None:
        self._inner.close()


def _start_fixture_site() -> tuple[ThreadingHTTPServer, str]:
    """Tiny local HTTP fixture server for remote-mode navigation & screenshot tests."""
    html = (
        "<!doctype html><html><head><title>Remote Fixture Page</title></head>"
        "<body style='background:#f4f7ff;color:#111;font-family:sans-serif;padding:24px'>"
        "<h1 id='heading'>Remote Fixture OK</h1>"
        "<p id='body-copy'>Loaded over CDP WebSocket transport.</p>"
        "</body></html>"
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/"


def _launch_remote_debug_chromium(
    profile_dir: Path,
) -> tuple[subprocess.Popen[bytes], str]:
    """Launch a standalone ``alk-chromium --headless=new --remote-debugging-port=0`` and return its WS URL."""
    binary = find_chromium()
    profile_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            binary,
            "--headless=new",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile_dir}",
            "--window-size=800,600",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    port_file = profile_dir / "DevToolsActivePort"
    deadline = time.monotonic() + 15.0
    ws_url: str | None = None
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"remote debug chromium exited early with code {proc.returncode}"
                )
            if port_file.is_file():
                lines = [
                    line.strip()
                    for line in port_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                if lines and lines[0].isdigit():
                    port = int(lines[0])
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/json/version", timeout=2.0
                        ) as resp:
                            meta = json.loads(resp.read().decode("utf-8"))
                        candidate = str(meta.get("webSocketDebuggerUrl") or "")
                        if candidate.startswith("ws://"):
                            ws_url = candidate
                            break
                    except Exception:  # noqa: BLE001
                        pass
            time.sleep(0.1)
        if not ws_url:
            raise TimeoutError(
                "remote debug chromium did not publish webSocketDebuggerUrl"
            )
        return proc, ws_url
    except BaseException:
        _terminate_proc_group(proc)
        raise


def _terminate_proc_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=2.0)


def test_remote_session_never_creates_local_dirs_or_subprocess(tmp_path: Path) -> None:
    """Remote ``BrowserSession`` skips profile/downloads/Popen/download-behavior and rebinds external proxy cleanly."""
    fake = _FakeRemoteTransport()
    external_proxy = CdpProxy(transport=None)
    external_proxy.start()
    session = BrowserSession(
        tmp_path,
        external_proxy=external_proxy,
        transport_factory=lambda: fake,
    )
    try:
        assert session.is_remote is True
        assert session.is_alive() is False

        session.start()
        assert session.is_alive() is True
        assert session._proc is None
        assert session.context_mode == "isolated"
        assert session._context_id == "ctx-remote-1"
        assert session._target_id == "created-target-1"
        assert session._session_id == "sess-created-target-1"

        # Never creates profile_dir or downloads_dir or configures browser downloads.
        assert not session.profile_dir.exists()
        assert not session.downloads_dir.exists()
        assert not any(m == "Browser.setDownloadBehavior" for m, _, _ in fake.calls)
        assert "ALK_BROWSER_DOWNLOADS" not in session.environment()
        assert (
            session.environment()["ALK_BROWSER_CDP_URL"]
            == external_proxy.authed_http_url
        )

        # External proxy was rebound with remote context callbacks and no local dirs.
        assert external_proxy._transport is fake
        assert external_proxy._downloads_dir is None
        assert external_proxy._workspace_dir is None
        assert external_proxy._active_context_id is not None
        assert external_proxy._active_context_id() == "ctx-remote-1"

        # Calling start() again while alive is a no-op.
        call_count = len(fake.calls)
        session.start()
        assert len(fake.calls) == call_count

        # Idempotent close without _proc.
        session.close()
        assert not session.is_alive()
        assert fake.close_count == 1
        session.close()
        assert fake.close_count == 1
    finally:
        session.close()
        external_proxy.close()


def test_remote_session_default_target_fallback_on_refused_create_context(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """When ``Target.createBrowserContext`` raises ``_CdpProtocolError`` on remote, fall back explicitly to ``default_target``."""
    fake = _FakeRemoteTransport(refuse_create_context=True)
    session = BrowserSession(tmp_path, transport_factory=lambda: fake)
    try:
        with caplog.at_level(logging.WARNING):
            session.start()
        assert session.context_mode == "default_target"
        assert session._context_id is None
        assert session._target_id == "default-page-1"
        assert session._session_id == "sess-default-page-1"
        assert any("default_target" in rec.message for rec in caplog.records)
    finally:
        session.close()


def test_remote_session_default_target_when_isolated_context_unsupported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """When ``isolated_context_supported=False``, skip ``createBrowserContext`` and attach or create a page target."""
    fake = _FakeRemoteTransport(existing_pages=[])
    session = BrowserSession(
        tmp_path,
        transport_factory=lambda: fake,
        isolated_context_supported=False,
    )
    try:
        with caplog.at_level(logging.WARNING):
            session.start()
        assert session.context_mode == "default_target"
        assert session._context_id is None
        assert session._target_id == "created-target-1"
        assert not any(m == "Target.createBrowserContext" for m, _, _ in fake.calls)
        assert any("default_target" in rec.message for rec in caplog.records)
    finally:
        session.close()


def test_remote_session_reset_with_on_reset_and_dead_restart(tmp_path: Path) -> None:
    """``reset()`` with ``on_reset`` swaps transport + rebinds proxy; without ``on_reset`` restarts dead transport."""
    t1 = _FakeRemoteTransport()
    t2 = _FakeRemoteTransport()
    on_reset_calls = 0

    def _on_reset() -> CdpTransport:
        nonlocal on_reset_calls
        on_reset_calls += 1
        return t2

    session = BrowserSession(
        tmp_path,
        storage_state={
            "origins": [
                {
                    "origin": "http://127.0.0.1:8080",
                    "localStorage": [{"name": "k", "value": "v"}],
                }
            ]
        },
        transport_factory=lambda: t1,
        on_reset=_on_reset,
    )
    try:
        session.start()
        orig_proxy_url = session.proxy.authed_http_url
        assert any(m == "Page.addScriptToEvaluateOnNewDocument" for m, _, _ in t1.calls)

        session.reset()
        assert on_reset_calls == 1
        assert t1.is_closed is True
        assert session.is_alive() is True
        assert session._transport is t2
        assert session.proxy.authed_http_url == orig_proxy_url
        assert session.proxy._transport is t2
        assert any(m == "Page.addScriptToEvaluateOnNewDocument" for m, _, _ in t2.calls)
    finally:
        session.close()

    # Without on_reset: dead transport triggers close + start().
    created: list[_FakeRemoteTransport] = []

    def _factory() -> CdpTransport:
        inst = _FakeRemoteTransport()
        created.append(inst)
        return inst

    session2 = BrowserSession(tmp_path / "s2", transport_factory=_factory)
    try:
        session2.start()
        assert len(created) == 1
        assert session2.is_alive() is True
        created[0].close()
        assert session2.is_alive() is False

        session2.reset()
        assert len(created) == 2
        assert session2.is_alive() is True
        assert session2._transport is created[1]
    finally:
        session2.close()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium binary not installed")
def test_remote_session_real_chromium_navigate_screenshot_and_context_mode(
    tmp_path: Path,
) -> None:
    """Connect ``BrowserSession`` to a real ``alk-chromium --remote-debugging-port=0`` over ``CdpWebSocketTransport``."""
    server, fixture_url = _start_fixture_site()
    proc, ws_url = _launch_remote_debug_chromium(tmp_path / "remote-chromium-profile")
    session = BrowserSession(
        tmp_path / "session-work",
        transport_factory=lambda: CdpWebSocketTransport(ws_url),
    )
    try:
        session.start()
        assert session.is_remote is True
        assert session.is_alive() is True
        assert session._proc is None
        assert session.context_mode == "isolated"
        assert not session.profile_dir.exists()
        assert not session.downloads_dir.exists()

        session.navigate(fixture_url, wait_seconds=0.5)
        assert "Remote Fixture OK" in session.dom_text()
        assert "Remote Fixture Page" in session.page_title()

        png = session.screenshot()
        assert png.startswith(b"\x89PNG")
        assert len(png) > 100
    finally:
        session.close()
        _terminate_proc_group(proc)
        server.shutdown()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium binary not installed")
def test_remote_session_real_chromium_default_target_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """When remote Chromium refuses ``Target.createBrowserContext``, fallback ``default_target`` still navigates and captures PNG."""
    server, fixture_url = _start_fixture_site()
    proc, ws_url = _launch_remote_debug_chromium(tmp_path / "remote-fallback-profile")
    session = BrowserSession(
        tmp_path / "session-fallback",
        transport_factory=lambda: _RefusingCreateContextWrapper(
            CdpWebSocketTransport(ws_url)
        ),
    )
    try:
        with caplog.at_level(logging.WARNING):
            session.start()
        assert session.is_remote is True
        assert session.is_alive() is True
        assert session._proc is None
        assert session.context_mode == "default_target"
        assert session._context_id is None
        assert any("default_target" in rec.message for rec in caplog.records)

        session.navigate(fixture_url, wait_seconds=0.5)
        assert "Remote Fixture OK" in session.dom_text()
        png = session.screenshot()
        assert png.startswith(b"\x89PNG")
        assert len(png) > 100
    finally:
        session.close()
        _terminate_proc_group(proc)
        server.shutdown()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium binary not installed")
def test_remote_session_real_chromium_reset_with_on_reset(tmp_path: Path) -> None:
    """Remote ``BrowserSession.reset()`` with ``on_reset`` swaps to a fresh ``CdpWebSocketTransport`` cleanly."""
    server, fixture_url = _start_fixture_site()
    proc, ws_url = _launch_remote_debug_chromium(tmp_path / "remote-reset-profile")
    transports: list[CdpWebSocketTransport] = []

    def _connect() -> CdpWebSocketTransport:
        t = CdpWebSocketTransport(ws_url)
        transports.append(t)
        return t

    session = BrowserSession(
        tmp_path / "session-reset",
        transport_factory=_connect,
        on_reset=_connect,
    )
    try:
        session.start()
        assert len(transports) == 1
        first_transport = transports[0]
        proxy_url = session.proxy.authed_http_url

        session.navigate(fixture_url, wait_seconds=0.5)
        assert "Remote Fixture OK" in session.dom_text()

        session.reset()
        assert len(transports) == 2
        assert first_transport.is_closed is True
        assert transports[1].is_closed is False
        assert session.is_alive() is True
        assert session._proc is None
        assert session.proxy.authed_http_url == proxy_url

        session.navigate(fixture_url, wait_seconds=0.5)
        assert "Remote Fixture OK" in session.dom_text()
        png = session.screenshot()
        assert png.startswith(b"\x89PNG")
    finally:
        session.close()
        _terminate_proc_group(proc)
        server.shutdown()
