"""Shared thread-safe progress reporting and keepalive helpers for long blocking harness calls."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import math
import os
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from typing import Any, TypeVar

T = TypeVar("T")
ProgressReporter = Callable[[str], None]

DEFAULT_SUITE_BUDGET_BASE_SECONDS = 300.0
DEFAULT_SUITE_BUDGET_PER_ITEM_SECONDS = 30.0
DEFAULT_SUITE_BUDGET_MIN_SECONDS = 1800.0
DEFAULT_SUITE_BUDGET_MAX_SECONDS = 3400.0
DEFAULT_SUITE_BUDGET_MARGIN_SECONDS = 200.0
AUTHORING_MAX_DURATION_ENV = "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS"
DEFAULT_STEP_GRACE_SECONDS = 15.0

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


class StepInFlightError(RuntimeError):
    """Raised when a worker thread for a mutating step is still alive."""

    def __init__(self, message: str, *, abandoned: bool = False) -> None:
        super().__init__(message)
        self.abandoned = abandoned


class StepAbandonedError(RuntimeError):
    """Raised when an abandoned worker thread remains stuck past the grace period."""


class StepGuard:
    """Tracks whether a blocking worker thread for a mutating step is still alive."""

    def __init__(
        self,
        label: str = "step",
        *,
        grace_seconds: float = DEFAULT_STEP_GRACE_SECONDS,
    ) -> None:
        self._label = label
        self._grace_seconds = max(0.0, float(grace_seconds))
        self._lock = threading.Lock()
        self._active_done: threading.Event | None = None
        self._abandoned_at: float | None = None

    @property
    def label(self) -> str:
        return self._label

    def is_running(self) -> bool:
        """Return True while a previous worker thread for this step is still running."""
        with self._lock:
            return self._active_done is not None and not self._active_done.is_set()

    def mark_abandoned(self) -> None:
        """Record when the current in-flight worker thread was abandoned on timeout."""
        with self._lock:
            if (
                self._active_done is not None
                and not self._active_done.is_set()
                and self._abandoned_at is None
            ):
                self._abandoned_at = time.monotonic()

    def try_acquire(self) -> threading.Event:
        """Claim this step if idle, or raise StepInFlightError / StepAbandonedError."""
        with self._lock:
            if self._active_done is not None and not self._active_done.is_set():
                if self._abandoned_at is None:
                    raise StepInFlightError(
                        f"Previous {self._label} is still running; wait a moment and try again.",
                        abandoned=False,
                    )
                if time.monotonic() - self._abandoned_at >= self._grace_seconds:
                    raise StepAbandonedError(
                        f"Previous {self._label} is stuck and cannot be stopped; retry the build."
                    )
                raise StepInFlightError(
                    f"Previous {self._label} is still stopping; wait a moment and try again.",
                    abandoned=True,
                )
            self._abandoned_at = None
            done = threading.Event()
            self._active_done = done
            return done


def suite_budget_cap_seconds(
    *,
    fallback: float = DEFAULT_SUITE_BUDGET_MAX_SECONDS,
    min_seconds: float = DEFAULT_SUITE_BUDGET_MIN_SECONDS,
    margin_seconds: float = DEFAULT_SUITE_BUDGET_MARGIN_SECONDS,
) -> float:
    """Derive the whole-suite timeout cap from ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS."""
    raw = os.environ.get(AUTHORING_MAX_DURATION_ENV, "").strip()
    if not raw:
        return fallback
    try:
        authoring_max = float(raw)
    except ValueError:
        return fallback
    if not math.isfinite(authoring_max) or authoring_max <= 0:
        return fallback
    tiny_floor = min(authoring_max, max(60.0, authoring_max - margin_seconds))
    effective_floor = min(min_seconds, tiny_floor)
    return max(effective_floor, authoring_max - margin_seconds)


def suite_budget_seconds(
    item_count: int,
    *,
    base_seconds: float = DEFAULT_SUITE_BUDGET_BASE_SECONDS,
    per_item_seconds: float = DEFAULT_SUITE_BUDGET_PER_ITEM_SECONDS,
    min_seconds: float = DEFAULT_SUITE_BUDGET_MIN_SECONDS,
    max_seconds: float | None = None,
) -> float:
    """Scale a whole-suite timeout budget with scenario count, capped below stage/platform limits."""
    count = max(0, int(item_count))
    cap = suite_budget_cap_seconds(min_seconds=min_seconds) if max_seconds is None else max_seconds
    floor = min(min_seconds, cap)
    scaled = base_seconds + count * per_item_seconds
    return min(cap, max(floor, scaled))


def tool_error_result(message: str) -> dict[str, Any]:
    """Build a standard MCP/ADK tool error payload."""
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def format_timeout_error(
    exc: TimeoutError | StepInFlightError,
    *,
    action: str,
    hint: str = "",
) -> dict[str, Any]:
    """Convert a TimeoutError or StepInFlightError into an actionable tool error payload."""
    if isinstance(exc, StepInFlightError):
        return tool_error_result(str(exc))
    detail = f"{action} timed out ({exc})."
    if hint:
        detail = f"{detail} {hint}"
    return tool_error_result(detail)


def with_tool_timeout(
    action: str,
    *,
    hint: str = "",
) -> Callable[
    [Callable[..., Coroutine[Any, Any, dict[str, Any]]]],
    Callable[..., Coroutine[Any, Any, dict[str, Any]]],
]:
    """Wrap an async tool handler so TimeoutError and StepInFlightError return tool errors."""

    def decorator(
        fn: Callable[..., Coroutine[Any, Any, dict[str, Any]]],
    ) -> Callable[..., Coroutine[Any, Any, dict[str, Any]]]:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            try:
                return await fn(*args, **kwargs)
            except (TimeoutError, StepInFlightError) as exc:
                return format_timeout_error(exc, action=action, hint=hint)

        return wrapper

    return decorator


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
    guard: StepGuard | None = None,
    **kwargs: Any,
) -> T:
    """Run a blocking callable in a worker thread with context progress, keepalives, and a max budget.

    Uses the default executor pool (``min(32, (os.cpu_count() or 1) + 4)`` workers); each
    abandoned thread occupies one pool worker until its blocking call returns.
    """
    if max_duration_seconds <= 0:
        raise ValueError(f"max_duration_seconds must be positive, got {max_duration_seconds}")

    done_event = guard.try_acquire() if guard is not None else None
    started = threading.Event()
    task: asyncio.Future[T] | None = None
    try:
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
                started.set()
                try:
                    with progress_scope(active_reporter):
                        return func(*args, **kwargs)
                finally:
                    if done_event is not None:
                        done_event.set()

            loop = asyncio.get_running_loop()
            ctx = contextvars.copy_context()
            task = loop.run_in_executor(None, ctx.run, functools.partial(_run))
            deadline = time.monotonic() + max_duration_seconds
            has_keepalive = bool(keepalive_message and active_reporter is not None and keepalive_interval > 0)
            try:
                while not task.done():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        expired.set()
                        if task.cancel() and not started.is_set() and done_event is not None:
                            done_event.set()
                        elif guard is not None:
                            guard.mark_abandoned()
                        label = keepalive_message or getattr(func, "__name__", "blocking call")
                        raise TimeoutError(
                            f"{label} exceeded its {max_duration_seconds:.1f}s budget"
                        )
                    wait_for = min(keepalive_interval, remaining) if has_keepalive else remaining
                    await asyncio.wait({task}, timeout=wait_for)
                    if not task.done() and has_keepalive and time.monotonic() < deadline:
                        report_progress(keepalive_message, on_progress=active_reporter)
                return await task
            except asyncio.CancelledError:
                expired.set()
                if not started.is_set() and task.cancel() and done_event is not None:
                    done_event.set()
                elif guard is not None and not task.done():
                    def _mark_abandoned_if_alive() -> None:
                        if not task.done():
                            guard.mark_abandoned()

                    handle = loop.call_later(
                        max(0.0, deadline - time.monotonic()),
                        _mark_abandoned_if_alive,
                    )
                    task.add_done_callback(lambda _f: handle.cancel())
                raise
    except BaseException:
        if done_event is not None and task is None:
            done_event.set()
        raise
