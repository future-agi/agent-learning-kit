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
