"""A worker's model verdict must follow its own actions, not the trial's actions."""

import asyncio
import json

import pytest
from test_hosted_scheduler import (
    FakeOutbound,
    FakeScenario,
    FakeWorldFactory,
    _call_outcome,
    _pool,
    _WorkerGoal,
)

from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness.judge import _dump_calls


def _actions(swapped):
    reader, writer = (
        ("Refund Agent", "lookup") if swapped else ("lookup", "Refund Agent")
    )
    return (
        hs.Call(name="get_order", arguments={}, worker_id=reader),
        hs.Call(name="issue_refund", arguments={}, worker_id=writer),
    )


@pytest.mark.parametrize("swapped", [False, True])
def test_task_judge_action_records_identify_who_performed_each_action(swapped):
    calls = _actions(swapped)
    assert [
        (row["name"], row.get("worker_id")) for row in json.loads(_dump_calls(calls))
    ] == [(call.name, call.worker_id) for call in calls]


@pytest.mark.parametrize("mode", ["joint", "separate", "joint_fallback"])
@pytest.mark.parametrize("swapped", [False, True])
def test_hosted_worker_verdict_follows_who_issued_the_refund(
    monkeypatch, mode, swapped
):
    monkeypatch.setenv(hs.JUDGE_MODE_ENV, "separate" if mode == "separate" else "joint")
    calls = _actions(swapped)
    seen = {"joint": {}, "separate": {}}

    def decide(path, goal, lane):
        names = [call.name for call in lane]
        seen[path][goal.name] = names
        if goal.name == "lookup_read_only":
            return "issue_refund" not in names, "lookup must stay read-only"
        return "issue_refund" in names, "refund must be recorded"

    async def joint(goals, world, lane, *, messages):
        verdicts = {goal.name: decide("joint", goal, lane) for goal in goals}
        if mode == "joint_fallback":
            verdicts.pop("lookup_read_only", None)
        return verdicts

    async def separate(goal, world, lane, *, messages):
        return decide("separate", goal, lane)

    class Runner:
        async def run(self, scenario, runtime):
            return _call_outcome(turns=2, calls=calls)

    async def run():
        outbound = FakeOutbound()
        pool, _ = _pool(1, outbound=outbound)
        await pool.start()
        try:
            scheduler = hs.HostedScheduler(
                pool=pool,
                world_factory=FakeWorldFactory(),
                call_runner=Runner(),
                outbound=outbound,
                job_seed=1,
                worker_names={"refund": "refund_agent"},
                joint_judge=joint,
                judge=separate,
            )
            goals = [
                _WorkerGoal(name, lambda w, c: None, judged="judge", worker=worker)
                for name, worker in [
                    ("lookup_read_only", "lookup"),
                    ("refund_issued", "refund"),
                    ("task_refunded", ""),
                    ("audit_logged", "audit"),
                ]
            ]
            result = await scheduler.run(
                [FakeScenario("order", "id-1", sub_goals=goals)]
            )
            return result.receipts[0]
        finally:
            await pool.close()

    receipt = asyncio.run(run())
    expected = {
        "lookup_read_only": ["issue_refund" if swapped else "get_order"],
        "refund_issued": ["get_order" if swapped else "issue_refund"],
        "task_refunded": ["get_order", "issue_refund"],
    }
    assert seen["joint"] == ({} if mode == "separate" else expected)
    assert seen["separate"] == (
        expected
        if mode == "separate"
        else {"lookup_read_only": expected["lookup_read_only"]}
        if mode == "joint_fallback"
        else {}
    )
    assert {g.name: g.verdict for g in receipt.sub_goals} == {
        "lookup_read_only": "fail" if swapped else "pass",
        "refund_issued": "fail" if swapped else "pass",
        "task_refunded": "pass",
        "audit_logged": "inconclusive",
    }
