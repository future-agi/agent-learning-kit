"""Tests for RW-1: optional graded ``Decision.score`` in ``terminal_verdict``."""

from __future__ import annotations

import math

import pytest

from fi.alk.harness.terminal_verdict import (
    REWARD_FAIL,
    REWARD_PASS,
    Decision,
    Status,
    reward_for,
)


def test_score_none_preserves_binary_behaviour() -> None:
    assert reward_for(Decision(status=Status.PASSED)) == REWARD_PASS
    assert reward_for(Decision(status=Status.FAILED)) == REWARD_FAIL
    assert reward_for(Decision(status=Status.ERRORED, failure_code="judge_undecided")) is None


def test_graded_score_returned_for_passed_and_failed() -> None:
    assert reward_for(Decision(status=Status.PASSED, score=0.875)) == pytest.approx(0.875)
    assert reward_for(Decision(status=Status.FAILED, score=0.35)) == pytest.approx(0.35)
    assert reward_for(Decision(status=Status.FAILED, score=0.0)) == 0.0
    assert reward_for(Decision(status=Status.PASSED, score=1.0)) == 1.0


def test_errored_never_returns_score() -> None:
    # INV-1: an operational fault never emits a numeric training label even if score is set.
    decision = Decision(status=Status.ERRORED, failure_code="evidence_unmeasured", score=0.9)
    assert reward_for(decision) is None


def test_out_of_range_score_clamps() -> None:
    assert reward_for(Decision(status=Status.PASSED, score=1.5)) == 1.0
    assert reward_for(Decision(status=Status.FAILED, score=-0.25)) == 0.0


def test_non_finite_score_returns_none() -> None:
    assert reward_for(Decision(status=Status.PASSED, score=float("nan"))) is None
    assert reward_for(Decision(status=Status.FAILED, score=math.nan)) is None
    assert reward_for(Decision(status=Status.PASSED, score=float("inf"))) is None
    assert reward_for(Decision(status=Status.FAILED, score=float("-inf"))) is None
