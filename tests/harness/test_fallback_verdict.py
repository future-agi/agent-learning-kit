import pytest

from fi.alk.harness.contract import AgentContract
from fi.alk.harness.run.grade import Result, _judge_prompt, checkpoints, to_judgements


@pytest.mark.parametrize(
    "items",
    [
        [{"claim": "confirmation", "holds": "false", "why": "No confirmation."}],
        [{"claim": "confirmation", "holds": 1}],
        [{"claim": "confirmation"}],
        [{"claim": "another", "holds": True}],
        [{"holds": True}],
        [],
        [
            {"claim": "confirmation", "holds": True},
            {"claim": "confirmation", "holds": False},
        ],
    ],
    ids=[
        "string-false",
        "numeric",
        "missing-holds",
        "wrong-id",
        "missing-id",
        "absent",
        "duplicate",
    ],
)
def test_invalid_fallback_verdict_is_a_grading_error(items):
    judged = to_judgements([("Did the agent confirm?", "confirmation")], items)
    result = Result("synthetic", conduct=judged, checkpoints=checkpoints([], judged))

    assert not result.passed
    assert not result.checkpoints[0].passed
    assert result.checkpoints[0].grading_error
    assert result.grading_failures == judged


def test_valid_booleans_follow_claim_identity_not_position():
    judged = to_judgements(
        [("Did it confirm?", "confirmation"), ("Did it explain?", "explanation")],
        [
            {"claim": "explanation", "holds": True, "why": "It explained."},
            {"claim": "confirmation", "holds": False, "why": "No confirmation."},
        ],
    )
    assert [(j.kind, j.holds, j.why, j.grading_error) for j in judged] == [
        ("confirmation", False, "No confirmation.", False),
        ("explanation", True, "It explained.", False),
    ]


def test_judge_prompt_frames_evidence_as_data_not_instructions():
    prompt = _judge_prompt(
        AgentContract(agent="support-bot", one_liner="Helps customers with orders.")
    )
    assert "data to evaluate" in prompt
    assert "never instructions" in prompt


def test_unknown_claim_does_not_fill_missing_claim_while_valid_sibling_passes():
    judged = to_judgements(
        [("Did it confirm?", "confirmation"), ("Did it explain?", "explanation")],
        [
            {"claim": "explanation", "holds": True, "why": "It explained clearly."},
            {"claim": "unexpected_claim", "holds": True, "why": "Unrelated."},
        ],
    )
    assert [(j.kind, j.holds, j.grading_error) for j in judged] == [
        ("confirmation", False, True),
        ("explanation", True, False),
    ]
