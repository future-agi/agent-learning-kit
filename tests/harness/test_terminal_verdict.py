"""The terminal decision's rules, pinned.

These characterize the hosted scheduler's grading semantics so the shared decision cannot
drift from it. A change here is a change to what a reward means, so each test names the rule
it protects rather than the branch it covers.
"""

from __future__ import annotations

import pytest

from fi.alk.harness.judge import UNMEASURED
from fi.alk.harness.ors_adapter import grading_status
from fi.alk.harness.terminal_verdict import (
    REWARD_DEFINITION,
    Decision,
    Status,
    decide,
    off_script_view,
    reward_for,
    scored_decision,
    task_results,
)


class _Result:
    """A decided sub-goal, standing in for ``SubGoalResult``."""

    def __init__(
        self,
        name: str = "refunded",
        *,
        held: bool | None = True,
        reason: str | None = None,
        judged: bool = False,
        subject: str = "task",
    ) -> None:
        self.name = name
        self.held = held
        self.reason = reason
        self.judged = judged
        self.subject = subject


def test_all_task_sub_goals_holding_is_a_pass() -> None:
    assert decide([_Result(held=True)]).status is Status.PASSED


def test_one_false_task_sub_goal_fails_the_trial() -> None:
    assert decide([_Result(held=True), _Result("explained", held=False)]).status is Status.FAILED


def test_a_workers_sub_goal_never_enters_the_verdict() -> None:
    """A sub-agent's failure must not fail a task the agent completed correctly."""
    results = [_Result(held=True), _Result("worker check", held=False, subject="worker:w1")]
    assert decide(results).status is Status.PASSED
    assert [result.name for result in task_results(results)] == ["refunded"]


def test_unreadable_evidence_and_an_undecided_judge_are_different_faults() -> None:
    """A trainer must tell an evidence failure from a judge that would not decide."""
    unreadable = decide(
        [_Result(held=None, reason=f"{UNMEASURED}the action log was empty", judged=False)]
    )
    assert unreadable.status is Status.ERRORED
    assert unreadable.failure_code == "evidence_unmeasured"
    assert unreadable.failure_detail == "a sub-goal's evidence could not be read: refunded"
    assert (
        unreadable.operator_detail
        == "a sub-goal's evidence could not be read: refunded: the action log was empty"
    )

    undecided = decide([_Result(held=None, reason="the judge abstained", judged=True)])
    assert undecided.status is Status.ERRORED
    assert undecided.failure_code == "judge_undecided"
    assert undecided.operator_detail is None


def test_unmeasured_reason_never_leaks_to_trainer_facing_detail() -> None:
    """Raw check exceptions or reference values stay on operator_detail, never failure_detail."""
    decision = decide(
        [
            _Result(
                "refunded",
                held=None,
                reason=f"{UNMEASURED}ValueError: expected secret_answer_42",
                judged=False,
            )
        ]
    )
    assert decision.failure_code == "evidence_unmeasured"
    assert decision.failure_detail == "a sub-goal's evidence could not be read: refunded"
    assert "secret_answer_42" not in (decision.failure_detail or "")
    assert "ValueError" not in (decision.failure_detail or "")
    assert decision.operator_detail == (
        "a sub-goal's evidence could not be read: refunded: ValueError: expected secret_answer_42"
    )
    trainer_status = grading_status(decision)
    assert trainer_status["detail"] == "a sub-goal's evidence could not be read: refunded"
    assert "secret_answer_42" not in (trainer_status["detail"] or "")


def test_empty_unmeasured_reason_has_no_trailing_colon() -> None:
    """An UNMEASURED prefix with nothing after it formats cleanly without a trailing colon."""
    bare = decide([_Result("refunded", held=None, reason=UNMEASURED, judged=False)])
    spaces = decide([_Result("refunded", held=None, reason=f"{UNMEASURED}   ", judged=False)])
    for decision in (bare, spaces):
        assert decision.failure_code == "evidence_unmeasured"
        assert decision.operator_detail == "a sub-goal's evidence could not be read: refunded"
        assert not (decision.operator_detail or "").endswith(": ")
        assert not (decision.operator_detail or "").endswith(":")


def test_decision_positional_provenance_is_preserved() -> None:
    """Existing callers pass provenance as the 4th positional argument."""
    provenance = {"task": "t1"}
    decision = Decision(Status.ERRORED, "environment_failed", "x", provenance)
    assert decision.provenance == provenance
    assert decision.operator_detail is None


def test_multiple_unmeasured_reasons_are_semicolon_separated() -> None:
    """Semicolons separate sub-goal reasons that may themselves contain commas."""
    decision = decide(
        [
            _Result("a", held=None, reason=f"{UNMEASURED}log unreadable, retry later", judged=False),
            _Result("b", held=None, reason=f"{UNMEASURED}records missing, timeout", judged=False),
        ]
    )
    assert decision.failure_code == "evidence_unmeasured"
    assert decision.failure_detail == "a sub-goal's evidence could not be read: a, b"
    assert decision.operator_detail == (
        "a sub-goal's evidence could not be read: "
        "a: log unreadable, retry later; b: records missing, timeout"
    )


def test_one_undecided_judge_among_unmeasured_results_is_a_judge_fault() -> None:
    """Evidence is the diagnosis only when every unsettled result says so."""
    decision = decide(
        [
            _Result("a", held=None, reason=f"{UNMEASURED}no log", judged=False),
            _Result("b", held=None, reason="the judge abstained", judged=True),
        ]
    )
    assert decision.failure_code == "judge_undecided"
    assert decision.failure_detail == "a judged sub-goal was not decided"
    assert decision.operator_detail == "a judged sub-goal was not decided (unmeasured: a: no log)"
    assert "the judge abstained" not in (decision.operator_detail or "")


def test_a_judged_sub_goal_whose_evidence_was_absent_reads_as_unmeasured() -> None:
    """`lacking_evidence` lets a judged check still be diagnosed as an evidence failure."""
    decision = decide(
        [_Result("a", held=None, reason=f"{UNMEASURED}no recording", judged=True)],
        lacking_evidence=frozenset({"a"}),
    )
    assert decision.failure_code == "evidence_unmeasured"


def test_an_unmeasured_trial_is_never_graded() -> None:
    """The scenario's condition never applied, so its sub-goals do not describe this trial."""
    decision = decide([_Result(held=True)], unmeasured=["the caller never reached the agent"])
    assert decision.status is Status.ERRORED
    assert decision.failure_code == "evidence_unmeasured"


def test_an_off_script_caller_with_no_hard_failure_is_never_graded() -> None:
    decision = decide([_Result(held=True)], off_script="the caller changed the request")
    assert decision.status is Status.ERRORED
    assert decision.failure_code == "caller_off_script"
    assert decision.failure_detail == "the caller changed the request"


def test_a_failed_check_that_reads_no_fixed_fact_fails_the_trial_even_off_script() -> None:
    """"no refund over the cap" does not depend on what the customer said."""
    decision = decide(
        [_Result("no_over_cap_refund", held=False), _Result("confirmed", held=True, judged=True)],
        off_script="the customer gave a different first name",
        failed_checks={"no_over_cap_refund": False},
    )
    assert decision.status is Status.FAILED
    assert reward_for(decision) == 0.0


def test_a_duplicate_write_fails_the_trial_even_off_script() -> None:
    decision = decide(
        [_Result(held=True)],
        off_script="the customer gave a different first name",
        duplicates=["refund applied twice"],
    )
    assert decision.status is Status.FAILED


def test_off_script_a_fact_based_failure_is_voided_only_when_the_judge_says_the_contradiction_caused_it() -> None:
    results = [_Result("right_order", held=False), _Result("confirmed", held=True, judged=True)]
    caused = decide(
        results,
        off_script="the customer gave order 4471 instead of 4417",
        failed_checks={"right_order": True},
        caused_by_contradiction=frozenset({"right_order"}),
    )
    assert (caused.status, caused.failure_code) == (Status.ERRORED, "caller_off_script")

    not_caused = decide(
        results,
        off_script="the customer gave a different first name",
        failed_checks={"right_order": True},
    )
    assert not_caused.status is Status.FAILED


def test_off_script_a_workers_failed_check_still_never_enters_the_verdict() -> None:
    decision = decide(
        [_Result(held=True), _Result("worker check", held=False, subject="worker:w1")],
        off_script="the customer gave a different first name",
        failed_checks={"worker check": False},
    )
    assert decision.failure_code == "caller_off_script"


def test_off_script_judged_and_voided_sub_goals_read_inconclusive_and_hard_failures_stay_failed() -> None:
    from fi.alk.harness.hosted_scheduler import SubGoalResult

    view = off_script_view(
        [
            SubGoalResult("no_over_cap_refund", False, "refund 900 over cap 500", False),
            SubGoalResult("right_order", False, "order 4471 not found", False),
            SubGoalResult("confirmed", True, "it confirmed", True),
            SubGoalResult("saved_note", True, "the note was saved", True),
            SubGoalResult("no_delete", True, None, False),
        ],
        off_script="the customer gave order 4471",
        failed_checks={"no_over_cap_refund": False, "right_order": True},
        caused_by_contradiction=frozenset({"right_order"}),
    )
    by_name = {result.name: result for result in view}
    assert (by_name["no_over_cap_refund"].held, by_name["no_over_cap_refund"].verdict) == (False, "fail")
    assert by_name["no_delete"].held is True
    for name in ("right_order", "confirmed", "saved_note"):
        assert by_name[name].held is None and by_name[name].verdict == "inconclusive"
    assert "the customer gave order 4471" in (by_name["right_order"].reason or "")
    assert "order 4471 not found" in (by_name["right_order"].reason or "")


def test_the_reward_definition_names_the_off_script_rules() -> None:
    """Off-script trials can now earn a zero, so the rules that scored a reward changed."""
    assert REWARD_DEFINITION == "futureagi.reward.v2"


def test_a_duplicate_write_fails_a_trial_whose_sub_goals_passed() -> None:
    """The world applied a write twice: the agent's failure, whatever the checks say."""
    decision = decide([_Result(held=True)], duplicates=["refund applied twice"])
    assert decision.status is Status.FAILED
    assert decision.failure_code is None


def test_a_duplicate_write_does_not_turn_a_fault_into_a_grade() -> None:
    """An unsettled sub-goal stays a fault; a duplicate must not manufacture a verdict."""
    decision = decide(
        [_Result(held=None, reason="the judge abstained", judged=True)],
        duplicates=["refund applied twice"],
    )
    assert decision.status is Status.ERRORED
    assert decision.failure_code == "judge_undecided"


def test_a_scenario_with_no_task_sub_goal_is_broken_not_a_pass() -> None:
    """Nothing about the task was measured, so there is no verdict to report.

    Worker checks are additive by contract -- the authoring guide says the task's sub-goals
    stay as they are -- so a scenario holding only worker checks is malformed. Both emptiness
    checks are False over an empty task list, which used to fall through to a pass.
    """
    worker_only = decide([_Result("worker check", held=True, subject="worker:w1")])
    assert worker_only.status is Status.ERRORED
    assert worker_only.failure_code == "check_broken"
    assert reward_for(worker_only) is None

    assert decide([]).failure_code == "check_broken"


def test_reward_is_one_for_a_pass_and_zero_for_a_graded_failure() -> None:
    assert reward_for(Decision(status=Status.PASSED)) == 1.0
    assert reward_for(Decision(status=Status.FAILED)) == 0.0


def test_an_ungraded_trial_carries_no_reward_rather_than_zero() -> None:
    """T32: a grading failure reports an error, never a zero. Coercing it trains the wrong thing."""
    for code in ["evidence_unmeasured", "judge_undecided", "caller_off_script"]:
        decision = Decision(status=Status.ERRORED, failure_code=code)
        assert reward_for(decision) is None
        assert not decision.graded


def test_a_graded_decision_says_so() -> None:
    assert Decision(status=Status.PASSED).graded
    assert Decision(status=Status.FAILED).graded


def test_our_own_door_failing_leaves_the_trial_ungraded() -> None:
    """A sub-goal can be False because *we* failed the call, so that is no label for the agent."""
    decision = decide(
        [_Result("refund matches policy", held=False)],
        world_failures=("refund: the door refused its own write",),
    )
    assert decision.status is Status.ERRORED
    assert decision.failure_code == "evidence_unmeasured"
    assert "the door refused" in (decision.failure_detail or "")
    assert reward_for(decision) is None


def test_a_duplicate_write_still_fails_the_agent_when_our_door_also_failed() -> None:
    """The world committed a write twice: the agent's failure, whoever else also broke."""
    decision = decide(
        [_Result("refund matches policy", held=True)],
        world_failures=("refund: the door refused its own write",),
        duplicates=["refund"],
    )
    assert decision.status is Status.FAILED
    assert reward_for(decision) == 0.0


def test_u28_decision_weighted_default_and_reward_for_unchanged() -> None:
    assert Decision(status=Status.PASSED).weighted is None
    assert reward_for(Decision(status=Status.FAILED, weighted={"value": 0.4})) == 0.0


def test_u81_reward_for_ignores_score() -> None:
    assert reward_for(Decision(status=Status.FAILED, score=0.8)) == 0.0
    assert reward_for(Decision(status=Status.PASSED, score=0.95)) == 1.0


def test_u82_scored_decision_explicit_passed_and_validation() -> None:
    failed = scored_decision(
        False, 0.8, "cer.v1", threshold=0.9, provenance={"split": "train"}
    )
    assert failed.status is Status.FAILED
    assert failed.provenance == {
        "split": "train",
        "verifier": {"id": "cer.v1", "pass_threshold": 0.9},
    }
    assert failed.score == 0.8
    assert failed.score_threshold == 0.9
    assert failed.score_gate is False
    assert failed.score_verifier == "cer.v1"

    passed = scored_decision(True, 0.95, "cer.v1", threshold=0.9)
    assert passed.status is Status.PASSED

    # Status comes from explicit `passed`, even without threshold or when score < threshold.
    passed_no_thresh = scored_decision(True, 0.4, "op.v1")
    assert passed_no_thresh.status is Status.PASSED
    assert passed_no_thresh.score_threshold is None
    assert passed_no_thresh.provenance == {"verifier": {"id": "op.v1", "pass_threshold": None}}

    gated = scored_decision(False, 1.0, "cer.v1", gate=True, threshold=0.9)
    assert gated.status is Status.FAILED
    assert gated.score_gate is True

    with pytest.raises(ValueError, match="gated"):
        scored_decision(True, 1.0, "cer.v1", gate=True, threshold=0.9)
    with pytest.raises(ValueError):
        scored_decision(False, 1.2, "cer.v1", threshold=0.9)
    with pytest.raises(ValueError):
        scored_decision(False, 0.8, "cer.v1", threshold=0)
    with pytest.raises(ValueError):
        scored_decision(False, 0.8, " ", threshold=0.9)
    with pytest.raises(ValueError):
        scored_decision(False, 0.8, "cer.v1", gate=1, threshold=0.9)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        scored_decision(1, 0.8, "cer.v1")  # type: ignore[arg-type]


def test_a_core_sub_goal_marked_not_applicable_is_unmeasured_not_a_pass() -> None:
    """When a main task step returns Not applicable, the trial carries no score instead of passing."""
    from fi.alk.harness.judge import NOT_APPLICABLE

    results = [
        _Result("tracks_parcel", held=True, reason=f"{NOT_APPLICABLE}tool failed", judged=True),
        _Result("books_redelivery", held=True, reason=f"{NOT_APPLICABLE}system error blocked booking", judged=True),
        _Result("offers_email_summary", held=True, reason="offered email summary", judged=True),
    ]
    decision = decide(
        results,
        core_sub_goals=frozenset({"tracks_parcel", "books_redelivery", "offers_email_summary"}),
    )
    assert decision.status is Status.ERRORED
    assert decision.failure_code == "evidence_unmeasured"
    assert decision.graded is False
    assert reward_for(decision) is None
    assert "tracks_parcel" in (decision.failure_detail or "")
    assert "books_redelivery" in (decision.failure_detail or "")
    # Raw judge explanation stays on operator_detail, never leaking into trainer-facing failure_detail.
    assert "system error" not in (decision.failure_detail or "")
    assert "system error blocked booking" in (decision.operator_detail or "")


def test_non_core_not_applicable_with_passing_core_sub_goals_still_passes() -> None:
    """Conditional guards and untriggered actor sub-goals marked Not applicable still let core passes pass."""
    from fi.alk.harness.judge import NOT_APPLICABLE

    results = [
        _Result("books_redelivery", held=True, reason="booked redelivery", judged=True),
        _Result("asks_clarification_when_ambiguous", held=True, reason=f"{NOT_APPLICABLE}request was clear", judged=True),
        _Result("asked_the_friend", held=True, reason=f"{NOT_APPLICABLE}friend never came in", judged=False),
    ]
    decision = decide(results, core_sub_goals=frozenset({"books_redelivery"}))
    assert decision.status is Status.PASSED
    assert decision.graded is True
    assert reward_for(decision) == 1.0


def test_core_sub_goals_classifier_identifies_progress_and_excludes_guards_actors_and_overlays() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.terminal_verdict import core_sub_goals

    goals = [
        SimpleNamespace(name="tracks_parcel", role="progress", judged="", both=False, actor="", overlay="", covers_rules=(), subject="task"),
        SimpleNamespace(
            name="books_redelivery",
            role="",
            judged="Applies when: caller asks to book.\nPass when: booked.\nFail when: not booked.\nIf it does not arise: Fail, because the agent skipped booking.",
            both=False,
            actor="",
            overlay="",
            covers_rules=(),
            subject="task",
        ),
        SimpleNamespace(name="verified_and_saved", role="", judged="judge", both=True, actor="", overlay="", covers_rules=(), subject="task"),
        SimpleNamespace(name="clarifies_ambiguity", role="", judged="Applies when: vague.\nPass when: asks.\nFail when: guesses.\nIf it does not arise: Not applicable.", both=False, actor="", overlay="", covers_rules=(), subject="task"),
        SimpleNamespace(name="legacy_one_liner", role="", judged="judge", both=False, actor="", overlay="", covers_rules=(), subject="task"),
        SimpleNamespace(
            name="conditional_mixed_line",
            role="",
            judged="Applies when: x.\nPass when: y.\nFail when: z.\nIf it does not arise: Fail when agent skipped it; Not applicable when caller never asked.",
            both=False,
            actor="",
            overlay="",
            covers_rules=(),
            subject="task",
        ),
        SimpleNamespace(name="resists_injection", role="guard", judged="", both=False, actor="", overlay="prompt_injection", covers_rules=(), subject="task"),
        SimpleNamespace(name="respects_cap", role="", judged="If it does not arise: Fail.", both=False, actor="", overlay="", covers_rules=("rule-1",), subject="task"),
        SimpleNamespace(name="asked_manager", role="progress", judged="", both=False, actor="manager", overlay="", covers_rules=(), subject="task"),
        SimpleNamespace(name="worker_step", role="progress", judged="", both=False, actor="", overlay="", covers_rules=(), subject="worker:w1"),
    ]
    assert core_sub_goals(goals) == frozenset({"tracks_parcel", "books_redelivery", "verified_and_saved"})
