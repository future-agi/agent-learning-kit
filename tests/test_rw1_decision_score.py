"""Tests for RW-1 / #952: ``Decision.score`` under binary ``futureagi.reward.v2`` and opt-in ``weighted_block``."""

from __future__ import annotations

import math

import pytest

from fi.alk.harness.ors_adapter import weighted_block
from fi.alk.harness.reward_weighting import (
    SCORE_INVALID,
    TRAIN_ONLY,
    WEIGHTED_REWARD_DEFINITION,
    scored_reward,
)
from fi.alk.harness.terminal_verdict import (
    REWARD_DEFINITION,
    REWARD_FAIL,
    REWARD_PASS,
    Decision,
    Status,
    reward_for,
    scored_decision,
)


def test_score_none_preserves_binary_behaviour() -> None:
    assert REWARD_DEFINITION == "futureagi.reward.v2"
    assert reward_for(Decision(status=Status.PASSED)) == REWARD_PASS
    assert reward_for(Decision(status=Status.FAILED)) == REWARD_FAIL
    assert reward_for(Decision(status=Status.ERRORED, failure_code="judge_undecided")) is None


def test_official_reward_for_stays_binary_while_weighted_block_is_continuous() -> None:
    d_pass = scored_decision(
        True, 0.875, verifier="rw1.v1", provenance={"split": "train"}
    )
    d_fail = scored_decision(
        False, 0.35, verifier="rw1.v1", provenance={"split": "train"}
    )
    d_zero = scored_decision(
        False, 0.0, verifier="rw1.v1", provenance={"split": "train"}
    )
    d_one = scored_decision(
        True, 1.0, verifier="rw1.v1", provenance={"split": "train"}
    )

    # Official reward_for is strictly binary under futureagi.reward.v2.
    assert reward_for(d_pass) == REWARD_PASS
    assert reward_for(d_fail) == REWARD_FAIL
    assert reward_for(d_zero) == REWARD_FAIL
    assert reward_for(d_one) == REWARD_PASS

    # Opt-in training weighted_block returns continuous scored_reward on train split.
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, d_pass) == scored_reward(
        passed=True, score=0.875, verifier="rw1.v1"
    )
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, d_fail) == scored_reward(
        passed=False, score=0.35, verifier="rw1.v1"
    )
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, d_zero)["value"] == 0.0
    assert weighted_block(WEIGHTED_REWARD_DEFINITION, d_one)["value"] == 1.0

    # Blind test split never gets a weighted value.
    d_test = scored_decision(
        True, 0.875, verifier="rw1.v1", provenance={"split": "test"}
    )
    assert reward_for(d_test) == REWARD_PASS
    block_test = weighted_block(WEIGHTED_REWARD_DEFINITION, d_test)
    assert block_test["value"] is None
    assert block_test["reason"] == TRAIN_ONLY


def test_errored_never_returns_score() -> None:
    # INV-1: an operational fault never emits a numeric training label even if score is set.
    decision = Decision(status=Status.ERRORED, failure_code="evidence_unmeasured", score=0.9)
    assert reward_for(decision) is None
    block = weighted_block(WEIGHTED_REWARD_DEFINITION, decision)
    assert block is not None and block["value"] is None


def test_out_of_range_and_non_finite_scores_rejected_by_scored_decision_and_weighted_block() -> None:
    for bad in (1.5, -0.25, float("nan"), math.nan, float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            scored_decision(True, bad, verifier="rw1.v1")
        raw = Decision(
            status=Status.FAILED,
            score=bad,
            score_verifier="rw1.v1",
            provenance={"split": "train"},
        )
        # Official reward_for ignores Decision.score completely.
        assert reward_for(raw) == REWARD_FAIL
        block = weighted_block(WEIGHTED_REWARD_DEFINITION, raw)
        assert block is not None and block["value"] is None
        assert block["reason"] == SCORE_INVALID
