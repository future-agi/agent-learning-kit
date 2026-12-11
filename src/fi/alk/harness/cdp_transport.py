"""CDP transport abstraction (``CdpTransport``), pipe transport (``CdpPipeTransport``), and WebSocket transport (``CdpWebSocketTransport``)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import select
import threading
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

from .visual_evidence import _strip_url_secrets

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


class CdpWebSocketTransport:
    """Synchronous/async JSON-RPC multiplexer over a remote CDP WebSocket URL.

    Owns a dedicated daemon thread running a private asyncio event loop and an
    ``aiohttp.ClientSession`` WebSocket connection. Never auto-reconnects: on
    disconnect, error, or EOF it flips ``is_closed`` and fails every pending
    caller with ``ConnectionError`` so ``BrowserSession.reset()`` provisions a
    clean remote session instead of silently corrupting episode state.
    """

    def __init__(
        self,
        ws_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        connect_timeout: float = 15.0,
        max_msg_size: int = 64 * 1024 * 1024,
        allow_private_network: bool = True,
    ) -> None:
        self._ws_url = str(ws_url)
        self._safe_url = _strip_url_secrets(self._ws_url)
        self._headers = dict(headers) if headers is not None else {}
        self._connect_timeout = float(connect_timeout)
        self._max_msg_size = int(max_msg_size)
        self._allow_private_network = bool(allow_private_network)

        self._state_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._async_pending: dict[
            int, tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]], str]
        ] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._closed = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws: Any = None
        self._session: Any = None
        self._send_lock: asyncio.Lock | None = None
        self._main_task: asyncio.Task[None] | None = None
        self._ready = threading.Event()
        self._connect_error: BaseException | None = None

        self._thread = threading.Thread(
            target=self._run_thread, name="alk-cdp-ws", daemon=True
        )
        self._thread.start()

        if not self._ready.wait(timeout=self._connect_timeout + 1.0):
            self.close()
            raise TimeoutError(
                f"CDP WebSocket connect to {self._safe_url} timed out after "
                f"{self._connect_timeout}s"
            )
        if self._connect_error is not None:
            err = self._connect_error
            self.close()
            if isinstance(err, (TimeoutError, asyncio.TimeoutError)):
                raise TimeoutError(
                    f"CDP WebSocket connect to {self._safe_url} timed out after "
                    f"{self._connect_timeout}s"
                ) from None
            detail = self._sanitize_error_detail(err)
            raise ConnectionError(
                f"CDP WebSocket connect to {self._safe_url} failed: "
                f"{type(err).__name__}: {detail}"
            ) from None

    def __repr__(self) -> str:
        return f"<CdpWebSocketTransport closed={self._closed}>"

    def _sanitize_error_detail(self, exc: BaseException) -> str:
        detail = str(exc)
        if self._ws_url and self._ws_url in detail:
            detail = detail.replace(self._ws_url, self._safe_url)
        try:
            parts = urlsplit(self._ws_url)
        except ValueError:
            return "<redacted>"
        if parts.query and parts.query in detail:
            detail = detail.replace(parts.query, "<redacted>")
        if parts.password and parts.password in detail:
            detail = detail.replace(parts.password, "<redacted>")
        if parts.fragment and parts.fragment in detail:
            detail = detail.replace(parts.fragment, "<redacted>")
        for val in self._headers.values():
            if val and val in detail:
                detail = detail.replace(val, "<redacted>")
        return detail

    @property
    def is_closed(self) -> bool:
        return self._closed

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._state_lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        with self._state_lock:
            self._listeners = [cb for cb in self._listeners if cb is not fn]

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self._main_task = loop.create_task(self._async_main())
            loop.run_until_complete(self._main_task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            if not self._ready.is_set():
                self._connect_error = exc
                self._ready.set()
        finally:
            self._wake_all_closed()
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._main_task = None
                self._ws = None
                self._session = None
                self._send_lock = None
                self._loop = None
                try:
                    loop.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _async_main(self) -> None:
        import aiohttp
        import aiohttp.abc
        import socket as _socket

        self._send_lock = asyncio.Lock()
        connector: aiohttp.TCPConnector | None = None
        if not self._allow_private_network:
            import ipaddress
            from urllib.parse import urlsplit as _urlsplit

            from .egress_proxy import (
                is_forbidden_host_name,
                is_forbidden_ip,
                is_numeric_ipv4_host,
            )

            # Validate literal IP / forbidden hostname upfront because aiohttp skips its
            # custom resolver for IP-literal hosts.
            ws_host = (
                (_urlsplit(self._ws_url).hostname or "")
                .strip()
                .strip("[]")
                .lower()
                .rstrip(".")
            )
            if not ws_host or is_forbidden_host_name(
                ws_host, include_non_public_suffixes=True
            ):
                self._connect_error = ConnectionError(
                    f"SSRF blocked: forbidden WebSocket host {ws_host!r}"
                )
                self._closed = True
                self._ready.set()
                return
            try:
                ipaddress.ip_address(ws_host)
            except ValueError:
                if is_numeric_ipv4_host(ws_host):
                    self._connect_error = ConnectionError(
                        f"SSRF blocked: numeric IPv4 WebSocket host {ws_host!r}"
                    )
                    self._closed = True
                    self._ready.set()
                    return
            else:
                if is_forbidden_ip(ws_host, allow_loopback=False):
                    self._connect_error = ConnectionError(
                        f"SSRF blocked: forbidden WebSocket IP {ws_host!r}"
                    )
                    self._closed = True
                    self._ready.set()
                    return

            class _SsrfValidatingResolver(aiohttp.abc.AbstractResolver):
                def __init__(self, inner: aiohttp.abc.AbstractResolver) -> None:
                    self._inner = inner

                async def resolve(
                    self,
                    host: str,
                    port: int = 0,
                    family: int = _socket.AF_UNSPEC,
                ) -> list[aiohttp.abc.ResolveResult]:
                    norm = (host or "").strip().strip("[]").lower().rstrip(".")
                    if not norm or is_forbidden_host_name(
                        norm, include_non_public_suffixes=True
                    ):
                        raise ConnectionError(
                            f"SSRF blocked: forbidden WebSocket host {norm!r}"
                        )
                    import ipaddress

                    try:
                        ipaddress.ip_address(norm)
                    except ValueError:
                        if is_numeric_ipv4_host(norm):
                            raise ConnectionError(
                                f"SSRF blocked: numeric IPv4 WebSocket host {norm!r}"
                            ) from None
                    results = await self._inner.resolve(host, port, family=family)
                    if not results:
                        raise ConnectionError(
                            f"DNS returned no addresses for WebSocket host {norm!r}"
                        )
                    for item in results:
                        ip_str = str(item.get("host") or "")
                        if not ip_str or is_forbidden_ip(
                            ip_str, allow_loopback=False
                        ):
                            raise ConnectionError(
                                f"SSRF blocked: WebSocket host {norm!r} resolved to forbidden IP {ip_str}"
                            )
                    return results

                async def close(self) -> None:
                    await self._inner.close()

            connector = aiohttp.TCPConnector(
                resolver=_SsrfValidatingResolver(aiohttp.DefaultResolver())
            )
        trace_config = aiohttp.TraceConfig()

        async def _forbid_redirect(
            _session: Any,
            _ctx: Any,
            params: Any,
        ) -> None:
            raise ConnectionError(
                f"WebSocket handshake redirect refused (status={getattr(getattr(params, 'response', None), 'status', '?')})"
            )

        trace_config.on_request_redirect.append(_forbid_redirect)

        session = aiohttp.ClientSession(
            connector=connector,
            trace_configs=[trace_config],
            timeout=aiohttp.ClientTimeout(
                total=None,
                sock_connect=self._connect_timeout,
            ),
        )
        self._session = session
        ws: aiohttp.ClientWebSocketResponse | None = None
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(
                    self._ws_url,
                    headers=self._headers or None,
                    heartbeat=20.0,
                    max_msg_size=self._max_msg_size,
                    autoping=True,
                ),
                timeout=self._connect_timeout,
            )
            self._ws = ws
        except BaseException as exc:
            self._connect_error = exc
            self._closed = True
            self._ready.set()
            try:
                await asyncio.wait_for(session.close(), timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
            self._session = None
            return

        self._ready.set()
        try:
            async for ws_msg in ws:
                if self._closed:
                    break
                if ws_msg.type == aiohttp.WSMsgType.TEXT:
                    raw_text = ws_msg.data
                    if not raw_text:
                        continue
                    try:
                        msg = json.loads(raw_text)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    self._dispatch(msg)
                elif ws_msg.type == aiohttp.WSMsgType.BINARY:
                    try:
                        msg = json.loads(ws_msg.data.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if not isinstance(msg, dict):
                        continue
                    self._dispatch(msg)
                elif ws_msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "CDP WebSocket read loop ended (%s): %s",
                self._safe_url,
                type(exc).__name__,
            )
        finally:
            self._wake_all_closed()
            self._ws = None
            try:
                if not ws.closed:
                    await asyncio.wait_for(ws.close(), timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(session.close(), timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
            self._session = None

    def _wake_all_closed(self) -> None:
        with self._state_lock:
            self._closed = True
            pending = list(self._pending.values())
            self._pending.clear()
            async_pending = list(self._async_pending.values())
            self._async_pending.clear()
        for ev, box in pending:
            box["transport_error"] = ConnectionError("CDP WebSocket closed")
            ev.set()
        for loop, fut, _method in async_pending:

            def _fail(f: asyncio.Future[dict[str, Any]] = fut) -> None:
                if not f.done():
                    f.set_exception(ConnectionError("CDP WebSocket closed"))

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
                logger.warning("CDP WebSocket listener error: %s", exc)

    async def _send_text(self, text: str) -> None:
        lock = self._send_lock
        if lock is None:
            self._wake_all_closed()
            return
        async with lock:
            ws = self._ws
            if self._closed or ws is None or ws.closed:
                self._wake_all_closed()
                return
            try:
                await ws.send_str(text)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "CDP WebSocket send failed (%s): %s",
                    self._safe_url,
                    type(exc).__name__,
                )
                self._wake_all_closed()

    def _schedule_send(self, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, separators=(",", ":"))
        with self._state_lock:
            if self._closed:
                raise ConnectionError("CDP WebSocket closed")
            loop = self._loop
        if loop is None or loop.is_closed():
            raise ConnectionError("CDP WebSocket closed")
        if threading.current_thread() is self._thread:
            loop.create_task(self._send_text(text))
            return
        try:
            asyncio.run_coroutine_threadsafe(self._send_text(text), loop)
        except RuntimeError:
            raise ConnectionError("CDP WebSocket closed") from None

    def send_raw(self, payload: dict[str, Any]) -> None:
        self._schedule_send(payload)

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
                raise ConnectionError("CDP WebSocket closed")
            cid = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._pending[cid] = (ev, box)

        payload: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._schedule_send(payload)
        except Exception:
            with self._state_lock:
                self._pending.pop(cid, None)
            raise

        if not ev.wait(timeout=timeout):
            with self._state_lock:
                self._pending.pop(cid, None)
            raise TimeoutError(
                f"CDP WebSocket call {method} timed out after {timeout}s"
            )

        if "transport_error" in box:
            raise box["transport_error"]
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
        """Synchronously enqueue a CDP WebSocket frame in FIFO order, returning an asyncio.Future."""
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._state_lock:
            if self._closed:
                raise ConnectionError("CDP WebSocket closed")
            cid = self._next_id
            self._next_id += 1
            self._async_pending[cid] = (loop, fut, method)

        payload: dict[str, Any] = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._schedule_send(payload)
        except Exception:
            with self._state_lock:
                self._async_pending.pop(cid, None)
            raise
        return cid, fut

    def cancel_async_call(self, cid: int) -> None:
        with self._state_lock:
            self._async_pending.pop(cid, None)

    def _cancel_main_task(self) -> None:
        task = self._main_task
        if task is not None and not task.done():
            task.cancel()

    async def _shutdown_on_loop(self) -> None:
        ws = self._ws
        if ws is not None and not ws.closed:
            try:
                await asyncio.wait_for(ws.close(), timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
        self._cancel_main_task()

    def close(self) -> None:
        self._wake_all_closed()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            if threading.current_thread() is self._thread:
                loop.create_task(self._shutdown_on_loop())
            else:
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        self._shutdown_on_loop(), loop
                    )
                    fut.result(timeout=2.0)
                except Exception:  # noqa: BLE001
                    try:
                        loop.call_soon_threadsafe(self._cancel_main_task)
                    except RuntimeError:
                        pass
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)
        self._wake_all_closed()
