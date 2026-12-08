"""Shared thread-safe progress reporting and keepalive helpers for long blocking harness calls."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from typing import Any, TypeVar

T = TypeVar("T")
ProgressReporter = Callable[[str], None]

_PROGRESS_REPORTER: contextvars.ContextVar[ProgressReporter | None] = contextvars.ContextVar(
    "alk_progress_reporter", default=None
)
_PROGRESS_BRIDGE_FACTORY: contextvars.ContextVar[Callable[[], AsyncProgressBridge] | None] = (
    contextvars.ContextVar("alk_progress_bridge_factory", default=None)
)


def current_progress_reporter() -> ProgressReporter | None:
    """Return the active synchronous progress reporter in the current context, if any."""
    return _PROGRESS_REPORTER.get()


def current_progress_bridge_factory() -> Callable[[], AsyncProgressBridge] | None:
    """Return the active async progress bridge factory in the current context, if any."""
    return _PROGRESS_BRIDGE_FACTORY.get()


def report_progress(message: str, on_progress: ProgressReporter | None = None) -> None:
    """Forward a progress update to the explicit or context-bound reporter without raising."""
    reporter = on_progress or _PROGRESS_REPORTER.get()
    if reporter is None:
        return
    try:
        reporter(message)
    except Exception:  # noqa: BLE001 - progress updates must never break callers
        pass


@contextmanager
def progress_scope(reporter: ProgressReporter | None) -> Iterator[None]:
    """Bind a synchronous progress reporter for the duration of the block."""
    token = _PROGRESS_REPORTER.set(reporter)
    try:
        yield
    finally:
        _PROGRESS_REPORTER.reset(token)


@contextmanager
def progress_bridge_factory_scope(
    factory: Callable[[], AsyncProgressBridge] | None,
) -> Iterator[None]:
    """Bind an async progress bridge factory for the duration of the block."""
    token = _PROGRESS_BRIDGE_FACTORY.set(factory)
    try:
        yield
    finally:
        _PROGRESS_BRIDGE_FACTORY.reset(token)


class AsyncProgressBridge:
    """Thread-safe bridge from synchronous progress callbacks to an async event emitter.

    Must be constructed inside a running event loop unless an explicit ``loop`` is provided.
    """

    def __init__(
        self,
        emit: Callable[[str], Awaitable[Any]],
        *,
        on_timestamp: Callable[[float], None] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._emit = emit
        self._on_timestamp = on_timestamp
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                raise RuntimeError(
                    "AsyncProgressBridge requires a running event loop or an explicit loop argument"
                ) from exc
        self._loop = loop
        self._pending: list[Future[Any]] = []
        self._lock = threading.Lock()

    def report(self, message: str) -> None:
        """Record progress timestamp and schedule async emission on the captured event loop."""
        if self._on_timestamp is not None:
            self._on_timestamp(time.monotonic())
        try:
            future = asyncio.run_coroutine_threadsafe(self._emit(message), self._loop)
        except Exception:  # noqa: BLE001 - a closed loop or emit error must not fail callers
            return
        with self._lock:
            self._pending.append(future)

    async def drain(self) -> None:
        """Await all scheduled progress emissions, ignoring individual emit failures."""
        with self._lock:
            futures = list(self._pending)
            self._pending.clear()
        if futures:
            await asyncio.gather(
                *(asyncio.wrap_future(future) for future in futures),
                return_exceptions=True,
            )


@asynccontextmanager
async def active_progress(
    *,
    on_progress: ProgressReporter | None = None,
    bridge: AsyncProgressBridge | None = None,
    progress_factory: Callable[[], AsyncProgressBridge] | None = None,
) -> AsyncIterator[ProgressReporter | None]:
    """Resolve an active progress reporter, binding a temporary bridge and draining it on exit."""
    active_bridge = bridge
    if on_progress is not None:
        reporter: ProgressReporter | None = on_progress
    elif active_bridge is not None:
        reporter = active_bridge.report
    elif (existing := _PROGRESS_REPORTER.get()) is not None:
        reporter = existing
    elif (factory := progress_factory or _PROGRESS_BRIDGE_FACTORY.get()) is not None:
        active_bridge = factory()
        reporter = active_bridge.report
    else:
        reporter = None

    with progress_scope(reporter):
        try:
            yield reporter
        finally:
            if active_bridge is not None:
                await active_bridge.drain()


async def run_blocking_with_progress(
    func: Callable[..., T],
    /,
    *args: Any,
    max_duration_seconds: float,
    on_progress: ProgressReporter | None = None,
    bridge: AsyncProgressBridge | None = None,
    progress_factory: Callable[[], AsyncProgressBridge] | None = None,
    keepalive_message: str | None = None,
    keepalive_interval: float = 30.0,
    **kwargs: Any,
) -> T:
    """Run a blocking callable in a worker thread with context progress, keepalives, and a max budget."""
    if max_duration_seconds <= 0:
        raise ValueError(f"max_duration_seconds must be positive, got {max_duration_seconds}")

    async with active_progress(
        on_progress=on_progress,
        bridge=bridge,
        progress_factory=progress_factory,
    ) as reporter:
        expired = threading.Event()

        def _scoped_reporter(message: str) -> None:
            if not expired.is_set() and reporter is not None:
                reporter(message)

        active_reporter = _scoped_reporter if reporter is not None else None

        def _run() -> T:
            with progress_scope(active_reporter):
                return func(*args, **kwargs)

        task = asyncio.create_task(asyncio.to_thread(_run))
        deadline = time.monotonic() + max_duration_seconds
        has_keepalive = bool(keepalive_message and active_reporter is not None and keepalive_interval > 0)
        while not task.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                expired.set()
                task.cancel()
                label = keepalive_message or getattr(func, "__name__", "blocking call")
                raise TimeoutError(
                    f"{label} exceeded its {max_duration_seconds:.1f}s budget"
                )
            wait_for = min(keepalive_interval, remaining) if has_keepalive else remaining
            await asyncio.wait({task}, timeout=wait_for)
            if not task.done() and has_keepalive and time.monotonic() < deadline:
                report_progress(keepalive_message, on_progress=active_reporter)
        return await task
