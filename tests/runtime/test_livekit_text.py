"""Text rehearsal's own pieces: when a reply is finished, which caller lines are sent, no times."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fi.simulate.simulation.engines.livekit_text import (
    CallerLineSender,
    TargetTurnGate,
    asks_text_rehearsal,
    without_timings,
)


def _item_added(role: str, text: str | None) -> SimpleNamespace:
    return SimpleNamespace(item=SimpleNamespace(role=role, text_content=text))


def test_only_a_job_whose_agent_asks_for_it_is_a_text_rehearsal() -> None:
    assert asks_text_rehearsal({"run_mode": "text_rehearsal"}) is True
    assert asks_text_rehearsal({"run_mode": "audio"}) is False
    assert asks_text_rehearsal({}) is False
    assert asks_text_rehearsal(None) is False


def test_no_message_keeps_a_time() -> None:
    messages = [
        {
            "role": "assistant",
            "content": "Hello",
            "created_at": 1.0,
            "started_speaking_at": 1.0,
            "stopped_speaking_at": 2.0,
            "e2e_latency": 0.8,
        },
        {"role": "user", "content": "Hi", "tool_calls": []},
    ]

    assert without_timings(messages) == [
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "Hi", "tool_calls": []},
    ]


def test_the_callers_own_finished_lines_go_to_the_room_and_nothing_else() -> None:
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    async def exercise() -> CallerLineSender:
        lines = CallerLineSender(send)
        # Our caller's own words are the assistant's in its session; the agent's are the user's.
        lines.on_item_added(_item_added("assistant", "  I'd like a table for two.  "))
        lines.on_item_added(_item_added("user", "What time would you like?"))
        lines.on_item_added(_item_added("assistant", "   "))
        lines.on_item_added(_item_added("assistant", None))
        lines.on_item_added(SimpleNamespace())
        await asyncio.gather(*lines.tasks)
        return lines

    lines = asyncio.run(exercise())

    assert sent == ["I'd like a table for two."]
    assert lines.sent == 1
    assert lines.errors == []


def test_a_line_that_cannot_be_sent_is_named_not_raised() -> None:
    async def send(_text: str) -> None:
        raise RuntimeError("room closed")

    async def exercise() -> CallerLineSender:
        lines = CallerLineSender(send)
        lines.on_item_added(_item_added("assistant", "Hello?"))
        await asyncio.gather(*lines.tasks)
        return lines

    lines = asyncio.run(exercise())

    assert lines.sent == 0
    assert lines.errors == ["caller_line:RuntimeError"]


def _send_lines(lines: CallerLineSender, *texts: str, between=None) -> CallerLineSender:
    """Delivers each line in turn; ``between`` runs after each delivery."""

    async def exercise() -> None:
        for text in texts:
            lines.on_item_added(_item_added("assistant", text))
            await asyncio.gather(*lines.tasks)
            if between is not None:
                between(lines)

    asyncio.run(exercise())
    return lines


async def _sent(_text: str) -> None:
    pass


def _clock(*times: float):
    return iter(times).__next__


def test_only_a_turn_begun_after_the_callers_first_line_answers_it() -> None:
    opened = [5.0]  # the agent's greeting began before our first line, at 10
    lines = CallerLineSender(_sent, opened=lambda: opened, clock=_clock(10.0))
    assert lines.answered() is False

    _send_lines(lines, "Hi, I'd like a table.")
    assert lines.answered() is False and lines.answered_once() is False

    opened.append(12.0)
    assert lines.answered() is True


def test_a_line_that_was_never_sent_hears_no_reply() -> None:
    async def send(_text: str) -> None:
        raise RuntimeError("room closed")

    lines = _send_lines(
        CallerLineSender(send, opened=lambda: [1.0, 2.0, 3.0]), "Hello?"
    )

    assert lines.delivered == [] and lines.answered() is False
    assert lines.errors == ["caller_line:RuntimeError"]


def test_a_greeting_after_our_first_line_and_nothing_after_the_next_is_in_doubt() -> (
    None
):
    for state in (lambda: "listening", lambda: None):
        lines = CallerLineSender(
            _sent, opened=lambda: [12.0], state=state, clock=_clock(10.0, 20.0)
        )
        _send_lines(lines, "Hello?", "I'd like a table for two.")
        assert lines.answered() is False and lines.answered_once() is True


def test_a_greeting_in_two_pieces_answers_one_line_once() -> None:
    lines = CallerLineSender(
        _sent,
        opened=lambda: [12.0, 14.0],
        state=lambda: "listening",
        clock=_clock(10.0, 20.0),
    )
    _send_lines(lines, "Hello?", "I'd like a table for two.")
    assert lines.answered() is False and lines.answered_once() is True


def test_one_answer_then_the_state_leaving_listening_takes_our_line() -> None:
    lines = CallerLineSender(
        _sent,
        opened=lambda: [12.0],
        state=lambda: "listening",
        clock=_clock(10.0, 20.0),
    )
    # The agent was speaking between our lines: that does not say it took the second one.
    _send_lines(lines, "Hello?", between=lambda one: one.note_state("speaking"))
    _send_lines(lines, "I'd like a table for two.")
    assert lines.answered() is False

    lines.note_state("thinking")
    assert lines.answered() is True and lines.answered_once() is False


def test_a_state_not_listening_when_our_line_went_proves_nothing() -> None:
    lines = CallerLineSender(
        _sent, opened=lambda: [12.0], state=lambda: "speaking", clock=_clock(10.0, 20.0)
    )
    _send_lines(lines, "Hello?", "I'd like a table for two.")
    lines.note_state("thinking")
    assert lines.answered() is False and lines.answered_once() is True


def test_two_lines_answered_take_text_whatever_follows() -> None:
    lines = CallerLineSender(
        _sent, opened=lambda: [12.0, 22.0], clock=_clock(10.0, 20.0, 30.0)
    )
    _send_lines(lines, "Hello?", "A table for two.", "Tonight at seven?")
    assert lines.answered() is True


def test_one_line_answered_with_the_agent_speaking_last_takes_text() -> None:
    lines = CallerLineSender(_sent, opened=lambda: [22.0], clock=_clock(10.0, 20.0))
    _send_lines(lines, "Hello?", "A table for two.")
    assert lines.answered() is True


def test_a_line_still_being_sent_at_the_end_is_cancelled_and_named() -> None:
    async def send(_text: str) -> None:
        await asyncio.sleep(60)

    async def exercise() -> CallerLineSender:
        lines = CallerLineSender(send)
        lines.on_item_added(_item_added("assistant", "Are you there?"))
        await lines.settle(0.01)
        await asyncio.sleep(0)
        return lines

    lines = asyncio.run(exercise())

    assert lines.sent == 0
    assert lines.errors == ["caller_line:unfinished"]
    assert lines.tasks == set()


def test_an_agent_that_publishes_no_state_is_answered_at_each_segment() -> None:
    gate = TargetTurnGate(lambda: None, grace=0.01, poll=0.001)

    async def exercise() -> list[str | None]:
        first = await gate.finish(gate.segment_opened(), "Hello, how can I help?")
        second = await gate.finish(gate.segment_opened(), "Anything else?")
        return [first, second]

    assert asyncio.run(exercise()) == ["Hello, how can I help?", "Anything else?"]
    assert gate.replies == 2


def test_segments_while_the_agent_is_still_busy_are_one_reply() -> None:
    state = {"now": "thinking"}
    gate = TargetTurnGate(lambda: state["now"], grace=0.02, poll=0.001)

    async def exercise() -> list[str | None]:
        # A piece before a tool call, then the answer after it: one reply, answered once.
        first = asyncio.ensure_future(
            gate.finish(gate.segment_opened(), "Let me check.")
        )
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(
            gate.finish(gate.segment_opened(), "Your table is booked for seven.")
        )
        await asyncio.sleep(0.01)
        state["now"] = "listening"
        return list(await asyncio.gather(first, second))

    assert asyncio.run(exercise()) == [
        None,
        "Let me check. Your table is booked for seven.",
    ]
    assert gate.replies == 1


def test_a_segment_followed_within_the_grace_is_not_answered_alone() -> None:
    gate = TargetTurnGate(lambda: "listening", grace=0.05, poll=0.001)

    async def exercise() -> list[str | None]:
        first = asyncio.ensure_future(gate.finish(gate.segment_opened(), "One moment."))
        await asyncio.sleep(0.01)
        second = asyncio.ensure_future(gate.finish(gate.segment_opened(), "Done."))
        return list(await asyncio.gather(first, second))

    assert asyncio.run(exercise()) == [None, "One moment. Done."]


def test_an_agent_stuck_speaking_is_still_answered_at_the_limit() -> None:
    gate = TargetTurnGate(lambda: "speaking", grace=0.01, limit=0.05, poll=0.001)

    reply = asyncio.run(gate.finish(gate.segment_opened(), "Hello?"))

    assert reply == "Hello?"
