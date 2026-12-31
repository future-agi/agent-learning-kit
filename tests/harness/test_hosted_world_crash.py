from dataclasses import replace

import pytest
from test_hosted_scheduler import FakeSubGoal, _call_outcome, _graded_on

from fi.alk.harness.call_runner import world_failure_notices, world_failure_reasons
from fi.alk.harness.chat_call_runner import chat_door
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world_door import ToolCall


@pytest.mark.parametrize(
    ("statement", "mode", "expected"),
    [
        ("raise RuntimeError('offline')", None, "errored"),
        ("raise RuntimeError('offline')", "timeout_after_commit", "errored"),
        ("raise ToolError('offline')", None, "failed"),
        ("return 'ok'", "timeout_after_commit", "failed"),
    ],
)
def test_generated_handler_outcome_reaches_hosted_receipt(statement, mode, expected):
    world = GeneratedWorld()
    world.handlers = {"refund": f"def handle(args, db):\n    {statement}"}
    faults = [{"action": "refund", "mode": mode, "delay_seconds": 0}] if mode else []
    door = chat_door(world, None, {}, faults)
    door.enter(ToolCall("refund", "refund"))
    reasons = world_failure_reasons(world_failure_notices(door.events()))
    receipt = _graded_on(
        {},
        [FakeSubGoal("refunded", lambda w, c: "not refunded")],
        replace(_call_outcome(turns=2), world_failures=reasons),
    )
    assert receipt.status == expected
    if expected == "errored":
        assert receipt.failure.code == "evidence_unmeasured"
    else:
        assert receipt.failure is None


def test_oversize_agent_arguments_are_a_refusal_not_a_world_failure(monkeypatch):
    import socket

    from fi.alk.harness import handler_child

    monkeypatch.setattr(handler_child, "MAX_MESSAGE_BYTES", 32)
    parent, child = socket.socketpair()
    with parent, child:
        world = handler_child.ChildWorld(
            store=GeneratedWorld().store,
            channel=handler_child.HandlerChannel(parent),
            tools=[],
            handlers={"refund": "def handle(args, db): return 'ok'"},
            refusal_signature="",
        )
        door = chat_door(world, None, {}, [])
        outcome = door.enter(ToolCall("refund", "refund", {"order": "x" * 50}))
    assert outcome.outcome == "refused"
    assert world_failure_notices(door.events()) == []
