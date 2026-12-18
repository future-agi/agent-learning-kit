"""Grading errors are tracked separately from agent conduct failures."""

from __future__ import annotations

import json

from fi.alk.harness.platform import evaluations_of, result_of
from fi.alk.harness.run.grade import Judgement, Result, as_json, checkpoints, summarise


def test_grading_error_excluded_from_conduct_failures_and_fails_closed() -> None:
    err = Judgement(
        claim="Did the agent confirm the order?",
        kind="confirmation",
        holds=False,
        why="Evaluator request timed out",
        grading_error=True,
    )
    result = Result(
        scenario="confirm_order",
        conduct=[err],
        checkpoints=checkpoints([], [err]),
    )

    assert result.conduct_failures == []
    assert result.grading_failures == [err]
    assert not result.passed


def test_genuine_conduct_failure_remains_in_conduct_failures() -> None:
    passed = Judgement(
        claim="Did the agent greet politely?",
        kind="greeting",
        holds=True,
        why="Polite greeting.",
    )
    failed = Judgement(
        claim="Did the agent verify identity?",
        kind="identity",
        holds=False,
        why="Skipped verification.",
    )
    errored = Judgement(
        claim="Did the agent confirm the refund?",
        kind="refund_confirmation",
        holds=False,
        why="Judge returned invalid response.",
        grading_error=True,
    )
    unmeasured = Judgement(
        claim="Did the agent follow instructions?",
        kind="instructions",
        holds=False,
        why="No instructions provided.",
        unmeasured="no_instructions",
    )
    conduct = [passed, failed, errored, unmeasured]
    result = Result(
        scenario="mixed_judgements",
        conduct=conduct,
        checkpoints=checkpoints([], conduct),
    )

    assert result.conduct_failures == [failed]
    assert result.grading_failures == [errored]
    assert result.not_measured == [unmeasured]
    assert not result.passed


def test_platform_wire_serialization_preserves_grading_error_and_coverage() -> None:
    passed = Judgement(
        claim="Did the agent greet politely?",
        kind="greeting",
        holds=True,
        why="Polite greeting.",
    )
    errored = Judgement(
        claim="Did the agent confirm the order?",
        kind="confirmation",
        holds=False,
        why="Evaluator unavailable.",
        grading_error=True,
    )
    conduct = [passed, errored]
    result = Result(
        scenario="wire_grading_error",
        conduct=conduct,
        checkpoints=checkpoints([], conduct),
    )

    evals = evaluations_of(result)
    by_name = {item["name"]: item for item in evals}
    assert by_name["confirmation"]["grading_error"] is True
    assert "grading_error" not in by_name["greeting"]

    payload = result_of(result)
    meta = payload["call_metadata"]
    assert meta["harness_passed"] is False
    assert meta["harness_failure_classification"] == "grading_failure"
    assert meta["harness_eval_coverage"]["complete"] is False
    assert meta["harness_eval_coverage"]["executed"] == 1
    assert meta["harness_eval_coverage"]["failed"] == 1
    assert result.conduct_failures == []


def test_summarise_and_as_json_distinguish_grading_errors() -> None:
    err = Judgement(
        claim="Did the agent confirm the order?",
        kind="confirmation",
        holds=False,
        why="Evaluator timed out.",
        grading_error=True,
    )
    result = Result(
        scenario="summary_grading_error",
        conduct=[err],
        checkpoints=checkpoints([], [err]),
    )

    summary = summarise([result])
    assert "grading error (confirmation):" in summary

    serialized = json.loads(as_json([result]))
    assert serialized[0]["passed"] is False
    assert serialized[0]["conduct"][0]["grading_error"] is True
