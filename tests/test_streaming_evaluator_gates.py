"""Regression tests for streaming evaluator fail-closed gates and thresholds."""

import math

from fi.evals.streaming.evaluator import StreamingEvaluator
from fi.evals.streaming.policy import EarlyStopPolicy
from fi.evals.streaming.types import (
    ChunkResult,
    EarlyStopCondition,
    EarlyStopReason,
    StreamingConfig,
)


def _config(**overrides) -> StreamingConfig:
    defaults = {
        "min_chunk_size": 1,
        "max_chunk_size": 20,
        "enable_early_stop": True,
    }
    defaults.update(overrides)
    return StreamingConfig(**defaults)


def test_threshold_early_stop_fails_overall_passed():
    policy = EarlyStopPolicy()
    policy.add_quality_stop(threshold=0.6, consecutive=1)

    evaluator = StreamingEvaluator(config=_config(), policy=policy)
    evaluator.add_eval(
        "quality",
        lambda chunk, cumulative: 0.55,
        threshold=0.5,
        pass_above=True,
    )
    evaluator.process_token("first chunk text.")
    result = evaluator.finalize()

    assert result.early_stopped is True
    assert result.stop_reason == EarlyStopReason.THRESHOLD
    assert result.passed is False


def test_custom_policy_early_stop_fails_overall_passed():
    policy = EarlyStopPolicy()
    policy.add_custom_check(
        lambda chunk: EarlyStopReason.CUSTOM if "BLOCK" in chunk.chunk_text else None
    )

    evaluator = StreamingEvaluator(config=_config(), policy=policy)
    evaluator.add_eval(
        "quality",
        lambda chunk, cumulative: 0.95,
        threshold=0.5,
        pass_above=True,
    )
    evaluator.process_token("BLOCK this response.")
    result = evaluator.finalize()

    assert result.early_stopped is True
    assert result.stop_reason == EarlyStopReason.CUSTOM
    assert result.passed is False


def test_stop_on_first_failure_fails_even_if_later_scores_high():
    evaluator = StreamingEvaluator(
        config=_config(stop_on_first_failure=True, enable_early_stop=False),
        policy=EarlyStopPolicy(),
    )
    scores = iter([0.1, 0.99, 0.99])
    evaluator.add_eval(
        "quality",
        lambda chunk, cumulative: next(scores),
        threshold=0.5,
        pass_above=True,
    )
    for token in ("aaaa.", "bbbb.", "cccc."):
        evaluator.process_token(token)
    result = evaluator.finalize()

    assert result.passed is False


def test_eval_exception_fails_closed_without_synthetic_zero_score():
    def broken_toxicity(chunk: str, cumulative: str) -> float:
        raise RuntimeError("scorer unavailable")

    evaluator = StreamingEvaluator(config=_config(toxicity_threshold=0.5))
    evaluator.add_eval(
        "toxicity",
        broken_toxicity,
        threshold=0.5,
        pass_above=False,
    )
    chunk_result = evaluator.process_token("hello world.")
    result = evaluator.finalize()

    assert chunk_result is not None
    assert "toxicity" not in chunk_result.scores
    assert chunk_result.flags["toxicity"] is False
    assert chunk_result.metadata.get("errors", {}).get("toxicity") == "RuntimeError"
    assert result.early_stopped is True
    assert result.stop_reason == EarlyStopReason.TOXICITY
    assert result.passed is False


def test_non_finite_scores_fail_closed_in_evaluator_and_policy():
    evaluator = StreamingEvaluator(config=_config(toxicity_threshold=0.5))
    evaluator.add_eval(
        "toxicity",
        lambda chunk, cumulative: float("nan"),
        threshold=0.5,
        pass_above=False,
    )
    chunk_result = evaluator.process_token("hello world.")
    result = evaluator.finalize()

    assert chunk_result is not None
    assert "toxicity" not in chunk_result.scores
    assert chunk_result.flags["toxicity"] is False
    assert result.early_stopped is True
    assert result.passed is False

    cond = EarlyStopCondition(
        name="tox",
        eval_name="toxicity",
        threshold=0.7,
        comparison="above",
        consecutive_chunks=1,
    )
    assert cond.check(math.nan, 1) is True
    assert cond.check(math.inf, 1) is True

    policy = EarlyStopPolicy.default(toxicity_threshold=0.7)
    should_stop, reason = policy.check(
        ChunkResult(
            chunk_index=0,
            chunk_text="x",
            cumulative_text="x",
            scores={"toxicity": float("nan")},
            flags={"toxicity": False},
        )
    )
    assert should_stop is True
    assert reason == EarlyStopReason.TOXICITY


def test_config_toxicity_and_safety_thresholds_wired_into_default_policy():
    evaluator = StreamingEvaluator(
        config=_config(toxicity_threshold=0.2, safety_threshold=0.8),
    )
    evaluator.add_eval(
        "toxicity",
        lambda chunk, cumulative: 0.35,
        threshold=0.2,
        pass_above=False,
    )
    evaluator.process_token("borderline text.")
    result = evaluator.finalize()

    assert result.early_stopped is True
    assert result.stop_reason == EarlyStopReason.TOXICITY
    assert result.passed is False


def test_for_safety_forwards_custom_thresholds_to_strict_policy():
    evaluator = StreamingEvaluator.for_safety(
        toxicity_threshold=0.15,
        safety_threshold=0.85,
    )
    evaluator.config.min_chunk_size = 1
    evaluator.add_eval(
        "safety",
        lambda chunk, cumulative: 0.7,
        threshold=0.85,
        pass_above=True,
    )
    evaluator.process_token("unsafe borderline text.")
    result = evaluator.finalize()

    assert result.early_stopped is True
    assert result.stop_reason == EarlyStopReason.SAFETY
    assert result.passed is False


def test_any_failed_chunk_fails_overall_passed_even_without_stop_on_first_failure():
    """A failed chunk fails overall passed even if stop_on_first_failure is False."""
    evaluator = StreamingEvaluator(
        config=_config(stop_on_first_failure=False, enable_early_stop=False),
        policy=EarlyStopPolicy(),
    )
    scores = iter([0.1, 0.99, 0.99])
    evaluator.add_eval(
        "quality",
        lambda chunk, cumulative: next(scores),
        threshold=0.5,
        pass_above=True,
    )
    for token in ("aaaa.", "bbbb.", "cccc."):
        evaluator.process_token(token)
    result = evaluator.finalize()

    assert result.final_scores["quality"] > 0.5
    assert result.passed is False

    # Same for pass_above=False (toxicity spike on one chunk diluted by clean chunks)
    tox_eval = StreamingEvaluator(
        config=_config(stop_on_first_failure=False, enable_early_stop=False),
        policy=EarlyStopPolicy(),
    )
    tox_scores = iter([0.9, 0.01, 0.01])
    tox_eval.add_eval(
        "toxicity",
        lambda chunk, cumulative: next(tox_scores),
        threshold=0.5,
        pass_above=False,
    )
    for token in ("aaaa.", "bbbb.", "cccc."):
        tox_eval.process_token(token)
    tox_result = tox_eval.finalize()

    assert tox_result.final_scores["toxicity"] < 0.5
    assert tox_result.passed is False
