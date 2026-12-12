"""Conformance and round-trip tests for ``CdpTransport`` and ``CdpPipeTransport``."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import select
import threading
import time
import typing
from collections.abc import Callable
from typing import Any

import aiohttp
import pytest

from fi.alk.harness import browser_door, cdp_transport
from fi.alk.harness.browser_door import (
    CdpPipeTransport as BrowserDoorCdpPipeTransport,
    CdpProxy,
)
from fi.alk.harness.cdp_transport import (
    CdpPipeTransport,
    CdpTransport,
    _CdpProtocolError,
)


def _read_null_frame(rfd: int, *, timeout: float = 5.0) -> dict[str, Any]:
    """Read one null-terminated JSON message from ``rfd`` within ``timeout`` seconds."""
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out reading null-terminated JSON frame")
        ready, _, _ = select.select([rfd], [], [], min(0.05, remaining))
        if not ready:
            continue
        chunk = os.read(rfd, 65536)
        if not chunk:
            raise EOFError("pipe closed before null terminator")
        buf.extend(chunk)
        idx = buf.find(0)
        if idx != -1:
            return json.loads(bytes(buf[:idx]).decode("utf-8"))


def _write_null_frame(wfd: int, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\x00"
    os.write(wfd, raw)


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


class _FakeCdpTransport:
    """Minimal standalone ``CdpTransport`` implementation (not a ``CdpPipeTransport``)."""

    def __init__(self, *, product: str = "FakeTransportBrowser") -> None:
        self.product = product
        self._closed = False
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._next_id = 1
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.raw_messages: list[dict[str, Any]] = []
        self.cancelled_ids: list[int] = []

    @property
    def is_closed(self) -> bool:
        return self._closed

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners = [cb for cb in self._listeners if cb != fn]

    def send_raw(self, payload: dict[str, Any]) -> None:
        if self._closed:
            raise RuntimeError("fake transport is closed")
        self.raw_messages.append(dict(payload))

    def _dispatch_result(self, method: str) -> dict[str, Any]:
        if method == "Browser.getVersion":
            return {
                "product": self.product,
                "protocolVersion": "1.3",
                "userAgent": f"{self.product}/1.0",
                "jsVersion": "1.0",
            }
        if method == "Target.getTargets":
            return {
                "targetInfos": [
                    {
                        "targetId": "target-1",
                        "type": "page",
                        "title": "Fake Page",
                        "url": "https://example.test/",
                    }
                ]
            }
        return {"ok": True, "method": method}

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("fake transport is closed")
        self.calls.append((method, dict(params or {}), session_id))
        return self._dispatch_result(method)

    def send_async_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        if self._closed:
            raise RuntimeError("fake transport is closed")
        cid = self._next_id
        self._next_id += 1
        self.calls.append((method, dict(params or {}), session_id))
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        result = self._dispatch_result(method)

        def _resolve() -> None:
            if not fut.done():
                fut.set_result(result)

        loop.call_soon_threadsafe(_resolve)
        return cid, fut

    def cancel_async_call(self, cid: int) -> None:
        self.cancelled_ids.append(cid)

    def close(self) -> None:
        self._closed = True

    def emit(self, msg: dict[str, Any]) -> None:
        for fn in list(self._listeners):
            fn(msg)


def test_browser_door_reexports_cdp_transport_symbols() -> None:
    """Existing ``browser_door`` imports resolve to the exact ``cdp_transport`` classes."""
    assert BrowserDoorCdpPipeTransport is CdpPipeTransport
    assert browser_door.CdpPipeTransport is cdp_transport.CdpPipeTransport
    assert browser_door.CdpTransport is cdp_transport.CdpTransport
    assert browser_door._CdpProtocolError is cdp_transport._CdpProtocolError


def test_cdp_pipe_transport_satisfies_protocol_and_signatures() -> None:
    """``CdpPipeTransport`` conforms statically and dynamically to ``CdpTransport``."""
    assert isinstance(CdpTransport.is_closed, property)
    assert isinstance(CdpPipeTransport.is_closed, property)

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
        impl_sig = inspect.signature(getattr(CdpPipeTransport, name))
        proto_params = [
            (p.name, p.kind, p.default) for p in proto_sig.parameters.values()
        ]
        impl_params = [
            (p.name, p.kind, p.default) for p in impl_sig.parameters.values()
        ]
        assert impl_params == proto_params, f"signature mismatch on {name}"

    r_to, w_to = os.pipe()
    r_from, w_from = os.pipe()
    transport = CdpPipeTransport(w_to, r_from)
    try:
        assert isinstance(transport, CdpTransport)
    finally:
        transport.close()
        _close_quietly(r_to)
        _close_quietly(w_from)


def test_cdp_proxy_annotations_use_cdp_transport() -> None:
    """``CdpProxy.__init__`` and ``rebind`` are typed against ``CdpTransport``."""
    init_hints = typing.get_type_hints(CdpProxy.__init__)
    rebind_hints = typing.get_type_hints(CdpProxy.rebind)
    assert init_hints["transport"] == CdpTransport | None
    assert rebind_hints["transport"] is CdpTransport


def test_cdp_pipe_transport_round_trip_listeners_and_idempotent_close() -> None:
    """Round-trip null-terminated JSON, listeners, async calls, and idempotent close."""
    r_to_peer, w_to_peer = os.pipe()
    r_from_peer, w_from_peer = os.pipe()
    transport = CdpPipeTransport(w_to_peer, r_from_peer)

    peer_received: list[dict[str, Any]] = []
    raw_received_ev = threading.Event()
    stop_peer = threading.Event()

    def _peer_loop() -> None:
        buf = bytearray()
        while not stop_peer.is_set():
            try:
                ready, _, _ = select.select([r_to_peer], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(r_to_peer, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while (idx := buf.find(0)) != -1:
                raw = bytes(buf[:idx])
                del buf[: idx + 1]
                if not raw:
                    continue
                msg = json.loads(raw.decode("utf-8"))
                peer_received.append(msg)
                method = msg.get("method")
                if method == "Browser.getVersion":
                    _write_null_frame(
                        w_from_peer,
                        {
                            "id": msg["id"],
                            "result": {
                                "product": "PipeMockChrome",
                                "seen_session": msg.get("sessionId"),
                            },
                        },
                    )
                elif method == "Runtime.evaluate":
                    _write_null_frame(
                        w_from_peer,
                        {
                            "id": msg["id"],
                            "error": {"code": -32000, "message": "eval boom"},
                        },
                    )
                elif method == "Custom.rawPing":
                    raw_received_ev.set()

    peer_thread = threading.Thread(target=_peer_loop, daemon=True)
    peer_thread.start()
    try:
        # 1. Event listener delivery and removal.
        seen_a: list[dict[str, Any]] = []
        seen_b: list[dict[str, Any]] = []
        first_ev = threading.Event()
        second_ev = threading.Event()

        def _listener_a(msg: dict[str, Any]) -> None:
            seen_a.append(msg)
            if msg.get("method") == "Page.loadEventFired":
                first_ev.set()
            elif msg.get("method") == "Page.domContentEventFired":
                second_ev.set()

        def _listener_b(msg: dict[str, Any]) -> None:
            seen_b.append(msg)

        transport.add_listener(_listener_a)
        transport.add_listener(_listener_b)
        _write_null_frame(
            w_from_peer,
            {"method": "Page.loadEventFired", "params": {"timestamp": 1.0}},
        )
        assert first_ev.wait(timeout=5.0)
        assert len(seen_a) == 1
        assert len(seen_b) == 1

        transport.remove_listener(_listener_b)
        _write_null_frame(
            w_from_peer,
            {"method": "Page.domContentEventFired", "params": {"timestamp": 2.0}},
        )
        assert second_ev.wait(timeout=5.0)
        assert [m["method"] for m in seen_a] == [
            "Page.loadEventFired",
            "Page.domContentEventFired",
        ]
        assert [m["method"] for m in seen_b] == ["Page.loadEventFired"]

        # 2. Synchronous call() round-trip and protocol error handling.
        res = transport.call(
            "Browser.getVersion", {"k": "v"}, session_id="sid-1", timeout=5.0
        )
        assert res == {"product": "PipeMockChrome", "seen_session": "sid-1"}

        with pytest.raises(_CdpProtocolError) as exc_info:
            transport.call("Runtime.evaluate", timeout=5.0)
        assert exc_info.value.cdp_error == {"code": -32000, "message": "eval boom"}

        # 3. Async call round-trip and cancel_async_call.
        async def _exercise_async() -> dict[str, Any]:
            loop = asyncio.get_running_loop()
            _, fut = transport.send_async_call(
                "Browser.getVersion", {}, session_id="sid-async", loop=loop
            )
            async_res = await asyncio.wait_for(fut, timeout=5.0)
            cid_cancel, _ = transport.send_async_call("Target.ignored", {}, loop=loop)
            transport.cancel_async_call(cid_cancel)
            return async_res

        async_res = asyncio.run(_exercise_async())
        assert async_res == {"product": "PipeMockChrome", "seen_session": "sid-async"}

        # 4. send_raw writes null-terminated JSON directly.
        transport.send_raw({"id": 9999, "method": "Custom.rawPing", "params": {"x": 7}})
        assert raw_received_ev.wait(timeout=5.0)
        assert any(
            m.get("method") == "Custom.rawPing" and m.get("params") == {"x": 7}
            for m in peer_received
        )

        # 5. Idempotent close().
        assert not transport.is_closed
        transport.close()
        assert transport.is_closed
        transport.close()
        assert transport.is_closed

        with pytest.raises(RuntimeError):
            transport.send_raw({"method": "Browser.getVersion"})
        with pytest.raises(RuntimeError):
            transport.call("Browser.getVersion", timeout=1.0)
    finally:
        stop_peer.set()
        transport.close()
        _close_quietly(w_from_peer)
        _close_quietly(r_to_peer)
        peer_thread.join(timeout=2.0)


def test_cdp_pipe_transport_peer_eof_wakes_pending_call() -> None:
    """Closing the peer write end marks the transport closed and wakes pending calls."""
    r_to_peer, w_to_peer = os.pipe()
    r_from_peer, w_from_peer = os.pipe()
    transport = CdpPipeTransport(w_to_peer, r_from_peer)

    errors: list[BaseException] = []
    done = threading.Event()

    def _caller() -> None:
        try:
            transport.call("Browser.getVersion", timeout=5.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    caller = threading.Thread(target=_caller, daemon=True)
    caller.start()
    try:
        frame = _read_null_frame(r_to_peer, timeout=5.0)
        assert frame["method"] == "Browser.getVersion"
        _close_quietly(w_from_peer)
        assert done.wait(timeout=5.0)
        assert len(errors) == 1
        assert isinstance(errors[0], RuntimeError)
        assert transport.is_closed
    finally:
        transport.close()
        _close_quietly(r_to_peer)
        _close_quietly(w_from_peer)


def test_cdp_proxy_works_with_minimal_fake_cdp_transport() -> None:
    """``CdpProxy`` operates over any ``CdpTransport`` without ``CdpPipeTransport`` internals."""
    fake1 = _FakeCdpTransport(product="FakeTransportBrowser")
    fake2 = _FakeCdpTransport(product="ReboundTransportBrowser")
    assert isinstance(fake1, CdpTransport)
    assert not isinstance(fake1, CdpPipeTransport)

    proxy = CdpProxy(transport=fake1)
    proxy.start()
    try:
        assert proxy.running()

        fake1.emit(
            {
                "method": "Page.frameNavigated",
                "params": {"frame": {"id": "f1", "url": "https://example.test/home"}},
            }
        )
        assert proxy.page_url() == "https://example.test/home"

        async def _check_http_and_ws() -> None:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{proxy.authed_http_url}/json/version") as resp:
                    assert resp.status == 200
                    body = await resp.json()
                    assert body["Browser"] == "FakeTransportBrowser"

                async with session.get(f"{proxy.authed_http_url}/json/list") as resp:
                    assert resp.status == 200
                    targets = await resp.json()
                    assert len(targets) == 1
                    assert targets[0]["id"] == "target-1"

                async with session.ws_connect(proxy.authed_ws_url) as ws:
                    await ws.send_json({"id": 1, "method": "Browser.getVersion"})
                    reply = await ws.receive_json(timeout=5.0)
                    assert reply["id"] == 1
                    assert reply["result"]["product"] == "FakeTransportBrowser"

                    await ws.send_json({"id": 2, "method": "Browser.close"})
                    refused = await ws.receive_json(timeout=5.0)
                    assert refused["id"] == 2
                    assert "error" in refused
                    assert "not allowed" in refused["error"]["message"]

        asyncio.run(_check_http_and_ws())
        assert all(method != "Browser.close" for method, _, _ in fake1.calls)

        proxy.rebind(fake2)
        assert len(fake1._listeners) == 0
        assert len(fake2._listeners) == 1
        fake2.emit(
            {
                "method": "Page.frameNavigated",
                "params": {"frame": {"id": "f2", "url": "https://example.test/new"}},
            }
        )
        assert proxy.page_url() == "https://example.test/new"

        async def _check_rebound_version() -> dict[str, Any]:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{proxy.authed_http_url}/json/version") as resp:
                    assert resp.status == 200
                    return await resp.json()

        rebound_body = asyncio.run(_check_rebound_version())
        assert rebound_body["Browser"] == "ReboundTransportBrowser"

        proxy.release()
        assert not proxy.running()
        assert len(fake2._listeners) == 0
    finally:
        proxy.close()
