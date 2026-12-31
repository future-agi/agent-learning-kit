"""Run blocking backend calls without making the caller wait for a hung classifier."""

from concurrent.futures import Future
from contextvars import copy_context
from threading import Lock, Thread
from typing import Dict, Hashable


class WorkerCapacityError(RuntimeError):
    pass


class BackendWorkers:
    """Daemon threads for blocking backend calls.

    Python cannot interrupt arbitrary classifier code, so a call the caller
    stopped waiting for keeps running. Only those abandoned calls are bounded,
    separately for each key (one key per backend model): while
    ``max_abandoned`` calls for a key are still running, new calls for that
    key are refused. A slow model can only use up its own capacity; calls for
    other keys are unaffected. Calls that are still being waited for are never
    limited here.
    """

    def __init__(self, max_abandoned: int):
        self._lock = Lock()
        self._abandoned: Dict[Hashable, int] = {}
        self.max_abandoned = max_abandoned

    def submit(self, key: Hashable, fn, *args) -> Future:
        with self._lock:
            if self._abandoned.get(key, 0) >= self.max_abandoned:
                raise WorkerCapacityError("Backend worker capacity exhausted")
        future = Future()
        future.set_running_or_notify_cancel()
        context = copy_context()

        def run():
            try:
                result = context.run(fn, *args)
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)

        # A daemon thread: interpreter shutdown does not wait for a hung call.
        Thread(target=run, name="guardrails-backend", daemon=True).start()
        return future

    def abandon(self, key: Hashable, future: Future) -> None:
        """Count a call for ``key`` that nobody waits for, until it returns."""
        with self._lock:
            self._abandoned[key] = self._abandoned.get(key, 0) + 1

        def release(_future: Future) -> None:
            with self._lock:
                remaining = self._abandoned[key] - 1
                if remaining:
                    self._abandoned[key] = remaining
                else:
                    del self._abandoned[key]

        future.add_done_callback(release)  # Runs at once if already done.
