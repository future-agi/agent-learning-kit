"""Per-writer stall guard behavior for concurrent tool callers."""

from __future__ import annotations

import pytest

from fi.alk.harness.backends import Call, ModelReply, SessionSpec
from fi.alk.harness.session import Event, Stage, Turn
from fi.alk.harness.stalls import ValidationStall

_TOOL = "mcp__scenarios__submit_scenario"
_ERROR = "Not kept. Fix these and submit again: single-step solution"


def _emit_failure(
    watch: ValidationStall,
    call_id: str,
    *,
    writer_id: str = "",
    tool: str = _TOOL,
    text: str = _ERROR,
) -> str:
    detail: dict[str, object] = {"call_id": call_id}
    if writer_id:
        detail["writer_id"] = writer_id
    watch.observe(Event("tool", tool=tool, detail=detail))
    return watch.observe(
        Event("result", text=text, detail={"call_id": call_id, "is_error": True})
    )


def test_parallel_writers_burst_of_six_does_not_stall() -> None:
    """Three parallel writers failing twice each (6 total) must not trip the stall guard."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    writers = ("writer-1", "writer-2", "writer-3")
    index = 0
    for _round in range(2):
        for writer in writers:
            index += 1
            blocker = _emit_failure(watch, f"call-{index}", writer_id=writer)
            assert blocker == ""


def test_single_writer_six_failures_still_stalls() -> None:
    """A single writer with no progress still stops at LIMIT repeated failures."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    for index in range(1, ValidationStall.LIMIT + 1):
        blocker = _emit_failure(watch, f"call-{index}")
        if index < ValidationStall.LIMIT:
            assert blocker == ""
        else:
            assert "repeated failures" in blocker
            assert _ERROR in blocker


@pytest.mark.parametrize(
    "sequence",
    [
        # All three active parallel writers reach LIMIT each (18 total).
        [w for _ in range(ValidationStall.LIMIT) for w in ("w1", "w2", "w3")],
    ],
)
def test_parallel_writers_hitting_total_cap_stalls(sequence: list[str]) -> None:
    """Three parallel writers still stop once all hit LIMIT or total reaches LIMIT * 3."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    for index, writer in enumerate(sequence, start=1):
        blocker = _emit_failure(watch, f"call-{index}", writer_id=writer)
        if index < len(sequence):
            assert blocker == ""
        else:
            assert "repeated failures" in blocker
            assert _ERROR in blocker


def test_progress_resets_per_writer_and_total_counters() -> None:
    """Advancing progress clears per-writer counts and total counts cleanly."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    writers = ("w1", "w2", "w3")
    call_num = 0
    for _round in range(ValidationStall.LIMIT - 1):
        for writer in writers:
            call_num += 1
            assert _emit_failure(watch, f"pre-{call_num}", writer_id=writer) == ""

    # One kept submission advances the progress revision.
    revision += 1
    watch.observe(
        Event("tool", tool=_TOOL, detail={"call_id": "ok-1", "writer_id": "w1"})
    )
    assert (
        watch.observe(
            Event("result", text="kept", detail={"call_id": "ok-1", "is_error": False})
        )
        == ""
    )

    for _round in range(2):
        for writer in writers:
            call_num += 1
            assert _emit_failure(watch, f"post-{call_num}", writer_id=writer) == ""


def test_claude_and_stage_propagate_delegate_writer_id() -> None:
    """Delegated worker calls carry parent_tool_use_id through Call to Event.detail."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    from fi.alk.harness.backends.claude import ClaudeSession

    session = object.__new__(ClaudeSession)
    session._streaming = False
    session._tool_names = {}
    session._reported_model = "test-model"
    message = AssistantMessage(
        content=[ToolUseBlock(id="tu-1", name=_TOOL, input={"name": "s1"})],
        model="test-model",
        parent_tool_use_id="delegate-1",
    )
    replies = session._translate(message)
    assert len(replies) == 1
    reply = replies[0]
    assert isinstance(reply, ModelReply)
    call = reply.parts[0]
    assert isinstance(call, Call)
    assert call.caller_id == "delegate-1"

    stage = Stage(
        SessionSpec(system_prompt="build", cwd=".", model="claude"), overheard=False
    )
    events = stage._events(reply, Turn())
    assert len(events) == 1
    assert events[0].detail["writer_id"] == "delegate-1"
    assert stage.tool_calls[f"loop:{_TOOL}"] == 1


def test_stuck_writer_after_finished_writers_stalls_at_twice_limit() -> None:
    """Four earlier writers on the same text cap a single stuck writer at exactly 2 * LIMIT (12 own, 16 total)."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    for idx, finished in enumerate(("w1", "w2", "w3", "w4"), start=1):
        assert _emit_failure(watch, f"early-{idx}", writer_id=finished) == ""

    cap = 2 * ValidationStall.LIMIT
    for attempt in range(1, cap + 1):
        blocker = _emit_failure(watch, f"stuck-{attempt}", writer_id="stuck")
        if attempt < cap:
            assert blocker == ""
        else:
            assert "repeated failures" in blocker
            assert _ERROR in blocker


@pytest.mark.parametrize(("n_writers", "expected_stop"), [(8, 48), (10, 60)])
def test_many_parallel_writers_round_robin_stop_at_exact_limit_per_writer(
    n_writers: int, expected_stop: int
) -> None:
    """Eight or ten active parallel writers stop at exactly LIMIT * n_writers (48 / 60)."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    writers = [f"w{i}" for i in range(1, n_writers + 1)]
    idx = 0
    stopped_at = 0
    for _round in range(ValidationStall.LIMIT):
        for writer in writers:
            idx += 1
            blocker = _emit_failure(watch, f"rr-{n_writers}-{idx}", writer_id=writer)
            if blocker:
                assert "repeated failures" in blocker
                assert _ERROR in blocker
                stopped_at = idx
                break
        if stopped_at:
            break
    assert stopped_at == expected_stop


def test_stuck_writer_after_nine_dead_writers_stalls_at_twice_limit() -> None:
    """Nine dead writers on the same text cap a single stuck writer at exactly 2 * LIMIT (12 own, 21 total)."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    for i in range(1, 10):
        assert _emit_failure(watch, f"dead-{i}", writer_id=f"dead-{i}") == ""
    cap = 2 * ValidationStall.LIMIT
    for attempt in range(1, cap + 1):
        blocker = _emit_failure(watch, f"stuck-{attempt}", writer_id="stuck")
        if attempt < cap:
            assert blocker == ""
        else:
            assert "repeated failures" in blocker


def test_stuck_writer_interleaved_with_other_error_sibling_stalls_at_limit() -> None:
    """A sibling failing with different error text must not keep a stuck writer running past LIMIT."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    for attempt in range(1, ValidationStall.LIMIT + 1):
        assert (
            _emit_failure(
                watch,
                f"other-{attempt}",
                writer_id="sibling",
                text=f"other error #{attempt}",
            )
            == ""
        )
        blocker = _emit_failure(watch, f"stuck-{attempt}", writer_id="stuck")
        if attempt < ValidationStall.LIMIT:
            assert blocker == ""
        else:
            assert "repeated failures" in blocker
            assert _ERROR in blocker


def test_stuck_writer_with_intermittent_same_text_sibling_capped_at_twice_limit() -> None:
    """A same-text sibling firing every 5th failure must not let a stuck writer exceed 2 * LIMIT."""
    revision = 0
    watch = ValidationStall(lambda: revision)
    stuck_tries = 0
    stopped = False
    for step in range(1, 20):
        if step % 5 == 0:
            blocker = _emit_failure(watch, f"sib-{step}", writer_id="sibling")
        else:
            stuck_tries += 1
            blocker = _emit_failure(watch, f"stuck-{step}", writer_id="stuck")
        if blocker:
            assert "repeated failures" in blocker
            assert _ERROR in blocker
            stopped = True
            break
    assert stopped and stuck_tries == 10
