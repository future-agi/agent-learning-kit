"""Unit and integration tests for ``CdpWebSocketTransport`` against a real local aiohttp WS server."""

from __future__ import annotations

import asyncio
import inspect
import json
import socket
import threading
import time
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from fi.alk.harness.browser_door import CdpProxy
from fi.alk.harness.cdp_transport import (
    CdpTransport,
    CdpWebSocketTransport,
    _CdpProtocolError,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LocalCdpWsServer:
    """Real local ``aiohttp.web`` WebSocket server emulating a remote CDP endpoint."""

    def __init__(
        self, *, reject_status: int | None = None, stall_connect: bool = False
    ) -> None:
        self.port = _free_port()
        self.reject_status = reject_status
        self.stall_connect = stall_connect
        self.connect_count = 0
        self.received_headers: list[dict[str, str]] = []
        self.received_messages: list[dict[str, Any]] = []
        self.raw_ping_event = threading.Event()
        self.held_call_event = threading.Event()
        self._active_ws: web.WebSocketResponse | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_ev: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="test-cdp-ws-server", daemon=True
        )

    def url(self, path: str = "/devtools/browser/test") -> str:
        return f"ws://127.0.0.1:{self.port}{path}"

    def start(self) -> None:
        self._thread.start()
        assert self._ready.wait(timeout=5.0), "test WS server failed to start"

    def stop(self) -> None:
        loop = self._loop
        stop_ev = self._stop_ev
        if loop is not None and stop_ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop_ev.set)
            except RuntimeError:
                pass
        if self._thread.is_alive():
            self._thread.join(timeout=5.0)

    def push_event(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        assert loop is not None

        async def _send() -> None:
            ws = self._active_ws
            if ws is not None and not ws.closed:
                await ws.send_str(json.dumps(payload))

        asyncio.run_coroutine_threadsafe(_send(), loop).result(timeout=5.0)

    def disconnect_client(self) -> None:
        loop = self._loop
        assert loop is not None

        async def _drop() -> None:
            ws = self._active_ws
            if ws is not None and not ws.closed:
                await ws.close(code=1001, message=b"server going away")

        asyncio.run_coroutine_threadsafe(_drop(), loop).result(timeout=5.0)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                pass
            loop.close()

    async def _serve(self) -> None:
        self._stop_ev = asyncio.Event()
        app = web.Application()
        app.router.add_get("/{tail:.*}", self._handle_ws)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        self._ready.set()
        try:
            await self._stop_ev.wait()
        finally:
            if self._active_ws is not None and not self._active_ws.closed:
                await self._active_ws.close()
            await runner.cleanup()

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        self.connect_count += 1
        self.received_headers.append(dict(request.headers))
        if self.stall_connect:
            await asyncio.sleep(5.0)
            return web.Response(status=504, text="timed out")
        if self.reject_status is not None:
            return web.Response(status=self.reject_status, text="forbidden")

        ws = web.WebSocketResponse(max_msg_size=64 * 1024 * 1024)
        await ws.prepare(request)
        self._active_ws = ws
        try:
            async for ws_msg in ws:
                if ws_msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                msg = json.loads(ws_msg.data)
                self.received_messages.append(msg)
                method = msg.get("method")
                if method == "Browser.getVersion":
                    await ws.send_json(
                        {
                            "id": msg["id"],
                            "result": {
                                "product": "MockRemoteChrome",
                                "protocolVersion": "1.3",
                                "userAgent": "MockRemoteChrome/1.0",
                                "jsVersion": "1.0",
                                "seen_session": msg.get("sessionId"),
                                "seen_params": msg.get("params"),
                            },
                        }
                    )
                elif method == "Runtime.evaluate":
                    await ws.send_json(
                        {
                            "id": msg["id"],
                            "error": {"code": -32000, "message": "remote eval boom"},
                        }
                    )
                elif method == "Custom.rawPing":
                    self.raw_ping_event.set()
                elif method == "Custom.hold":
                    self.held_call_event.set()
                    # Intentionally never replies so caller stays pending until disconnect.
                elif method == "Custom.slowCancel":
                    await asyncio.sleep(0.05)
                    if not ws.closed:
                        await ws.send_json({"id": msg["id"], "result": {"late": True}})
        finally:
            if self._active_ws is ws:
                self._active_ws = None
        return ws


def test_cdp_websocket_transport_satisfies_protocol_and_signatures() -> None:
    """``CdpWebSocketTransport`` satisfies ``CdpTransport`` statically and at runtime."""
    assert isinstance(CdpTransport.is_closed, property)
    assert isinstance(CdpWebSocketTransport.is_closed, property)

    expected_methods = (
        "add_listener",
        "remove_listener",
        "send_raw",
        "call",
        "send_async_call",
        "cancel_async_call",
        "close",
    )
    for name in expected_methods:
        proto_sig = inspect.signature(getattr(CdpTransport, name))
        impl_sig = inspect.signature(getattr(CdpWebSocketTransport, name))
        proto_params = [
            (p.name, p.kind, p.default) for p in proto_sig.parameters.values()
        ]
        impl_params = [
            (p.name, p.kind, p.default) for p in impl_sig.parameters.values()
        ]
        assert impl_params == proto_params, f"signature mismatch on {name}"

    server = _LocalCdpWsServer()
    server.start()
    transport = CdpWebSocketTransport(
        server.url("/devtools/browser/proto"),
        headers={"X-Custom-Auth": "header-secret-123"},
    )
    try:
        assert isinstance(transport, CdpTransport)
        assert not transport.is_closed
        assert server.connect_count == 1
        assert server.received_headers[0].get("X-Custom-Auth") == "header-secret-123"
    finally:
        transport.close()
        server.stop()


def test_cdp_websocket_transport_round_trip_async_raw_listeners_and_close() -> None:
    """Exercise sync call, protocol errors, async calls, cancel, send_raw, listeners, and idempotent close."""
    server = _LocalCdpWsServer()
    server.start()
    transport = CdpWebSocketTransport(server.url("/devtools/browser/rt"))
    try:
        # 1. Event listeners delivered on transport thread and removable.
        seen_a: list[dict[str, Any]] = []
        seen_b: list[dict[str, Any]] = []
        listener_threads: list[str] = []
        first_ev = threading.Event()
        second_ev = threading.Event()

        def _listener_a(msg: dict[str, Any]) -> None:
            listener_threads.append(threading.current_thread().name)
            seen_a.append(msg)
            if msg.get("method") == "Page.loadEventFired":
                first_ev.set()
            elif msg.get("method") == "Page.domContentEventFired":
                second_ev.set()

        def _listener_b(msg: dict[str, Any]) -> None:
            seen_b.append(msg)

        transport.add_listener(_listener_a)
        transport.add_listener(_listener_b)
        server.push_event({"method": "Page.loadEventFired", "params": {"ts": 1}})
        assert first_ev.wait(timeout=5.0)
        assert len(seen_a) == 1
        assert len(seen_b) == 1
        assert listener_threads == ["alk-cdp-ws"]

        transport.remove_listener(_listener_b)
        server.push_event({"method": "Page.domContentEventFired", "params": {"ts": 2}})
        assert second_ev.wait(timeout=5.0)
        assert [m["method"] for m in seen_a] == [
            "Page.loadEventFired",
            "Page.domContentEventFired",
        ]
        assert [m["method"] for m in seen_b] == ["Page.loadEventFired"]

        # 2. Sync call() and _CdpProtocolError.
        res = transport.call(
            "Browser.getVersion", {"k": "v"}, session_id="sid-ws-1", timeout=5.0
        )
        assert res["product"] == "MockRemoteChrome"
        assert res["seen_session"] == "sid-ws-1"
        assert res["seen_params"] == {"k": "v"}

        with pytest.raises(_CdpProtocolError) as exc_info:
            transport.call("Runtime.evaluate", timeout=5.0)
        assert exc_info.value.cdp_error == {
            "code": -32000,
            "message": "remote eval boom",
        }

        # 3. send_async_call(), protocol error on async call, and cancel_async_call().
        async def _exercise_async() -> dict[str, Any]:
            loop = asyncio.get_running_loop()
            _, fut = transport.send_async_call(
                "Browser.getVersion", {"a": 1}, session_id="sid-async", loop=loop
            )
            ok = await asyncio.wait_for(fut, timeout=5.0)

            _, err_fut = transport.send_async_call("Runtime.evaluate", {}, loop=loop)
            with pytest.raises(_CdpProtocolError) as async_err:
                await asyncio.wait_for(err_fut, timeout=5.0)
            assert async_err.value.cdp_error["message"] == "remote eval boom"

            cid_cancel, cancel_fut = transport.send_async_call(
                "Custom.slowCancel", {}, loop=loop
            )
            transport.cancel_async_call(cid_cancel)
            assert cid_cancel not in transport._async_pending
            await asyncio.sleep(0.1)
            assert not cancel_fut.done()
            return ok

        async_res = asyncio.run(_exercise_async())
        assert async_res["product"] == "MockRemoteChrome"
        assert async_res["seen_session"] == "sid-async"

        # 4. send_raw() sends JSON frames directly.
        transport.send_raw(
            {"id": 7777, "method": "Custom.rawPing", "params": {"ok": 1}}
        )
        assert server.raw_ping_event.wait(timeout=5.0)
        assert any(
            m.get("method") == "Custom.rawPing" and m.get("params") == {"ok": 1}
            for m in server.received_messages
        )

        # 5. Idempotent close().
        assert not transport.is_closed
        transport.close()
        assert transport.is_closed
        transport.close()
        assert transport.is_closed

        with pytest.raises(ConnectionError):
            transport.send_raw({"method": "Browser.getVersion"})
        with pytest.raises(ConnectionError):
            transport.call("Browser.getVersion", timeout=1.0)
        with pytest.raises(ConnectionError):
            loop = asyncio.new_event_loop()
            try:
                transport.send_async_call("Browser.getVersion", loop=loop)
            finally:
                loop.close()
    finally:
        transport.close()
        server.stop()


def test_cdp_websocket_transport_server_disconnect_wakes_pending_no_reconnect() -> None:
    """Server-initiated disconnect flips ``is_closed``, wakes pending sync/async calls with ``ConnectionError``, and never reconnects."""
    server = _LocalCdpWsServer()
    server.start()
    transport = CdpWebSocketTransport(server.url("/devtools/browser/drop"))

    sync_errors: list[BaseException] = []
    sync_done = threading.Event()

    def _sync_caller() -> None:
        try:
            transport.call("Custom.hold", timeout=5.0)
        except BaseException as exc:  # noqa: BLE001
            sync_errors.append(exc)
        finally:
            sync_done.set()

    async_errors: list[BaseException] = []
    async_registered = threading.Event()
    async_done = threading.Event()

    def _async_caller() -> None:
        async def _run() -> None:
            loop = asyncio.get_running_loop()
            _, fut = transport.send_async_call("Custom.hold", {}, loop=loop)
            async_registered.set()
            try:
                await asyncio.wait_for(fut, timeout=5.0)
            except BaseException as exc:  # noqa: BLE001
                async_errors.append(exc)

        try:
            asyncio.run(_run())
        finally:
            async_done.set()

    t_sync = threading.Thread(target=_sync_caller, daemon=True)
    t_async = threading.Thread(target=_async_caller, daemon=True)
    t_sync.start()
    t_async.start()
    try:
        assert server.held_call_event.wait(timeout=5.0)
        assert async_registered.wait(timeout=5.0)
        # Brief pause so both hold frames are in flight before server drops socket.
        time.sleep(0.05)

        server.disconnect_client()

        assert sync_done.wait(timeout=5.0)
        assert async_done.wait(timeout=5.0)
        assert len(sync_errors) == 1
        assert isinstance(sync_errors[0], ConnectionError)
        assert len(async_errors) == 1
        assert isinstance(async_errors[0], ConnectionError)
        assert transport.is_closed

        # Verify NO auto-reconnect occurred.
        time.sleep(0.15)
        assert server.connect_count == 1
        with pytest.raises(ConnectionError):
            transport.call("Browser.getVersion", timeout=1.0)
        with pytest.raises(ConnectionError):
            transport.send_raw({"method": "Browser.getVersion"})
    finally:
        transport.close()
        server.stop()


def test_cdp_websocket_transport_redacts_secrets_in_repr_str_and_errors() -> None:
    """``repr()``, ``str()``, and connect error messages never leak WS URL secrets or headers."""
    secret_query = "signingKey=super-secret-signing-token-xyz"
    secret_header = "Bearer super-secret-header-token-999"

    server = _LocalCdpWsServer()
    server.start()
    secret_url = f"{server.url('/devtools/browser/s1')}?{secret_query}"
    transport = CdpWebSocketTransport(
        secret_url,
        headers={"Authorization": secret_header},
    )
    try:
        r = repr(transport)
        s = str(transport)
        assert "super-secret-signing-token-xyz" not in r
        assert "super-secret-signing-token-xyz" not in s
        assert "super-secret-header-token-999" not in r
        assert "super-secret-header-token-999" not in s
        assert "ws://" not in r
        assert "ws://" not in s
    finally:
        transport.close()
        server.stop()

    # Connect failure (HTTP 403) redacts secret query params and headers.
    reject_server = _LocalCdpWsServer(reject_status=403)
    reject_server.start()
    try:
        bad_url = f"{reject_server.url('/devtools/browser/denied')}?{secret_query}"
        with pytest.raises(ConnectionError) as conn_exc:
            CdpWebSocketTransport(
                bad_url,
                headers={"Authorization": secret_header},
                connect_timeout=3.0,
            )
        msg = str(conn_exc.value)
        assert "super-secret-signing-token-xyz" not in msg
        assert "super-secret-header-token-999" not in msg
        assert f"ws://127.0.0.1:{reject_server.port}/devtools/browser/denied" in msg
    finally:
        reject_server.stop()

    # Connect timeout redacts secret query params.
    slow_server = _LocalCdpWsServer(stall_connect=True)
    slow_server.start()
    try:
        slow_url = f"{slow_server.url('/devtools/browser/slow')}?{secret_query}"
        with pytest.raises(TimeoutError) as timeout_exc:
            CdpWebSocketTransport(slow_url, connect_timeout=0.25)
        tmsg = str(timeout_exc.value)
        assert "super-secret-signing-token-xyz" not in tmsg
        assert f"ws://127.0.0.1:{slow_server.port}/devtools/browser/slow" in tmsg
    finally:
        slow_server.stop()


def test_cdp_proxy_works_over_cdp_websocket_transport() -> None:
    """``CdpProxy`` serves ``/json/version`` and forwards allowed WS commands over ``CdpWebSocketTransport``."""
    server = _LocalCdpWsServer()
    server.start()
    transport = CdpWebSocketTransport(server.url("/devtools/browser/proxy"))
    proxy = CdpProxy(transport=transport)
    proxy.start()
    try:
        assert proxy.running()

        async def _probe() -> tuple[dict[str, Any], dict[str, Any]]:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{proxy.authed_http_url}/json/version") as resp:
                    assert resp.status == 200
                    version = await resp.json()
                async with session.ws_connect(proxy.authed_ws_url) as ws:
                    await ws.send_json({"id": 1, "method": "Browser.getVersion"})
                    reply = await ws.receive_json(timeout=5.0)
                return version, reply

        version, reply = asyncio.run(_probe())
        assert version["Browser"] == "MockRemoteChrome"
        assert reply["id"] == 1
        assert reply["result"]["product"] == "MockRemoteChrome"
    finally:
        proxy.close()
        transport.close()
        server.stop()
