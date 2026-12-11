"""Per-provider pause gate for retryable 429/503 throttling."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from fi.simulate.runtime.failures import MAX_PROVIDER_RETRY_AFTER_SECONDS

logger = logging.getLogger(__name__)

ThrottleStatusCode = Literal[429, 503]
PausedCallback = Callable[[str, ThrottleStatusCode, int, int], Awaitable[None]]
ResumedCallback = Callable[[str], Awaitable[None]]
SleepCallback = Callable[[float], Awaitable[None]]


@dataclass
class _ProviderPauseState:
    provider: str
    status_code: ThrottleStatusCode
    retry_after_s: int
    until: float
    clear_event: asyncio.Event
    timer_task: asyncio.Task[None] | None = None


class ProviderPauseGate:
    """Pauses new call dispatch per provider until Retry-After expires or stop interrupts it."""

    def __init__(
        self,
        *,
        on_paused: PausedCallback,
        on_resumed: ResumedCallback,
        should_stop: Callable[[], bool],
        fatal_errors: tuple[type[BaseException], ...] = (),
        on_fatal: Callable[[BaseException], None] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
        sleep: SleepCallback | None = None,
        cancel_poll_seconds: float = 0.5,
    ) -> None:
        self._on_paused = on_paused
        self._on_resumed = on_resumed
        self._should_stop = should_stop
        self._fatal_errors = fatal_errors
        self._on_fatal = on_fatal
        self._clock = monotonic_clock or time.monotonic
        self._sleep = sleep
        self._cancel_poll_seconds = max(0.01, float(cancel_poll_seconds))
        self._states: dict[str, _ProviderPauseState] = {}
        self._transition_lock = asyncio.Lock()
        self._abort_event = asyncio.Event()
        self._closed = False

    def is_paused(self, provider: str | None = None) -> bool:
        if self._closed or self._abort_event.is_set() or self._should_stop():
            return False
        if provider is not None:
            state = self._states.get(provider)
            return state is not None and not state.clear_event.is_set()
        return any(not state.clear_event.is_set() for state in self._states.values())

    def abort(self) -> None:
        """Wake every paused waiter and active timer immediately on Stop/fence/abort."""
        self._abort_event.set()
        for state in list(self._states.values()):
            state.clear_event.set()

    async def close(self) -> None:
        """Cancel any active pause timers and unblock all waiters cleanly."""
        self._closed = True
        self.abort()
        tasks = [
            state.timer_task
            for state in list(self._states.values())
            if state.timer_task is not None and not state.timer_task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._states.clear()

    async def trigger_pause(
        self,
        *,
        provider: str,
        status_code: ThrottleStatusCode,
        retry_after_s: int,
        queued: int,
    ) -> None:
        if self._closed or self._abort_event.is_set() or self._should_stop():
            return
        bounded_retry_after = max(
            0, min(int(retry_after_s), MAX_PROVIDER_RETRY_AFTER_SECONDS)
        )
        bounded_queued = max(0, int(queued))
        async with self._transition_lock:
            if self._closed or self._abort_event.is_set() or self._should_stop():
                return
            candidate_until = self._clock() + bounded_retry_after
            existing = self._states.get(provider)
            if existing is not None and not existing.clear_event.is_set():
                if candidate_until > existing.until:
                    existing.until = candidate_until
                    existing.status_code = status_code
                    existing.retry_after_s = bounded_retry_after
                    await self._on_paused(
                        provider, status_code, bounded_retry_after, bounded_queued
                    )
                return

            state = _ProviderPauseState(
                provider=provider,
                status_code=status_code,
                retry_after_s=bounded_retry_after,
                until=candidate_until,
                clear_event=asyncio.Event(),
            )
            self._states[provider] = state
            try:
                await self._on_paused(
                    provider, status_code, bounded_retry_after, bounded_queued
                )
            except BaseException:
                if self._states.get(provider) is state:
                    self._states.pop(provider, None)
                state.clear_event.set()
                raise
            if self._closed or self._abort_event.is_set() or self._should_stop():
                if self._states.get(provider) is state:
                    self._states.pop(provider, None)
                state.clear_event.set()
                return
            state.timer_task = asyncio.create_task(
                self._run_pause_timer(state),
                name=f"alk-provider-pause-{provider}",
            )

    async def wait_if_paused(self, provider: str | None = None) -> bool:
        """Wait until the pause clears; returns False if stopped/aborted while waiting."""
        while True:
            if self._closed or self._abort_event.is_set() or self._should_stop():
                return False
            events = self._active_clear_events(provider)
            if not events:
                return True
            waiters = [asyncio.create_task(event.wait()) for event in events]
            abort_task = asyncio.create_task(self._abort_event.wait())
            try:
                done, _ = await asyncio.wait(
                    (*waiters, abort_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if abort_task in done or self._closed or self._should_stop():
                    return False
            finally:
                for task in (*waiters, abort_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waiters, abort_task, return_exceptions=True)

    def _active_clear_events(self, provider: str | None) -> list[asyncio.Event]:
        if provider is not None:
            state = self._states.get(provider)
            if state is not None and not state.clear_event.is_set():
                return [state.clear_event]
            return []
        return [
            state.clear_event
            for state in self._states.values()
            if not state.clear_event.is_set()
        ]

    async def _run_pause_timer(self, state: _ProviderPauseState) -> None:
        try:
            while True:
                if self._closed or self._abort_event.is_set() or self._should_stop():
                    return
                remaining = state.until - self._clock()
                if remaining > 0:
                    stopped = await self._sleep_until_or_stop(remaining)
                    if stopped:
                        return
                    continue
                async with self._transition_lock:
                    if self._closed or self._abort_event.is_set() or self._should_stop():
                        return
                    if state.until - self._clock() > 0:
                        continue
                    try:
                        await self._on_resumed(state.provider)
                    except self._fatal_errors as exc:
                        if self._on_fatal is not None:
                            self._on_fatal(exc)
                        self.abort()
                        return
                    finally:
                        if self._states.get(state.provider) is state:
                            self._states.pop(state.provider, None)
                        state.clear_event.set()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - timer must never strand waiters
            logger.exception("provider pause timer failed for %s", state.provider)
        finally:
            if self._states.get(state.provider) is state:
                self._states.pop(state.provider, None)
            state.clear_event.set()

    async def _sleep_until_or_stop(self, remaining: float) -> bool:
        if self._closed or self._abort_event.is_set() or self._should_stop():
            return True
        if remaining <= 0:
            return False
        if self._sleep is not None:
            sleep_task = asyncio.create_task(self._sleep(remaining))
            abort_task = asyncio.create_task(self._abort_event.wait())
            try:
                done, _ = await asyncio.wait(
                    (sleep_task, abort_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if abort_task in done or self._closed or self._should_stop():
                    return True
                if sleep_task in done:
                    sleep_task.result()
                return self._closed or self._abort_event.is_set() or self._should_stop()
            finally:
                for task in (sleep_task, abort_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(sleep_task, abort_task, return_exceptions=True)
        step = min(remaining, self._cancel_poll_seconds)
        try:
            await asyncio.wait_for(self._abort_event.wait(), timeout=step)
            return True
        except asyncio.TimeoutError:
            return self._closed or self._should_stop()
