from dataclasses import replace

from test_hosted_scheduler import FakeSubGoal, _call_outcome, _two_judged


def test_duplicate_refund_fails_even_when_judge_is_undecided(monkeypatch):
    async def undecided(goals, world, calls, *, messages=()):
        return {"refund_explained": (None, "Could not tell from the exchange.")}

    outcome = replace(
        _call_outcome(turns=2),
        duplicates=({"action": "orders.issue_refund", "name": "issue_refund"},),
        transcript_artifact="refund-transcript",
    )
    receipt, _ = _two_judged(
        monkeypatch,
        undecided,
        goals=[FakeSubGoal("refund_explained", lambda w, c: None, judged="judge")],
        outcome=outcome,
    )

    assert receipt.status == "failed"
    assert receipt.failure is None
    assert receipt.reason == (
        "The agent repeated issue_refund after its answer was lost, and the world committed it twice."
    )
    assert receipt.call.duplicate_commits == 1
    assert receipt.call.transcript_artifact == "refund-transcript"
    (goal,) = receipt.sub_goals
    assert goal.name == "refund_explained" and goal.judged and goal.held is None
    assert goal.reason == "Could not tell from the exchange."
