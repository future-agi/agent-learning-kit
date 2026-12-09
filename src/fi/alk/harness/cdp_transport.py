"""CDP transport abstraction (``CdpTransport``) and Chromium pipe transport (``CdpPipeTransport``)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import select
import threading
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


class _CdpProtocolError(RuntimeError):
    """CDP error payload returned directly by Chromium (preserves original code/message)."""

    def __init__(self, method: str, cdp_error: dict[str, Any]) -> None:
        super().__init__(f"CDP {method} failed: {cdp_error}")
        self.cdp_error = dict(cdp_error)


@runtime_checkable
class CdpTransport(Protocol):
    """Transport boundary consumed by ``CdpProxy`` and ``BrowserSession``."""

    @property
    def is_closed(self) -> bool: ...

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None: ...

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None: ...

    def send_raw(self, payload: dict[str, Any]) -> None: ...

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]: ...

    def send_async_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]: ...

    def cancel_async_call(self, cid: int) -> None: ...

    def close(self) -> None: ...


class CdpPipeTransport:
    """Pure synchronous JSON-RPC multiplexer over Chromium's ``--remote-debugging-pipe`` (FD 3/4).

    Eliminates both the unauthenticated raw loopback TCP port (N3) AND ``asyncio.run()`` calls
    inside async schedulers (N1).
    """

    def __init__(self, write_fd: int, read_fd: int) -> None:
        self._write_fd = write_fd
        self._read_fd = read_fd
        self._fd_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._async_pending: dict[
            int, tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]], str]
        ] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._closed = False
        self._reader = threading.Thread(
            target=self._read_loop, name="alk-cdp-pipe", daemon=True
        )
        self._reader.start()

    @property
    def is_closed(self) -> bool:
        return self._closed

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._state_lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._state_lock:
            self._listeners = [cb for cb in self._listeners if cb is not fn]

    def _read_loop(self) -> None:
        buf = bytearray()
        try:
            while not self._closed:
                rfd = self._read_fd
                if rfd < 0:
                    break
                try:
                    ready, _, _ = select.select([rfd], [], [], 0.2)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                if self._closed or self._read_fd < 0:
                    break
                chunk = os.read(rfd, 65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    idx = buf.find(0)
                    if idx == -1:
                        break
                    raw = bytes(buf[:idx])
                    del buf[: idx + 1]
                    if not raw:
                        continue
                    try:
                        msg = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    self._dispatch(msg)
        except OSError:
            pass
        finally:
            self._close_read_fd()
            self._wake_all_closed()

    def _close_read_fd(self) -> None:
        with self._fd_lock:
            rfd = self._read_fd
            self._read_fd = -1
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass

    def _wake_all_closed(self) -> None:
        with self._state_lock:
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
            async_pending = list(self._async_pending.values())
            self._async_pending.clear()
        for ev, box in pending:
            box["error"] = {"code": -32000, "message": "CDP pipe closed"}
            ev.set()
        for loop, fut, _method in async_pending:

            def _fail(f: asyncio.Future[dict[str, Any]] = fut) -> None:
                if not f.done():
                    f.set_exception(RuntimeError("CDP pipe closed"))

            try:
                loop.call_soon_threadsafe(_fail)
            except RuntimeError:
                pass

    def _dispatch(self, msg: dict[str, Any]) -> None:
        msg_id = msg.get("id")
        if isinstance(msg_id, int):
            with self._state_lock:
                entry = self._pending.pop(msg_id, None)
                async_entry = (
                    None if entry is not None else self._async_pending.pop(msg_id, None)
                )
            if entry is not None:
                ev, box = entry
                box["message"] = msg
                ev.set()
                return
            if async_entry is not None:
                loop, fut, method = async_entry

                def _resolve(
                    f: asyncio.Future[dict[str, Any]] = fut,
                    m: dict[str, Any] = msg,
                    meth: str = method,
                ) -> None:
                    if f.done():
                        return
                    if "error" in m:
                        err = m["error"]
                        if isinstance(err, dict):
                            f.set_exception(_CdpProtocolError(meth, err))
                        else:
                            f.set_exception(RuntimeError(f"CDP {meth} failed: {err}"))
                    else:
                        f.set_result(dict(m.get("result") or {}))

                try:
                    loop.call_soon_threadsafe(_resolve)
                except RuntimeError:
                    pass
                return
        with self._state_lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(msg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("CDP pipe listener error: %s", exc)

    def send_raw(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\x00"
        with self._write_lock:
            if self._closed:
                raise RuntimeError("CDP pipe is closed")
            view = memoryview(raw)
            sent = 0
            while sent < len(raw):
                n = os.write(self._write_fd, view[sent:])
                if n <= 0:
                    raise OSError("short write on CDP pipe")
                sent += n

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        with self._state_lock:
            if self._closed:
                raise RuntimeError("CDP pipe is closed")
            cid = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending[cid] = (ev, box)

        payload: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self.send_raw(payload)
        except Exception:
            with self._state_lock:
                self._pending.pop(cid, None)
            raise

        if not ev.wait(timeout=timeout):
            with self._state_lock:
                self._pending.pop(cid, None)
            raise TimeoutError(f"CDP pipe call {method} timed out after {timeout}s")

        if "error" in box:
            raise RuntimeError(f"CDP {method} failed: {box['error']}")
        msg = box.get("message") or {}
        if "error" in msg:
            err = msg["error"]
            if isinstance(err, dict):
                raise _CdpProtocolError(method, err)
            raise RuntimeError(f"CDP {method} failed: {err}")
        return dict(msg.get("result") or {})

    def send_async_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        """Synchronously enqueue & write a CDP frame in strict FIFO order, returning an asyncio.Future."""
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._state_lock:
            if self._closed:
                raise RuntimeError("CDP pipe is closed")
            cid = self._next_id
            self._next_id += 1
            self._async_pending[cid] = (loop, fut, method)

        payload: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self.send_raw(payload)
        except Exception:
            with self._state_lock:
                self._async_pending.pop(cid, None)
            raise
        return cid, fut

    def cancel_async_call(self, cid: int) -> None:
        with self._state_lock:
            self._async_pending.pop(cid, None)

    def close(self) -> None:
        self._closed = True
        with self._write_lock:
            wfd = self._write_fd
            self._write_fd = -1
        if wfd >= 0:
            try:
                os.close(wfd)
            except OSError:
                pass
        self._wake_all_closed()
        if self._reader.is_alive() and threading.current_thread() is not self._reader:
            self._reader.join(timeout=2.0)
        # Only close _read_fd after _reader has stopped (so _read_loop can never read a reused fd).
        self._close_read_fd()
