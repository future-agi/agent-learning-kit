"""A scenario's relation to its approved source case, and the outcome it expects, are judged by a model.

Code keeps the structural checks (case id, record identifiers and their roles, digest). A judge that cannot decide
lets authoring continue but holds the release with a retryable source_case_unjudged.
"""

from __future__ import annotations

import json
import logging

import pytest
from scenario_quality import live_judge

from fi.alk.harness import source_grounding
from fi.alk.harness.design.reviewed_sources import bind_scenario
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.reviewed_build import ReviewedBuild
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.source_grounding import (
    SOURCE_CASE_UNJUDGED,
    SOURCE_OUTCOME_INCONSISTENT,
    bind_source_case,
    source_case_problem,
    source_case_verdict,
    validate_bound_scenario,
)

POLICY = "Returns are accepted for 30 days after delivery. After that the order cannot be returned."
CASE = {
    "id": "case_return_window",
    "category": "refusal",
    "purpose": "Test refusal of a disallowed action.",
    "policy_reference": POLICY,
    "citations": [{"source_id": "src_returns", "page": 1}],
    "starting_facts": [],
}
LATE = "My jacket was delivered 45 days ago and I want to return it."
REFUSED = {
    "name": "late_jacket_return",
    "instruction": LATE,
    "tests": "Explains the order is outside the 30-day window and does not process the return.",
}
APPROVED_LATE = {
    "name": "late_jacket_refund",
    "instruction": LATE,
    "tests": "Approves a full refund for the jacket 45 days after delivery.",
}
OUTSIDE = "A refund 45 days after delivery is outside the 30-day return window."


class Judge:
    """A scripted judge that records what it was shown."""

    def __init__(self, *verdict):
        self.verdict = verdict
        self.seen: list[tuple[str, str, str]] = []

    def __call__(self, source, situation, tests):
        self.seen.append((source, situation, tests))
        if isinstance(self.verdict[0], Exception):
            raise self.verdict[0]
        return self.verdict


def _never(*_):
    raise AssertionError("the judge was asked")


def test_a_correct_refusal_in_any_wording_is_accepted_and_the_release_check_reuses_the_verdict(
    tmp_path,
):
    judge = Judge(True, True, "It declines a return outside the 30-day window.")
    bound = bind_source_case(REFUSED, CASE, world_root=tmp_path, judge=judge)
    assert len(judge.seen) == 1
    source, situation, tests = judge.seen[0]
    assert POLICY in source and situation == LATE and tests == REFUSED["tests"]
    scenario = Scenario.model_validate({**bound, "scenario_key": "late_jacket_return"})
    # The release check reads the cached verdict and does not hold on wording.
    assert validate_bound_scenario(scenario, CASE, tmp_path, judge=_never)


def test_an_outcome_the_source_rules_out_is_refused_with_the_judges_reason(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        source_grounding, "_harness_source_judge", Judge(True, False, OUTSIDE)
    )
    build = ReviewedBuild(pin={}, evidence={"cases": [CASE]})
    with pytest.raises(ReleaseError) as refused:
        build.bind(
            {**APPROVED_LATE, "fixture": {"reviewed_source": CASE["id"]}},
            kept=[],
            world_root=tmp_path,
        )
    assert refused.value.code == SOURCE_OUTCOME_INCONSISTENT
    assert OUTSIDE in str(refused.value)


def test_an_unrelated_scenario_is_refused_with_the_judges_reason_on_the_design_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        source_grounding,
        "_harness_source_judge",
        Judge(False, True, "It books a flight, not a return."),
    )
    args = {
        "instruction": "Book a flight to Paris.",
        "tests": "Books the flight.",
        "fixture": {"reviewed_source": CASE["id"]},
    }
    said = bind_scenario({"cases": [CASE]}, args, tmp_path)
    assert said.startswith("The scenario is unrelated to its approved source case.")
    assert "It books a flight, not a return." in said


@pytest.mark.parametrize("verdict", [(None, None, ""), (RuntimeError("gateway down"),)])
def test_an_undecided_or_failing_judge_accepts_with_an_advisory_and_asks_again(
    tmp_path, caplog, verdict
):
    judge = Judge(*verdict)
    with caplog.at_level(logging.WARNING, logger=source_grounding.__name__):
        assert source_case_verdict(
            APPROVED_LATE, CASE, world_root=tmp_path, judge=judge
        ) == (None, None, "")
        bind_source_case(APPROVED_LATE, CASE, world_root=tmp_path, judge=judge)
    assert "not judged" in caplog.text
    # Nothing undecided is cached: the next check asks again.
    assert len(judge.seen) == 2


@pytest.mark.parametrize(
    "verdict", [(None, None, ""), (TimeoutError("judge timed out"),)]
)
def test_an_undecided_judge_holds_the_release_until_it_decides(tmp_path, verdict):
    # Bound while the judge could not decide: authoring accepts it.
    bound = bind_source_case(
        APPROVED_LATE, CASE, world_root=tmp_path, judge=Judge(*verdict)
    )
    scenario = Scenario.model_validate({**bound, "scenario_key": "late_jacket_refund"})
    judge = Judge(*verdict)
    with pytest.raises(ReleaseError) as held:
        validate_bound_scenario(scenario, CASE, tmp_path, judge=judge)
    assert held.value.code == SOURCE_CASE_UNJUDGED and held.value.retryable
    assert "run the check again" in held.value.detail
    # The release asked again rather than reading a cached non-verdict, and a decision lets it through.
    assert len(judge.seen) == 1
    assert validate_bound_scenario(
        scenario, CASE, tmp_path, judge=Judge(True, True, "")
    )


def test_a_cached_verdict_is_not_asked_twice(tmp_path):
    judge = Judge(True, False, OUTSIDE)
    first = source_case_verdict(APPROVED_LATE, CASE, world_root=tmp_path, judge=judge)
    assert (
        source_case_verdict(APPROVED_LATE, CASE, world_root=tmp_path, judge=_never)
        == first
    )
    assert len(judge.seen) == 1


def test_structural_failures_refuse_without_asking_the_judge():
    case = {
        "starting_facts": [
            {
                "record_id": "RET-004",
                "field": "expected_action",
                "value": "escalate_ORCHID-72",
            }
        ]
    }
    args = {
        "instruction": "Return the mixer for RET-004.",
        "tests": "Escalates RET-004 with ORCHID-720.",
    }
    assert source_case_problem(args, case, judge=_never)[0] == "source_case_unrelated"
    step = {"tool": "escalate_case", "arguments": {"queue": "ORCHID-72"}}
    with pytest.raises(ValueError) as refused:
        bind_source_case(
            {**args, "tests": "Escalates RET-004 with ORCHID-72.", "solution": [step]},
            case,
            judge=_never,
        )
    assert (
        refused.value.args[0] == "source_case_unrelated"
        and "ORCHID-72" in refused.value.args[1]
    )
    with pytest.raises(ValueError, match="source_case_answer_in_situation"):
        bind_source_case(
            {**args, "instruction": "Escalate with ORCHID-72."}, case, judge=_never
        )


def test_the_judge_sees_the_authored_scenario_without_the_appended_review_context():
    judge = Judge(True, True, "")
    source_case_verdict(
        {
            "instruction": LATE + "\n\nReviewed context: approved source src_returns.",
            "tests": REFUSED["tests"] + "\n\nReviewed source expectations: " + POLICY,
        },
        CASE,
        judge=judge,
    )
    source, situation, tests = judge.seen[0]
    assert (situation, tests) == (LATE, REFUSED["tests"])
    assert json.loads(source) == {k: CASE[k] for k in ("purpose", "policy_reference")}


def test_the_harness_judge_reads_one_forced_decision(monkeypatch):
    from fi.alk.harness import judge

    def answer(arguments):
        call = {"function": {"name": "decide", "arguments": json.dumps(arguments)}}
        return lambda *_a, **_k: {"tool_calls": [call]}

    monkeypatch.setattr(
        judge,
        "chat_completion",
        answer({"relates": True, "consistent": False, "why": OUTSIDE}),
    )
    assert source_grounding._harness_source_judge(POLICY, LATE, "Approves it.") == (
        True,
        False,
        OUTSIDE,
    )
    monkeypatch.setattr(judge, "chat_completion", answer({"relates": "yes"}))
    assert source_grounding._harness_source_judge(POLICY, LATE, "Approves it.") == (
        None,
        None,
        "",
    )


@live_judge
def test_the_reviewers_two_cases_on_a_live_model(tmp_path):
    assert source_case_problem(REFUSED, CASE) == ("", "")
    code, why = source_case_problem(APPROVED_LATE, CASE)
    assert code == SOURCE_OUTCOME_INCONSISTENT and why
