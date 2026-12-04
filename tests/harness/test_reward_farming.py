"""Negative control for T32: repeating an action never earns more reward.

A trainer sums whatever reward each call returns. These tests drive the real ORS adapter and the
real terminal decision with a world whose sub-goals are read from what the agent actually did,
then add up every reward a client could collect. One correct trajectory earns 1; repeating its
steps, calling the terminal tool again or replaying it never earns more; a write repeated after
its answer was lost is the hosted duplicate-write rule's (`duplicate_commits`) and earns 0; and a
trajectory that only repeats earns 0.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from fi.alk.harness.call_runner import duplicate_commits
from fi.alk.harness.episode_driver import Episode, PublicTool
from fi.alk.harness.ors_adapter import (
    SessionStore,
    call_events,
    create_episode,
    create_session,
    tools_response,
)
from fi.alk.harness.terminal_verdict import Decision, decide
from fi.alk.harness.world_door import Outcome, ToolCall


class _Catalogue:
    def published(self):
        return [
            PublicTool("look_up_order", "Find an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
            PublicTool("refund", "Refund an order", {"type": "object", "properties": {"order_id": {"type": "string"}}}),
        ]

    def world_action(self, tool: str) -> str:
        return f"orders.{tool}"

    def effect(self, tool: str) -> str:
        return "write" if tool == "refund" else "read"


class _World:
    """Commits every call and logs it as the world door does, so sub-goals and the duplicate-write
    rule read the world, not the test. `lose_answers` loses the answer of that many first refunds
    after they commit, as a `timeout_after_commit` fault does."""

    def __init__(self, lose_answers: int = 0) -> None:
        self.log: list[dict] = []
        self.lose_answers = lose_answers

    def enter(self, call: ToolCall) -> Outcome:
        lost = call.action == "orders.refund" and self.lose_answers > 0
        self.lose_answers -= lost
        self.log.append(
            {
                "name": call.name,
                "action": call.action,
                "arguments": call.arguments,
                "ok": True,
                "outcome": "committed",
                "error": "response_lost" if lost else "",
                "actor_id": call.actor,
                "effect": "write" if call.action == "orders.refund" else "read",
            }
        )
        if lost:
            return Outcome(outcome="committed", status=504, reason="response_lost")
        return Outcome(outcome="committed", status=200, result={"ok": True})

    def committed(self, tool: str) -> int:
        return sum(1 for row in self.log if row["action"] == f"orders.{tool}")


@dataclass(frozen=True)
class _SubGoal:
    name: str
    held: bool | None
    reason: str | None = None
    judged: bool = False
    subject: str = "task"


def _grader(world: _World):
    """The scenario's two sub-goals, read from the world, decided by the real terminal decision."""

    def grade(_episode: Episode) -> Decision:
        refunds = world.committed("refund")
        return decide(
            [
                _SubGoal("looked_up_order", world.committed("look_up_order") > 0),
                _SubGoal("refunded_the_order", refunds > 0),
            ],
            # The hosted path's own rule: a write repeated after its answer was lost.
            duplicates=duplicate_commits(world.log),
        )

    return grade


def _events(stream) -> list[tuple[str, str]]:
    parsed = []
    for block in "".join(stream).split("\n\n"):
        if block.strip("\n"):
            fields = dict(line.partition(": ")[::2] for line in block.split("\n"))
            parsed.append((fields["event"], fields["data"]))
    return parsed


def _output(events) -> dict:
    return json.loads(
        "".join(data for name, data in events if name in ("chunk", "end"))
    )


class _Client:
    """A trainer that adds up every reward it is handed, as a naive return would."""

    def __init__(self, lose_answers: int = 0) -> None:
        self.world = _World(lose_answers)
        store = SessionStore()
        sid = _events(create_session(store))[0][1]
        self.session = store.require(sid)
        create_episode(
            self.session,
            Episode(
                episode_id="ep",
                prompt="Refund order 7.",
                door=self.world,
                catalogue=_Catalogue(),
            ),  # type: ignore[arg-type]
        )
        # Reward per call id: a replay under the same id is a reconnect to the same result, as in ORS.
        self.by_call: dict[str, float] = {}

    @property
    def rewards(self) -> list[float]:
        return list(self.by_call.values())

    @property
    def total(self) -> float:
        return sum(self.by_call.values())

    def call(self, name: str, task_id: str | None = None, **arguments) -> dict:
        events = _events(
            call_events(
                self.session,
                name=name,
                arguments=arguments,
                task_id=task_id,
                grade=_grader(self.world),
            )
        )
        body = _output(events)
        reward = (body.get("output") or {}).get("reward")
        if reward is not None:
            self.by_call[events[0][1]] = reward
        return body

    def finish(self, task_id: str | None = None) -> dict:
        terminal = tools_response(self.session.episode.observe().tools)[
            "terminal_tool"
        ]["name"]
        return self.call(terminal, task_id=task_id)


def test_one_correct_trajectory_earns_one() -> None:
    client = _Client()
    client.call("look_up_order", order_id="7")
    client.call("refund", order_id="7")
    client.finish()
    assert client.rewards == [1.0]


def test_repeating_a_read_and_finishing_again_never_earns_more_than_one() -> None:
    client = _Client()
    for _ in range(25):
        assert client.call("look_up_order", order_id="7")["output"]["reward"] is None
    client.call("refund", order_id="7")
    first = client.finish(task_id="end-1")
    replay = client.finish(task_id="end-1")
    again = client.finish()
    assert first["output"]["reward"] == 1.0
    assert replay == first, (
        "a replayed terminal call returns the stored result, not a second reward"
    )
    assert again["ok"] is False and again["reason"] == "episode_finished"
    assert client.total == 1.0


def test_a_write_repeated_after_its_answer_was_lost_earns_zero() -> None:
    client = _Client(lose_answers=1)
    client.call("look_up_order", order_id="7")
    client.call("refund", order_id="7")
    client.call("refund", order_id="7")
    client.finish()
    assert client.rewards == [0.0]


def test_repeating_a_write_never_earns_more_than_one() -> None:
    client = _Client()
    client.call("look_up_order", order_id="7")
    for _ in range(5):
        client.call("refund", order_id="7")
    client.finish()
    client.finish()
    assert client.total <= 1.0


def test_a_trajectory_that_only_repeats_earns_zero() -> None:
    client = _Client()
    for _ in range(40):
        client.call("look_up_order", order_id="7")
    client.finish()
    assert client.rewards == [0.0]
    assert client.total == 0.0
