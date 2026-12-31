"""Tests for Claude Code interval-based Read deduplication and read-loop circuit breaker."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from claude_agent_sdk import AssistantMessage, ResultMessage, ToolResultBlock, ToolUseBlock, UserMessage

from fi.alk.harness.agent_reading import _reminder_due
from fi.alk.harness.backends import CALL_BUDGET_SPENT, READ_LOOP, SessionSpec, StageDone
from fi.alk.harness.backends.claude import ClaudeBackend
from fi.alk.harness.backends.claude_rereads import (
    REREADS_BEFORE_STOP,
    covered_lines,
    format_spans,
    merged_spans,
    uncovered_gaps,
)
from fi.alk.harness.reading_result import (
    AGENT_READING_INCOMPLETE,
    EXIT_REFUSED,
    FAILURE_FILE,
    classify,
    out_of_turns,
)


def _session(
    cwd: Path,
    *,
    builtins: tuple[str, ...] = ("Read", "Grep", "Glob"),
    gated: bool = False,
):
    spec = SessionSpec(
        system_prompt="test",
        cwd=cwd,
        builtins=builtins,
        gated=gated,
        model="vertex_ai/gemini-3.7-flash",
    )
    return ClaudeBackend().create(spec)


def _make_file(path: Path, lines: int) -> Path:
    path.write_text("".join(f"line {i}\n" for i in range(1, lines + 1)), encoding="utf-8")
    return path


def _decision(res: dict[str, Any]) -> str | None:
    return (res.get("hookSpecificOutput") or {}).get("permissionDecision")


def _reason(res: dict[str, Any]) -> str:
    return str((res.get("hookSpecificOutput") or {}).get("permissionDecisionReason") or "")


class _Driver:
    """Runs all registered session hooks in order, matching SDK hook dispatch."""

    def __init__(
        self,
        cwd: Path,
        *,
        builtins: tuple[str, ...] = ("Read", "Grep", "Glob"),
        gated: bool = False,
    ) -> None:
        self.cwd = cwd
        self.session = _session(cwd, builtins=builtins, gated=gated)
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"toolu_{self._seq}"

    def _hooks(self, event: str) -> list[Any]:
        hooks = self.session._options.hooks or {}
        return [fn for matcher in hooks.get(event, []) for fn in matcher.hooks]

    def _run_pre(self, payload: dict[str, Any], tool_use_id: str) -> dict[str, Any]:
        for hook in self._hooks("PreToolUse"):
            res = asyncio.run(hook(payload, tool_use_id, None))
            if _decision(res) == "deny" or res.get("continue_") is False:
                return res
        return {}

    def _run_post(self, payload: dict[str, Any], tool_use_id: str) -> None:
        for hook in self._hooks("PostToolUse"):
            asyncio.run(hook(payload, tool_use_id, None))

    def compact(self) -> None:
        for hook in self._hooks("PreCompact"):
            asyncio.run(hook({}, None, None))

    def _build_read_payload(
        self,
        path: Path | str,
        *,
        tool_use_id: str,
        offset: int | None = None,
        limit: int | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        tool_input: dict[str, Any] = {"file_path": str(path)}
        if offset is not None:
            tool_input["offset"] = offset
        if limit is not None:
            tool_input["limit"] = limit
        payload: dict[str, Any] = {
            "tool_name": "Read",
            "tool_input": tool_input,
            "tool_use_id": tool_use_id,
            "cwd": str(self.cwd),
        }
        if agent is not None:
            payload["agent_id"] = agent
        return payload

    def _default_read_response(
        self, path: Path | str, *, offset: int | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        p = Path(path) if os.path.isabs(str(path)) else self.cwd / str(path)
        all_lines = p.read_text(encoding="utf-8").splitlines()
        start = max(1, offset or 1)
        sliced = (
            all_lines[start - 1 : start - 1 + limit]
            if limit is not None
            else all_lines[start - 1 :]
        )
        return {
            "type": "text",
            "file": {
                "filePath": str(p),
                "content": "\n".join(sliced),
                "startLine": start,
                "numLines": len(sliced),
                "totalLines": len(all_lines),
            },
        }

    def start_read(
        self,
        path: Path | str,
        *,
        offset: int | None = None,
        limit: int | None = None,
        agent: str | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        tool_use_id = self._next_id()
        payload = self._build_read_payload(
            path, tool_use_id=tool_use_id, offset=offset, limit=limit, agent=agent
        )
        pre = self._run_pre(payload, tool_use_id)
        return tool_use_id, payload, pre

    def finish_read(
        self,
        tool_use_id: str,
        payload: dict[str, Any],
        path: Path | str,
        *,
        offset: int | None = None,
        limit: int | None = None,
        response_override: Any = ...,
    ) -> None:
        tool_response = (
            response_override
            if response_override is not ...
            else self._default_read_response(path, offset=offset, limit=limit)
        )
        self._run_post({**payload, "tool_response": tool_response}, tool_use_id)

    def read(
        self,
        path: Path | str,
        *,
        offset: int | None = None,
        limit: int | None = None,
        agent: str | None = None,
        response_override: Any = ...,
        between_pre_and_post: Any = None,
    ) -> dict[str, Any]:
        tool_use_id, payload, pre = self.start_read(
            path, offset=offset, limit=limit, agent=agent
        )
        if _decision(pre) == "deny":
            return pre
        if between_pre_and_post is not None:
            between_pre_and_post()
        self.finish_read(
            tool_use_id,
            payload,
            path,
            offset=offset,
            limit=limit,
            response_override=response_override,
        )
        return pre

    def run_tool(self, tool_name: str, *, agent: str | None = None) -> None:
        tool_use_id = self._next_id()
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "tool_input": {},
            "tool_use_id": tool_use_id,
            "cwd": str(self.cwd),
            "tool_response": {"ok": True},
        }
        if agent is not None:
            payload["agent_id"] = agent
        self._run_pre(payload, tool_use_id)
        self._run_post(payload, tool_use_id)


# --- Pure interval math ---


def test_interval_helpers_cover_merge_and_gap_edges() -> None:
    assert merged_spans([(1, 10), (20, 30)], 11, 19) == [(1, 30)]
    assert merged_spans([(1, 5), (10, 15)], 6, 8) == [(1, 8), (10, 15)]
    assert covered_lines([(1, 5), (10, 15)], 4, 12) == 5
    assert uncovered_gaps([(1, 5), (10, 15)], 1, 20) == [(6, 9), (16, 20)]
    assert uncovered_gaps([(1, 20)], 5, 10) == []
    assert format_spans([(5, 5), (10, 12)]) == "5, 10-12"


# --- Deduplication and circuit breaker behavior ---


def test_exact_repeat_is_refused(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "source-model.json", 300)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=210, limit=10)) is None
    second = d.read(f, offset=210, limit=10)
    assert _decision(second) == "deny"
    assert "210-219" in _reason(second)
    assert "continue_" not in second


def test_sliding_window_over_a_file_read_in_full_stops_the_session(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "pipeline.ts", 200)
    d = _Driver(tmp_path)
    assert _decision(d.read(f)) is None

    for i in range(REREADS_BEFORE_STOP - 1):
        res = d.read(f, offset=160 - i, limit=10)
        assert _decision(res) == "deny"
        assert res.get("continue_") is not False

    tenth = d.read(f, offset=160 - (REREADS_BEFORE_STOP - 1), limit=10)
    assert _decision(tenth) == "deny"
    assert tenth.get("continue_") is False
    assert tenth.get("stopReason")
    assert "no new file or non-read tool call between" in tenth["stopReason"]


def test_fresh_file_one_line_sliding_window_stops_the_session(tmp_path: Path) -> None:
    """Sliding a 10-line window by 1 line on a fresh file must still trip the breaker."""
    f = _make_file(tmp_path / "pipeline.ts", 500)
    d = _Driver(tmp_path)
    stopped_at: int | None = None
    for i in range(1, 134):
        res = d.read(f, offset=i, limit=10)
        if res.get("continue_") is False:
            stopped_at = i
            break
    assert stopped_at is not None
    assert stopped_at <= 20


def test_gap_chasing_sliding_window_cannot_defeat_breaker(tmp_path: Path) -> None:
    """Reading the single uncovered line named in a deny hint must not reset the streak."""
    f = _make_file(tmp_path / "pipeline.ts", 200)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=10)) is None

    stopped = False
    for step in range(REREADS_BEFORE_STOP + 2):
        # Overlapping 10-line window (9/10 covered -> denied).
        res = d.read(f, offset=2 + step, limit=10)
        assert _decision(res) == "deny"
        if res.get("continue_") is False:
            stopped = True
            break
        # Follow the hint and read only the 1 new trailing line.
        assert _decision(d.read(f, offset=11 + step, limit=1)) is None
    assert stopped


def test_partial_overlap_names_only_the_new_lines(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "pipeline.ts", 200)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=160, limit=10)) is None
    # 159-168 overlaps 9 of 10 lines (90% >= 80%); only line 159 is new.
    res = d.read(f, offset=159, limit=10)
    assert _decision(res) == "deny"
    assert "Only lines 159 are new" in _reason(res)


def test_sequential_pagination_is_never_refused(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "big.py", 1000)
    d = _Driver(tmp_path)
    for start in range(1, 1001, 200):
        res = d.read(f, offset=start, limit=200)
        assert _decision(res) is None
    # A single accidental repeat afterwards starts at Re-read 1, not an inflated count.
    repeat = d.read(f, offset=1, limit=200)
    assert _decision(repeat) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(repeat)


def test_forty_distinct_files_are_never_refused(tmp_path: Path) -> None:
    d = _Driver(tmp_path)
    first = _make_file(tmp_path / "resume_00.txt", 30)
    assert _decision(d.read(first)) is None
    assert _decision(d.read(first)) == "deny"
    for i in range(1, 40):
        f = _make_file(tmp_path / f"resume_{i:02d}.txt", 30)
        assert _decision(d.read(f)) is None
    # Reading fresh files cleared the earlier streak.
    again = d.read(first)
    assert _decision(again) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(again)


def test_overlap_below_threshold_is_allowed(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "big.py", 500)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=200)) is None
    # 190..389 overlaps only 11/200 = 5.5% (< 80%).
    assert _decision(d.read(f, offset=190, limit=200)) is None


def test_parallel_reads_in_pre_pre_post_post_order_record_both_spans(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 200)
    d = _Driver(tmp_path)
    id1, payload1, pre1 = d.start_read(f, offset=1, limit=20)
    id2, payload2, pre2 = d.start_read(f, offset=50, limit=20)
    assert _decision(pre1) is None
    assert _decision(pre2) is None

    d.finish_read(id1, payload1, f, offset=1, limit=20)
    d.finish_read(id2, payload2, f, offset=50, limit=20)

    # Both ranges are now cached; the unread middle range is still allowed.
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"
    assert _decision(d.read(f, offset=50, limit=20)) == "deny"
    assert _decision(d.read(f, offset=21, limit=29)) is None


def test_symlinks_and_relative_paths_share_canonical_coverage(tmp_path: Path) -> None:
    real_file = _make_file(tmp_path / "real.py", 100)
    link_file = tmp_path / "alias.py"
    link_file.symlink_to(real_file)

    d = _Driver(tmp_path)
    assert _decision(d.read(real_file, offset=1, limit=30)) is None
    # Reading via relative path or symlink hits the same canonical entry.
    assert _decision(d.read("real.py", offset=1, limit=30)) == "deny"
    assert _decision(d.read(link_file, offset=1, limit=30)) == "deny"
    assert _decision(d.read("alias.py", offset=1, limit=30)) == "deny"


def test_a_file_changed_on_disk_is_read_again(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 50)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"

    # Size change invalidates cached coverage.
    _make_file(f, 60)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"

    # Same-size content edit with bumped mtime also invalidates cached coverage.
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert _decision(d.read(f, offset=1, limit=20)) is None


def test_a_change_during_the_read_records_nothing(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 50)
    d = _Driver(tmp_path)

    def mutate() -> None:
        _make_file(f, 55)

    assert _decision(d.read(f, offset=1, limit=20, between_pre_and_post=mutate)) is None
    # Because the file changed between Pre and Post, nothing was recorded.
    assert _decision(d.read(f, offset=1, limit=20)) is None


def test_non_read_tool_resets_streak_without_dropping_coverage(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    for _ in range(REREADS_BEFORE_STOP - 1):
        assert _decision(d.read(f, offset=1, limit=20)) == "deny"

    # A non-read tool resets the streak, but unchanged lines stay covered so dedup cannot be bypassed.
    d.run_tool("mcp__world__check_world")
    next_deny = d.read(f, offset=1, limit=20)
    assert _decision(next_deny) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(next_deny)
    assert "continue_" not in next_deny


def test_grep_and_glob_do_not_reset_the_streak(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"
    d.run_tool("Grep")
    d.run_tool("Glob")
    third = d.read(f, offset=1, limit=20)
    assert _decision(third) == "deny"
    assert f"Re-read 2/{REREADS_BEFORE_STOP}" in _reason(third)


def test_coverage_is_per_agent(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20, agent="w1")) is None
    assert _decision(d.read(f, offset=1, limit=20, agent="w1")) == "deny"


def test_unknown_shapes_fail_open_without_resetting_streak(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 50)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=10)) is None
    assert _decision(d.read(f, offset=1, limit=10)) == "deny"

    # Missing file and blank path fail open and preserve the existing streak.
    assert _decision(d.read(tmp_path / "missing.py", offset=1, limit=10, response_override={})) is None
    assert _decision(d.read("   ", offset=1, limit=10, response_override={})) is None
    # Next duplicate on the real file continues at Re-read 2.
    second = d.read(f, offset=1, limit=10)
    assert _decision(second) == "deny"
    assert f"Re-read 2/{REREADS_BEFORE_STOP}" in _reason(second)

    # Unstructured or file_unchanged responses on a new file record nothing.
    g = _make_file(tmp_path / "other.py", 50)
    assert _decision(d.read(g, response_override={"type": "file_unchanged"})) is None
    assert _decision(d.read(g, offset=1, limit=10, response_override="raw text")) is None
    assert _decision(d.read(g)) is None


def test_no_limit_repeat_on_large_file_is_refused(tmp_path: Path) -> None:
    """Claude Code returns at most 2000 lines when limit is omitted; repeating a no-limit
    Read on a 5000-line file must still be caught as a re-read."""
    f = _make_file(tmp_path / "huge.py", 5000)
    d = _Driver(tmp_path)
    first_page = {
        "type": "text",
        "file": {
            "filePath": str(f),
            "content": "line 1\n",
            "startLine": 1,
            "numLines": 2000,
            "totalLines": 5000,
        },
    }
    assert _decision(d.read(f, response_override=first_page)) is None
    # Repeating no-limit Read hits lines 1-2000 again -> 100% covered -> denied.
    second = d.read(f, response_override=first_page)
    assert _decision(second) == "deny"
    assert "1-2000" in _reason(second)
    # Sequential pagination past line 2000 is still allowed.
    second_page = {
        "type": "text",
        "file": {
            "filePath": str(f),
            "content": "line 2001\n",
            "startLine": 2001,
            "numLines": 2000,
            "totalLines": 5000,
        },
    }
    assert _decision(d.read(f, offset=2001, response_override=second_page)) is None


def test_gated_session_runs_gate_and_reread_guard_together(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 50)
    secret = _make_file(tmp_path / ".env", 5)
    d = _Driver(tmp_path, gated=True)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    first = d.read(f, offset=1, limit=20)
    assert _decision(first) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(first)

    # A secret-file Read denied by the permission gate must NOT reset the reread streak.
    denied_secret = d.read(secret, offset=1, limit=5)
    assert _decision(denied_secret) == "deny"
    second = d.read(f, offset=1, limit=20)
    assert _decision(second) == "deny"
    assert f"Re-read 2/{REREADS_BEFORE_STOP}" in _reason(second)


def test_ten_parallel_redundant_reads_in_one_reply_count_once_and_do_not_stop(
    tmp_path: Path,
) -> None:
    files = [_make_file(tmp_path / f"f{i}.py", 20) for i in range(REREADS_BEFORE_STOP)]
    d = _Driver(tmp_path)
    for path in files:
        assert _decision(d.read(path, offset=1, limit=20)) is None

    # One model reply issues REREADS_BEFORE_STOP parallel redundant Reads under one message_id.
    batch_ids = [f"toolu_batch_{i}" for i in range(REREADS_BEFORE_STOP)]
    reply_msg = AssistantMessage(
        content=[
            ToolUseBlock(id=tid, name="Read", input={"file_path": str(path)})
            for tid, path in zip(batch_ids, files, strict=True)
        ],
        model="gemini-3.7-flash",
    )
    reply_msg.message_id = "msg_parallel_verify"  # type: ignore[attr-defined]
    d.session._calls.see(reply_msg)

    for tid, path in zip(batch_ids, files, strict=True):
        payload = d._build_read_payload(path, tool_use_id=tid, offset=1, limit=20)
        res = d._run_pre(payload, tid)
        assert _decision(res) == "deny"
        assert res.get("continue_") is not False
        assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(res)

    # A separate later reply advances the streak to 2.
    next_msg = AssistantMessage(
        content=[ToolUseBlock(id="toolu_next_turn", name="Read", input={"file_path": str(files[0])})],
        model="gemini-3.7-flash",
    )
    next_msg.message_id = "msg_next_turn"  # type: ignore[attr-defined]
    d.session._calls.see(next_msg)
    next_payload = d._build_read_payload(
        files[0], tool_use_id="toolu_next_turn", offset=1, limit=20
    )
    next_res = d._run_pre(next_payload, "toolu_next_turn")
    assert _decision(next_res) == "deny"
    assert f"Re-read 2/{REREADS_BEFORE_STOP}" in _reason(next_res)


def test_session_reports_a_read_loop_stop(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f)) is None
    last: dict[str, Any] = {}
    for _ in range(REREADS_BEFORE_STOP):
        last = d.read(f, offset=1, limit=10)
    assert last.get("continue_") is False

    class FakeClient:
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def query(self, message: str) -> None:
            self.queries.append(message)

        async def receive_response(self):
            yield ResultMessage(
                subtype="success",
                duration_ms=10,
                duration_api_ms=10,
                is_error=False,
                num_turns=1,
                session_id="sess_1",
                total_cost_usd=0.01,
                usage={},
                result="done",
            )

    d.session._client = FakeClient()

    async def collect() -> list[Any]:
        return [item async for item in d.session.replies()]

    replies = asyncio.run(collect())
    done = [item for item in replies if isinstance(item, StageDone)][-1]
    assert done.outcome == READ_LOOP
    assert done.is_error is True
    assert any("redundant re-reads" in err for err in done.errors)

    # send() clears stopped while preserving streak so a subsequent re-read stops on call 1.
    asyncio.run(d.session.send("please proceed"))
    immediate_stop = d.read(f, offset=1, limit=10)
    assert _decision(immediate_stop) == "deny"
    assert immediate_stop.get("continue_") is False


def test_terminal_save_takes_precedence_over_read_loop_stop(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f)) is None
    for _ in range(REREADS_BEFORE_STOP):
        d.read(f, offset=1, limit=10)

    class FakeClient:
        async def interrupt(self) -> None:
            pass

        async def receive_response(self):
            yield AssistantMessage(
                content=[
                    ToolUseBlock(
                        id="toolu_save",
                        name="mcp__world__save_world",
                        input={},
                    )
                ],
                model="gemini-3.7-flash",
            )
            yield UserMessage(
                content=[
                    ToolResultBlock(
                        tool_use_id="toolu_save",
                        content="saved",
                        is_error=False,
                    )
                ]
            )
            yield ResultMessage(
                subtype="error_during_execution",
                duration_ms=10,
                duration_api_ms=10,
                is_error=True,
                num_turns=1,
                session_id="sess_1",
                total_cost_usd=0.01,
                usage={},
                result="interrupted",
            )

    d.session._client = FakeClient()

    async def collect() -> list[Any]:
        return [item async for item in d.session.replies()]

    replies = asyncio.run(collect())
    done = [item for item in replies if isinstance(item, StageDone)][-1]
    assert done.outcome == "success"
    assert done.is_error is False
    assert done.errors == []


def test_no_read_no_guard(tmp_path: Path) -> None:
    session = _session(tmp_path, builtins=("Glob",), gated=True)
    assert len(session._options.hooks["PreToolUse"]) == 1
    assert "PreCompact" not in session._options.hooks


def test_failed_or_unstructured_read_responses_are_never_cached(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    for bad_response in (
        "<tool_use_error>EACCES: permission denied</tool_use_error>",
        "",
        {},
        {"type": "text"},
        {"type": "text", "file": {"startLine": 1, "numLines": 0, "totalLines": 100}},
        {"type": "file_unchanged"},
    ):
        assert _decision(d.read(f, offset=1, limit=10, response_override=bad_response)) is None
        # Retrying the same range must NOT be denied because the model never received those lines.
        assert _decision(d.read(f, offset=1, limit=10, response_override=bad_response)) is None


def test_past_eof_reads_are_denied_and_cannot_defeat_breaker(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=100)) is None

    # Unparseable arguments fail open without resetting streak.
    first = d.read(f, offset=1, limit=10)
    assert _decision(first) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(first)
    assert _decision(d.read(f, offset=1, limit=-5, response_override={})) is None
    assert _decision(d.read(f, offset=True, limit=10, response_override={})) is None  # type: ignore[arg-type]

    # Past-EOF reads are denied and continue the streak until the breaker stops the session.
    last_res: dict[str, Any] = {}
    for expected in range(2, REREADS_BEFORE_STOP + 1):
        last_res = d.read(f, offset=250, limit=10)
        assert _decision(last_res) == "deny"
        assert "only has 100 lines" in _reason(last_res)
        assert f"Re-read {expected}/{REREADS_BEFORE_STOP}" in _reason(last_res)
    assert last_res.get("continue_") is False


def test_subagent_reread_loop_does_not_stop_or_poison_parent_session(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20, agent="w1")) is None
    for _ in range(REREADS_BEFORE_STOP + 5):
        res = d.read(f, offset=1, limit=20, agent="w1")
        assert _decision(res) == "deny"
        assert "continue_" not in res
        assert "report your findings to the parent" in _reason(res)

    # Parent session is unaffected and can read the file cleanly.
    assert _decision(d.read(f, offset=1, limit=20)) is None


def test_pre_compact_clears_cached_coverage_and_streak(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"

    d.compact()
    # Legitimate re-read after compaction succeeds and restarts coverage fresh.
    assert _decision(d.read(f, offset=1, limit=20)) is None
    after_compact_repeat = d.read(f, offset=1, limit=20)
    assert _decision(after_compact_repeat) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(after_compact_repeat)


def test_send_resets_streak_on_normal_turn(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    for _ in range(3):
        assert _decision(d.read(f, offset=1, limit=20)) == "deny"

    class DummyClient:
        async def query(self, _message: str) -> None:
            pass

    d.session._client = DummyClient()
    asyncio.run(d.session.send("next user turn"))
    next_deny = d.read(f, offset=1, limit=20)
    assert _decision(next_deny) == "deny"
    assert f"Re-read 1/{REREADS_BEFORE_STOP}" in _reason(next_deny)


def test_reminder_is_due_after_read_loop_but_not_after_budget_or_max_turns(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    stopping = asyncio.Event()

    read_loop_stage = SimpleNamespace(
        done=[StageDone(outcome=READ_LOOP, is_error=True, errors=["stopped on read loop"])]
    )
    assert _reminder_due(read_loop_stage, output, stopping) is True

    budget_stage = SimpleNamespace(
        done=[StageDone(outcome=CALL_BUDGET_SPENT, is_error=True)]
    )
    assert _reminder_due(budget_stage, output, stopping) is False

    max_turns_stage = SimpleNamespace(
        done=[StageDone(outcome="error_max_turns", is_error=True)]
    )
    assert _reminder_due(max_turns_stage, output, stopping) is False

    api_err_stage = SimpleNamespace(
        done=[StageDone(outcome=READ_LOOP, is_error=True, api_error_status=500)]
    )
    assert _reminder_due(api_err_stage, output, stopping) is False


def test_read_loop_classified_as_non_retryable_incomplete_with_reason(tmp_path: Path) -> None:
    stop_msg = "stopped after 10 redundant re-reads of lines already in context"
    done = StageDone(
        outcome=READ_LOOP,
        is_error=True,
        errors=[stop_msg],
    )
    assert out_of_turns(done) is True
    output = tmp_path / "out"
    output.mkdir()
    stage = SimpleNamespace(done=[done], forbidden_models=lambda: set())
    rc = classify(SimpleNamespace(), tmp_path, output, stage, None)
    assert rc == EXIT_REFUSED
    failure = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == AGENT_READING_INCOMPLETE
    assert failure["retryable"] is False
    assert "re-reading the same file lines" in failure["message"]
    assert failure["details"]["outcome"] == READ_LOOP
    assert failure["details"]["reasons"] == [stop_msg]


def test_read_loop_followed_by_empty_reminder_keeps_consistent_message_and_reasons(
    tmp_path: Path,
) -> None:
    stop_msg = "stopped after 10 redundant re-reads of lines already in context"
    first = StageDone(outcome=READ_LOOP, is_error=True, turns=5, errors=[stop_msg])
    reminder = StageDone(outcome="success", is_error=False, turns=1, errors=[])
    output = tmp_path / "out"
    output.mkdir()
    stage = SimpleNamespace(done=[first, reminder], forbidden_models=lambda: set())
    rc = classify(SimpleNamespace(), tmp_path, output, stage, None)
    assert rc == EXIT_REFUSED
    failure = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert failure["code"] == AGENT_READING_INCOMPLETE
    assert failure["retryable"] is False
    assert "re-reading the same file lines" in failure["message"]
    assert failure["details"]["outcome"] == "success"
    assert failure["details"]["turns"] == 6
    assert failure["details"]["reasons"] == [stop_msg]


def test_replies_does_not_duplicate_stop_reason_already_in_result_errors(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f)) is None
    last: dict[str, Any] = {}
    for _ in range(REREADS_BEFORE_STOP):
        last = d.read(f, offset=1, limit=10)
    stop_reason = last["stopReason"]

    class FakeClient:
        async def receive_response(self):
            msg = ResultMessage(
                subtype="success",
                duration_ms=10,
                duration_api_ms=10,
                is_error=False,
                num_turns=1,
                session_id="sess_1",
                total_cost_usd=0.01,
                usage={},
                result="done",
            )
            msg.errors = [stop_reason]  # type: ignore[attr-defined]
            yield msg

    d.session._client = FakeClient()

    async def collect() -> list[Any]:
        return [item async for item in d.session.replies()]

    replies = asyncio.run(collect())
    done = [item for item in replies if isinstance(item, StageDone)][-1]
    assert done.outcome == READ_LOOP
    assert done.errors.count(stop_reason) == 1


def test_subagent_reread_lockout_blocks_read_only_tools_but_allows_submission_and_clears(
    tmp_path: Path,
) -> None:
    f1 = _make_file(tmp_path / "a.py", 100)
    f2 = _make_file(tmp_path / "b.py", 100)
    d = _Driver(tmp_path)

    # Initial read succeeds; then REREADS_BEFORE_STOP redundant reads trigger lockout for w1.
    assert _decision(d.read(f1, offset=1, limit=20, agent="w1")) is None
    for _ in range(REREADS_BEFORE_STOP):
        res = d.read(f1, offset=1, limit=20, agent="w1")
        assert _decision(res) == "deny"
        assert "continue_" not in res
        assert "report your findings to the parent" in _reason(res)

    assert "w1" in d.session._rereads.stopped_agents
    assert d.session._rereads.stopped == ""

    # Even fresh files, Grep, and Glob are now locked out for w1 (without stopping parent).
    fresh_read = d.read(f2, offset=1, limit=20, agent="w1")
    assert _decision(fresh_read) == "deny"
    assert "continue_" not in fresh_read
    for tool_name in ("Grep", "Glob"):
        res = d._run_pre(
            {"tool_name": tool_name, "tool_input": {}, "agent_id": "w1"}, d._next_id()
        )
        assert _decision(res) == "deny"
        assert "continue_" not in res

    # Submission tools remain allowed so the worker can finish and report back.
    submit_res = d._run_pre(
        {"tool_name": "mcp__scenarios__submit_scenario", "tool_input": {}, "agent_id": "w1"},
        d._next_id(),
    )
    assert _decision(submit_res) is None

    # Parent and another sub-agent remain completely unaffected.
    assert _decision(d.read(f2, offset=1, limit=20)) is None
    assert _decision(d.read(f2, offset=1, limit=20, agent="w2")) is None

    # Both on_compact() and on_user_turn() clear stopped_agents.
    d.compact()
    assert not d.session._rereads.stopped_agents
    d.session._rereads.stopped_agents.add("w1")
    d.session._rereads.on_user_turn()
    assert not d.session._rereads.stopped_agents
