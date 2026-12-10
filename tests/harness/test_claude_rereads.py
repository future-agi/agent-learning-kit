"""Tests for the Claude Code redundant-Read interval tracker and circuit breaker (A45)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from claude_agent_sdk import ResultMessage

from fi.alk.harness.backends import READ_LOOP, SessionSpec, StageDone
from fi.alk.harness.backends.claude import (
    ClaudeBackend,
    _REREADS_BEFORE_STOP,
)
from fi.alk.harness.reading_result import (
    AGENT_READING_INCOMPLETE,
    classify,
    out_of_turns,
)


def _session(cwd: Path, *, builtins: tuple[str, ...] = ("Read", "Grep", "Glob")):
    spec = SessionSpec(
        system_prompt="test",
        cwd=cwd,
        builtins=builtins,
        model="vertex_ai/gemini-3.7-flash",
    )
    return ClaudeBackend().create(spec)


def _make_file(path: Path, lines: int) -> Path:
    path.write_text("".join(f"line {i}\n" for i in range(1, lines + 1)), encoding="utf-8")
    return path


class _Driver:
    def __init__(self, cwd: Path, *, builtins: tuple[str, ...] = ("Read", "Grep", "Glob")) -> None:
        self.cwd = cwd
        self.session = _session(cwd, builtins=builtins)
        # PreToolUse: [gate, reread_before, (optional budget)]
        self.before = self.session._options.hooks["PreToolUse"][1].hooks[0]
        self.after = self.session._options.hooks["PostToolUse"][0].hooks[0]
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"toolu_{self._seq}"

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
        tool_use_id = self._next_id()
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

        pre = asyncio.run(self.before(payload, tool_use_id, None))
        decision = (pre.get("hookSpecificOutput") or {}).get("permissionDecision")
        if decision == "deny":
            return pre

        if between_pre_and_post is not None:
            between_pre_and_post()

        if response_override is not ...:
            tool_response = response_override
        else:
            p = Path(path) if os.path.isabs(str(path)) else self.cwd / str(path)
            all_lines = p.read_text(encoding="utf-8").splitlines()
            start = max(1, offset or 1)
            sliced = (
                all_lines[start - 1 : start - 1 + limit]
                if limit is not None
                else all_lines[start - 1 :]
            )
            tool_response = {
                "type": "text",
                "file": {
                    "filePath": str(p),
                    "content": "\n".join(sliced),
                    "startLine": start,
                    "numLines": len(sliced),
                    "totalLines": len(all_lines),
                },
            }

        post_payload = {**payload, "tool_response": tool_response}
        asyncio.run(self.after(post_payload, tool_use_id, None))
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
        asyncio.run(self.before(payload, tool_use_id, None))
        asyncio.run(self.after(payload, tool_use_id, None))


def _decision(res: dict[str, Any]) -> str | None:
    return (res.get("hookSpecificOutput") or {}).get("permissionDecision")


def _reason(res: dict[str, Any]) -> str:
    return str((res.get("hookSpecificOutput") or {}).get("permissionDecisionReason") or "")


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

    for i in range(_REREADS_BEFORE_STOP - 1):
        res = d.read(f, offset=160 - i, limit=10)
        assert _decision(res) == "deny"
        assert res.get("continue_") is not False
        assert d.session._rereads.stopped == ""

    tenth = d.read(f, offset=160 - (_REREADS_BEFORE_STOP - 1), limit=10)
    assert _decision(tenth) == "deny"
    assert tenth.get("continue_") is False
    assert tenth.get("stopReason")
    assert d.session._rereads.stopped == tenth["stopReason"]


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
    assert d.session._rereads.streak.get("", 0) == 0


def test_forty_distinct_files_are_never_refused(tmp_path: Path) -> None:
    d = _Driver(tmp_path)
    for i in range(40):
        f = _make_file(tmp_path / f"resume_{i:02d}.txt", 30)
        assert _decision(d.read(f)) is None
    assert d.session._rereads.streak.get("", 0) == 0


def test_overlap_below_threshold_is_allowed(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "big.py", 500)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=200)) is None
    # 190..389 overlaps only 11/200 = 5.5% (< 80%).
    assert _decision(d.read(f, offset=190, limit=200)) is None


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


def test_any_other_tool_resets_the_streak_and_coverage(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    for _ in range(_REREADS_BEFORE_STOP - 1):
        assert _decision(d.read(f, offset=1, limit=20)) == "deny"

    d.run_tool("mcp__world__check_world")
    assert _decision(d.read(f, offset=1, limit=20)) is None
    next_deny = d.read(f, offset=1, limit=20)
    assert _decision(next_deny) == "deny"
    assert f"Re-read 1/{_REREADS_BEFORE_STOP}" in _reason(next_deny)


def test_grep_and_glob_do_not_reset_the_streak(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"
    d.run_tool("Grep")
    d.run_tool("Glob")
    third = d.read(f, offset=1, limit=20)
    assert _decision(third) == "deny"
    assert f"Re-read 2/{_REREADS_BEFORE_STOP}" in _reason(third)


def test_coverage_is_per_agent(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20, agent="w1")) is None
    assert _decision(d.read(f, offset=1, limit=20, agent="w1")) == "deny"


def test_unknown_shapes_fail_open(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 50)
    d = _Driver(tmp_path)
    # Missing file fails open.
    assert _decision(d.read(tmp_path / "missing.py", offset=1, limit=10, response_override={})) is None
    # file_unchanged response with no limit records nothing.
    assert _decision(d.read(f, response_override={"type": "file_unchanged"})) is None
    # Non-structured text response is not cached, so a subsequent no-limit Read is allowed.
    assert _decision(d.read(f, offset=1, limit=10, response_override="raw text")) is None
    assert _decision(d.read(f)) is None


def test_no_limit_repeat_on_large_file_is_refused(tmp_path: Path) -> None:
    """Claude Code returns at most 2000 lines when limit is omitted; repeating a no-limit
    Read on a 5000-line file must still be caught as a re-read and cannot reset the streak."""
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
    # Sequential pagination past line 2000 is still allowed!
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


def test_session_reports_a_read_loop_stop(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f)) is None
    for _ in range(_REREADS_BEFORE_STOP):
        d.read(f, offset=1, limit=10)
    assert d.session._rereads.stopped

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
    assert any("consecutive re-reads" in err for err in done.errors)

    # send() clears stopped while preserving streak so a subsequent re-read stops on call 1.
    asyncio.run(d.session.send("please proceed"))
    assert d.session._rereads.stopped == ""
    immediate_stop = d.read(f, offset=1, limit=10)
    assert _decision(immediate_stop) == "deny"
    assert immediate_stop.get("continue_") is False
    assert d.session._rereads.stopped


def test_no_read_no_guard(tmp_path: Path) -> None:
    session = _session(tmp_path, builtins=("Glob",))
    assert session._rereads is None
    assert len(session._options.hooks["PreToolUse"]) == 1
    assert "PostToolUse" not in session._options.hooks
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
    assert _decision(d.read(f, offset=1, limit=10)) == "deny"
    assert d.session._rereads.streak[""] == 1
    assert _decision(d.read(f, offset=1, limit=-5, response_override={})) is None
    assert _decision(d.read(f, offset=True, limit=10, response_override={})) is None  # type: ignore[arg-type]
    assert d.session._rereads.streak[""] == 1

    # Past-EOF reads are denied and increment the streak until the breaker stops the session.
    last_res: dict[str, Any] = {}
    for _ in range(_REREADS_BEFORE_STOP - 1):
        last_res = d.read(f, offset=250, limit=10)
        assert _decision(last_res) == "deny"
        assert "only has 100 lines" in _reason(last_res)
    assert last_res.get("continue_") is False
    assert d.session._rereads.stopped


def test_subagent_reread_loop_does_not_stop_or_poison_parent_session(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20, agent="w1")) is None
    for i in range(_REREADS_BEFORE_STOP + 5):
        res = d.read(f, offset=1, limit=20, agent="w1")
        assert _decision(res) == "deny"
        assert "continue_" not in res
        assert "report your findings to the parent" in _reason(res)
    assert d.session._rereads.stopped == ""


def test_pre_compact_clears_cached_coverage_and_streak(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    assert _decision(d.read(f, offset=1, limit=20)) == "deny"
    assert d.session._rereads.streak[""] == 1

    on_compact = d.session._options.hooks["PreCompact"][0].hooks[0]
    asyncio.run(on_compact({}, None, None))
    assert d.session._rereads.seen == {}
    assert d.session._rereads.streak == {}
    # Legitimate re-read after compaction succeeds.
    assert _decision(d.read(f, offset=1, limit=20)) is None


def test_send_resets_streak_on_normal_turn(tmp_path: Path) -> None:
    f = _make_file(tmp_path / "app.py", 100)
    d = _Driver(tmp_path)
    assert _decision(d.read(f, offset=1, limit=20)) is None
    for _ in range(3):
        assert _decision(d.read(f, offset=1, limit=20)) == "deny"
    assert d.session._rereads.streak[""] == 3

    class DummyClient:
        async def query(self, _message: str) -> None:
            pass

    d.session._client = DummyClient()
    asyncio.run(d.session.send("next user turn"))
    assert d.session._rereads.streak == {}


def test_read_loop_classified_as_non_retryable_incomplete(tmp_path: Path) -> None:
    import json
    from types import SimpleNamespace
    from fi.alk.harness.reading_result import EXIT_REFUSED, FAILURE_FILE

    done = StageDone(
        outcome=READ_LOOP,
        is_error=True,
        errors=["stopped after 10 consecutive re-reads"],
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
    assert failure["details"]["outcome"] == READ_LOOP
