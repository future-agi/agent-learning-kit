"""Bound repeated validation failures within a model turn, independently of its SDK."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import Event


def _is_missing_file_read(tool: str, text: str) -> bool:
    if tool != "Read":
        return False
    lower = text.lower()
    return "file does not exist" in lower or "is not a file that exists" in lower


class ValidationStall:
    """Reads cannot reset a repeated failed operation; successful work can."""

    LIMIT = 6
    # Distinct missing-file Read probes without progress still terminate, while allowing
    # legitimate multi-file exploration when Claude Code's error omits the filename.
    MISSING_READ_LIMIT = 18
    READ_ONLY = frozenset({"Read", "Glob", "Grep"})

    def __init__(self, progress: Callable[[], object] | None = None) -> None:
        self.calls: dict[str, tuple[str, str]] = {}
        self.failures: Counter[tuple[str, str]] = Counter()
        self.missing_reads = 0
        self.progress = progress
        self.last_progress: object = None

    def _reset_failures(self) -> None:
        self.failures.clear()
        self.missing_reads = 0

    def observe(self, event: Event) -> str:
        call_id = str(event.detail.get("call_id") or "")
        if event.kind == "tool":
            arguments = event.detail.get("arguments")
            full_path = (
                str(arguments.get("file_path") or arguments.get("path") or "")
                if isinstance(arguments, Mapping)
                else ""
            ) or str(event.detail.get("target") or "")
            self.calls[call_id] = (event.tool, full_path)
        elif event.kind == "result":
            called = self.calls.pop(call_id, None)
            if not called or not called[0]:
                return ""
            tool, full_path = called
            if not event.detail.get("is_error"):
                if (
                    self.progress is None
                    and tool.rsplit("__", 1)[-1] not in self.READ_ONLY
                ):
                    self._reset_failures()
                return ""
            if self.progress is not None:
                current = self.progress()
                if current is not None:
                    if current != self.last_progress:
                        self._reset_failures()
                    self.last_progress = current
            if _is_missing_file_read(tool, event.text) and full_path:
                key = (tool, f"{full_path}\n{event.text}")
                self.failures[key] += 1
                self.missing_reads += 1
                if self.failures[key] >= self.LIMIT:
                    return (
                        f"Stopped after {self.LIMIT} repeated failures from {tool} without "
                        f"progress. Last blocker: {event.text}"
                    )
                if self.missing_reads >= self.MISSING_READ_LIMIT:
                    return (
                        f"Stopped after {self.MISSING_READ_LIMIT} missing-file failures from "
                        f"{tool} without progress. Last blocker: {event.text}"
                    )
                return ""
            key = (tool, event.text)
            self.failures[key] += 1
            if self.failures[key] >= self.LIMIT:
                return (
                    f"Stopped after {self.LIMIT} repeated failures from {tool} without "
                    f"progress. Last blocker: {event.text}"
                )
        return ""
