"""Bound repeated validation failures within a model turn, independently of its SDK."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import Event


class ValidationStall:
    """Reads cannot reset a repeated failed operation; successful work can."""

    LIMIT = 6
    READ_ONLY = frozenset({"Read", "Glob", "Grep"})
    DEFAULT_WRITER = "default"

    def __init__(self, progress: Callable[[], object] | None = None) -> None:
        self.calls: dict[str, tuple[str, str]] = {}
        self.failures: dict[tuple[str, str], Counter[str]] = {}
        self.progress = progress
        self.last_progress: object = None

    def _reset(self) -> None:
        self.failures.clear()

    def _sync_progress(self) -> None:
        if self.progress is None:
            return
        current = self.progress()
        if current is None:
            return
        if self.last_progress is not None and current != self.last_progress:
            self._reset()
        self.last_progress = current

    def _writer(self, event: Event) -> str:
        return str(
            event.detail.get("writer_id")
            or event.detail.get("caller_id")
            or event.detail.get("by")
            or self.DEFAULT_WRITER
        )

    def observe(self, event: Event) -> str:
        call_id = str(event.detail.get("call_id") or "")
        if event.kind == "tool":
            writer = self._writer(event)
            self.calls[call_id] = (event.tool, writer)
        elif event.kind == "result":
            entry = self.calls.pop(call_id, None)
            if entry is None:
                return ""
            tool, writer = entry
            if not tool:
                return ""
            if not event.detail.get("is_error"):
                if self.progress is not None:
                    self._sync_progress()
                elif tool.rsplit("__", 1)[-1] not in self.READ_ONLY:
                    self._reset()
                return ""
            if self.progress is not None:
                self._sync_progress()
            counts = self.failures.setdefault((tool, event.text), Counter())
            counts[writer] += 1
            total = sum(counts.values())
            if (
                max(counts.values()) >= 2 * self.LIMIT
                or total >= self.LIMIT * len(counts)
            ):
                return (
                    f"Stopped after {total} repeated failures from {tool} without "
                    f"progress. Last blocker: {event.text}"
                )
        return ""
