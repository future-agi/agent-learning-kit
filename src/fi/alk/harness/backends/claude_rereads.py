"""Interval-based Read deduplication and escalating circuit breaker for Claude Code sessions.

Tracks verified delivered line spans per ``(agent_id, canonical_path)`` together with a 5-tuple
``os.stat`` fingerprint. Fresh files, files modified on disk, sequential pagination, and reads
with sufficient new coverage are never refused. Redundant overlapping reads increment a per-agent
streak (at most once per model reply when reply ids are known) and stop the main agent after
``REREADS_BEFORE_STOP`` denials without a new file or non-read tool call in between.
"""

from __future__ import annotations

from collections.abc import Callable
import dataclasses
import os
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

REREAD_COVERED = 0.8
REREADS_BEFORE_ESCALATE = 3
REREADS_BEFORE_STOP = 10
DEFAULT_READ_LIMIT = 2000  # Claude Code's built-in default Read line limit
READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob"})

StatFingerprint = tuple[int, int, int, int, int]
CallLookup = Callable[[str | None], int | None]


@dataclasses.dataclass
class _SeenRead:
    stat: StatFingerprint
    total: int
    spans: list[tuple[int, int]]


@dataclasses.dataclass
class Rereads:
    seen: dict[tuple[str, str], _SeenRead] = dataclasses.field(default_factory=dict)
    streak: dict[str, int] = dataclasses.field(default_factory=dict)
    last_denied_call: dict[str, int] = dataclasses.field(default_factory=dict)
    pending: dict[str, tuple[str, StatFingerprint]] = dataclasses.field(default_factory=dict)
    stopped_agents: set[str] = dataclasses.field(default_factory=set)
    stopped: str = ""

    def on_user_turn(self) -> None:
        self.last_denied_call.clear()
        self.stopped_agents.clear()
        if self.stopped:
            # Nudging after a read-loop stop keeps the streak so a repeat stops on call 1.
            self.stopped = ""
        else:
            # Normal new user turn starts with a fresh streak.
            self.streak.clear()


def _read_stat(path: str) -> StatFingerprint | None:
    try:
        stat_result = os.stat(path)
    except OSError:
        return None
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        stat_result.st_mtime_ns,
        stat_result.st_ctime_ns,
    )


def _read_path(payload: dict[str, Any]) -> str | None:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    raw = tool_input.get("file_path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    cwd = payload.get("cwd")
    candidate = (
        raw
        if os.path.isabs(raw) or not isinstance(cwd, str) or not cwd
        else os.path.join(cwd, raw)
    )
    try:
        return os.path.realpath(candidate)
    except OSError:
        return None


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def covered_lines(spans: list[tuple[int, int]], start: int, end: int) -> int:
    total = 0
    for lo, hi in spans:
        if hi < start:
            continue
        if lo > end:
            break
        total += min(hi, end) - max(lo, start) + 1
    return total


def merged_spans(spans: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    ordered = sorted([*spans, (start, end)])
    merged: list[tuple[int, int]] = []
    for lo, hi in ordered:
        if not merged or lo > merged[-1][1] + 1:
            merged.append((lo, hi))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
    return merged


def uncovered_gaps(spans: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    gaps: list[tuple[int, int]] = []
    cursor = start
    for lo, hi in spans:
        if hi < cursor:
            continue
        if lo > end:
            break
        if lo > cursor:
            gaps.append((cursor, lo - 1))
        cursor = max(cursor, hi + 1)
        if cursor > end:
            break
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def format_spans(spans: list[tuple[int, int]]) -> str:
    return ", ".join(f"{lo}" if lo == hi else f"{lo}-{hi}" for lo, hi in spans)


def _requested_range(tool_input: dict[str, Any], total: int) -> tuple[int, int, bool] | None:
    """Resolve ``(start, end, past_eof)`` from Read inputs, or ``None`` if unparseable."""
    raw_offset = tool_input.get("offset")
    raw_limit = tool_input.get("limit")
    if raw_offset is None:
        start = 1
    elif _is_plain_int(raw_offset):
        start = max(1, raw_offset)
    else:
        return None

    if start > total:
        return (start, start, True)
    if raw_limit is None:
        end = min(total, start + DEFAULT_READ_LIMIT - 1)
    elif _is_plain_int(raw_limit) and raw_limit > 0:
        end = min(start + raw_limit - 1, total)
    else:
        return None
    if end < start:
        return None
    return (start, end, False)


def _parse_read_response(response: Any) -> tuple[int, int, int] | None:
    """Extract ``(span_start, span_end, total_lines)`` from a verified structured Read reply."""
    if not isinstance(response, dict) or response.get("is_error"):
        return None
    if response.get("type") != "text" or not isinstance(response.get("file"), dict):
        return None
    file_info = response["file"]
    start_line = file_info.get("startLine")
    line_count = file_info.get("numLines")
    total_lines = file_info.get("totalLines")
    if not (
        _is_plain_int(start_line)
        and _is_plain_int(line_count)
        and _is_plain_int(total_lines)
        and start_line >= 1
        and line_count > 0
        and total_lines >= 0
    ):
        return None
    return (start_line, start_line + line_count - 1, total_lines)


def _deny_reread(
    rereads: Rereads,
    *,
    agent: str,
    path: str,
    entry: _SeenRead,
    start: int,
    end: int,
    past_eof: bool,
    call_number: int | None,
) -> dict[str, Any]:
    # Parallel redundant Reads emitted in one model reply are all denied, but count at most once
    # toward the stop threshold so a single burst of parallel Reads cannot end the session.
    if call_number is not None and rereads.last_denied_call.get(agent) == call_number:
        count = max(1, rereads.streak.get(agent, 0))
    else:
        count = rereads.streak.get(agent, 0) + 1
        rereads.streak[agent] = count
        if call_number is not None:
            rereads.last_denied_call[agent] = call_number

    if past_eof:
        reason = (
            f"File {path} only has {entry.total} lines (requested offset {start}), "
            "and the file has not changed since your earlier Read. Do not Read past end of file. "
            "Go on to your next step."
        )
        last_range = f"offset {start} past EOF ({entry.total} lines)"
    else:
        gaps = uncovered_gaps(entry.spans, start, end)
        gap_hint = (
            f" Only lines {format_spans(gaps)} are new — Read just those if you need them."
            if gaps
            else ""
        )
        reason = (
            f"Lines {start}-{end} of {path} are already in your context from an earlier Read, "
            f"and the file has not changed since. Use that result; do not Read these lines again."
            f"{gap_hint} Go on to your next step."
        )
        last_range = f"lines {start}-{end}"

    if agent:
        # Sub-agent denials never trip the parent session's stop flag (`continue_=False` stops
        # the whole parent session). Once a sub-agent reaches REREADS_BEFORE_STOP consecutive
        # redundant reads, lock out further Read/Grep/Glob calls for that sub-agent while still
        # allowing submission tools so it can finish and report back to the parent.
        if count >= REREADS_BEFORE_STOP:
            rereads.stopped_agents.add(agent)
            reason += (
                f" Re-read {count}: read/search tools are now disabled for this sub-agent; "
                "stop re-reading, submit your work if ready, and report your findings to the parent."
            )
        else:
            reason += (
                f" Re-read {count}: stop re-reading and report your findings to the parent."
            )
    else:
        reason += (
            f" Re-read {count}/{REREADS_BEFORE_STOP}: "
            f"at {REREADS_BEFORE_STOP} this session is stopped."
        )
        if REREADS_BEFORE_ESCALATE <= count < REREADS_BEFORE_STOP:
            reason += (
                " Stop re-reading files you already have in context "
                "and call your submission tool now."
            )

    result: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    if not agent and count >= REREADS_BEFORE_STOP:
        stop_reason = (
            f"stopped after {count} redundant re-reads of lines already in context "
            f"(last: {path} {last_range}) with no new file or non-read tool call between"
        )
        rereads.stopped = stop_reason
        result["continue_"] = False
        result["stopReason"] = stop_reason
    return result


def guard_rereads(
    options: ClaudeAgentOptions,
    *,
    call_of: CallLookup | None = None,
) -> Rereads | None:
    """Attach PreToolUse/PostToolUse/PreCompact hooks that stop redundant Read loops.

    Tracks delivered line ranges per (agent, canonical file path) and stat fingerprint.
    Fresh reads, sequential pagination, distinct files, and reads after a file change or
    compaction are never refused.
    """
    from claude_agent_sdk.types import HookMatcher

    tools = getattr(options, "tools", None)
    if not tools or "Read" not in tools:
        return None
    rereads = Rereads()

    async def before(
        payload: dict[str, Any], tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        agent = str(payload.get("agent_id") or "")
        name = str(payload.get("tool_name") or "")
        if agent and agent in rereads.stopped_agents and name in READ_ONLY_TOOLS:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"{name} is disabled for this sub-agent after {REREADS_BEFORE_STOP} "
                        "redundant re-reads. Stop reading/searching, submit your work if ready, "
                        "and report your findings to the parent."
                    ),
                }
            }
        if name != "Read":
            return {}
        path = _read_path(payload)
        stat = _read_stat(path) if path else None
        if not path or stat is None:
            return {}
        key_id = str(tool_use_id or payload.get("tool_use_id") or "")
        if key_id:
            # Entries denied by a later PreToolUse hook (e.g. budget guard) remain until
            # compaction or session end, bounded by total Read calls in the session.
            rereads.pending[key_id] = (path, stat)

        entry = rereads.seen.get((agent, path))
        if entry is None or entry.stat != stat:
            # Drop stale coverage, but wait for PostToolUse to reset the streak so a Read
            # denied by the permission/secret gate or budget guard cannot clear the counter.
            rereads.seen.pop((agent, path), None)
            return {}

        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return {}
        requested = _requested_range(tool_input, entry.total)
        if requested is None:
            # Fail open without resetting streak on unparseable arguments.
            return {}

        start, end, past_eof = requested
        if not past_eof:
            asked = end - start + 1
            if covered_lines(entry.spans, start, end) < REREAD_COVERED * asked:
                # Allow low-overlap reads of an already-seen file without resetting the streak so
                # sliding-window and gap-chasing loops still trip the circuit breaker.
                return {}

        if key_id:
            rereads.pending.pop(key_id, None)
        call_number = call_of(key_id) if call_of is not None and key_id else None
        return _deny_reread(
            rereads,
            agent=agent,
            path=path,
            entry=entry,
            start=start,
            end=end,
            past_eof=past_eof,
            call_number=call_number,
        )

    async def after(
        payload: dict[str, Any], tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        agent = str(payload.get("agent_id") or "")
        name = str(payload.get("tool_name") or "")
        if name not in READ_ONLY_TOOLS:
            # Reset only the streak; the stat fingerprint already invalidates modified files,
            # while keeping seen prevents interleaved non-read tools from bypassing dedup.
            rereads.streak[agent] = 0
            rereads.last_denied_call.pop(agent, None)
            return {}
        if name != "Read":
            return {}

        key_id = str(tool_use_id or payload.get("tool_use_id") or "")
        pending = rereads.pending.pop(key_id, None) if key_id else None
        if pending is None:
            return {}
        path, pre_stat = pending
        post_stat = _read_stat(path)
        if post_stat is None or post_stat != pre_stat:
            rereads.seen.pop((agent, path), None)
            return {}

        parsed = _parse_read_response(payload.get("tool_response"))
        if parsed is None:
            return {}
        span_start, span_end, total = parsed

        existing = rereads.seen.get((agent, path))
        if existing is None or existing.stat != pre_stat:
            rereads.seen[(agent, path)] = _SeenRead(
                stat=pre_stat,
                total=total,
                spans=[(span_start, span_end)],
            )
            # Only a completed, verified read of a new or modified file resets the streak.
            rereads.streak[agent] = 0
            rereads.last_denied_call.pop(agent, None)
        else:
            existing.spans = merged_spans(existing.spans, span_start, span_end)
            existing.total = total
        return {}

    async def on_compact(
        _payload: dict[str, Any], _tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        # Compaction summarizes earlier file contents out of context, so cached ranges are stale.
        rereads.seen.clear()
        rereads.streak.clear()
        rereads.last_denied_call.clear()
        rereads.pending.clear()
        rereads.stopped_agents.clear()
        return {}

    hooks = dict(options.hooks or {})
    hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), HookMatcher(hooks=[before])]
    hooks["PostToolUse"] = [*hooks.get("PostToolUse", []), HookMatcher(hooks=[after])]
    hooks["PreCompact"] = [*hooks.get("PreCompact", []), HookMatcher(hooks=[on_compact])]
    options.hooks = hooks
    return rereads
