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

    def __init__(self, progress: Callable[[], object] | None = None) -> None:
        self.calls: dict[str, str] = {}
        self.failures: Counter[tuple[str, str]] = Counter()
        self.progress = progress
        self.last_progress: object = None

    def observe(self, event: Event) -> str:
        call_id = str(event.detail.get("call_id") or "")
        if event.kind == "tool":
            self.calls[call_id] = event.tool
        elif event.kind == "result":
            tool = self.calls.pop(call_id, "")
            if not tool:
                return ""
            if not event.detail.get("is_error"):
                if (
                    self.progress is None
                    and tool.rsplit("__", 1)[-1] not in self.READ_ONLY
                ):
                    self.failures.clear()
                return ""
            if self.progress is not None:
                current = self.progress()
                if current is not None:
                    if current != self.last_progress:
                        self.failures.clear()
                    self.last_progress = current
            key = (tool, event.text)
            self.failures[key] += 1
            if self.failures[key] >= self.LIMIT:
                return (
                    f"Stopped after {self.LIMIT} repeated failures from {tool} without "
                    f"progress. Last blocker: {event.text}"
                )
        return ""
