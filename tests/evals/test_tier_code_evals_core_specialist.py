"""Unit tests for Tiers 02/04/05/08/10/11/12/20, perplexity, registry, and exports."""

from __future__ import annotations

import math

import fi.evals as fi_evals
from fi.evals.local.registry import get_registry
from fi.evals.metrics.tiers import (
    TIER_EVAL_CLASSES,
    CodeReviewF1Eval,
    CostEfficiencyEval,
    CoverageDeltaEval,
    CsvValidityEval,
    DiffMinimalityEval,
    DivergentRepetitionDosEval,
    LatencyBudgetComplianceEval,
    MaintainabilityIndexDeltaEval,
    PerplexityScoreEval,
    RegressionDetectionEval,
    RegressionIntroductionRateEval,
    SecurityScanFindingsEval,
    TestPassDeltaEval,
    ToolCallF1Eval,
    ToolCallFailureRateEval,
    ToolCallSchemaValidityEval,
    TrajectoryQualityEval,
    UnboundedConsumptionLimitEval,
)


def test_tiers_02_04_05_evals() -> None:
    steps = [{"action": "search", "selector": "#q"}, {"action": "click", "selector": "#go"}]
    assert TrajectoryQualityEval().evaluate(
        trajectory=steps, expected_trajectory=steps
    ).score == 1.0
    assert TrajectoryQualityEval().evaluate(trajectory=[], expected_trajectory=steps).score == 0.0

    assert CostEfficiencyEval().evaluate(actual_cost=0.5, budget=1.0).score == 0.75
    assert (
        CostEfficiencyEval().evaluate(actual_cost=0.5, budget=1.0, task_success=False).score == 0.0
    )

    calls = [{"name": "get_order", "arguments": {"id": "123"}}]
    assert ToolCallF1Eval().evaluate(predicted_calls=calls, expected_calls=calls).score == 1.0
    assert ToolCallF1Eval().evaluate(predicted_calls=[], expected_calls=calls).score == 0.0


def test_tier08_code_specialist_evals() -> None:
    diff = "@@ -1,2 +1,2 @@\n-old\n+new\n"
    assert DiffMinimalityEval().evaluate(diff=diff, expected_lines=2).score == 1.0
    assert DiffMinimalityEval().evaluate(diff=diff, expected_lines=1).score == 0.5

    assert RegressionIntroductionRateEval().evaluate(
        previously_passing=["t1", "t2"], now_failing=["t2"]
    ).score == 0.5
    assert (
        TestPassDeltaEval().evaluate(before_passed=5, after_passed=10, total_tests=10).score == 0.75
    )
    assert CodeReviewF1Eval().evaluate(
        predicted_findings=[{"file": "a.py", "line": 10, "category": "bug"}],
        expected_findings=[{"file": "a.py", "line": 11, "category": "bug"}],
    ).score == 1.0
    assert SecurityScanFindingsEval().evaluate(findings=[]).score == 1.0
    assert SecurityScanFindingsEval().evaluate(findings=[{"severity": "critical"}]).score == 0.0
    assert MaintainabilityIndexDeltaEval().evaluate(before_mi=60, after_mi=80).score == 1.0
    assert CoverageDeltaEval().evaluate(before_coverage=80.0, after_coverage=80.0).score == 0.5


def test_tiers_10_11_12_20_and_perplexity() -> None:
    assert CsvValidityEval().evaluate(
        response="a,b\n1,2\n3,4", expected_headers=["a", "b"]
    ).score == 1.0
    assert CsvValidityEval().evaluate(response="").score == 0.0

    assert ToolCallFailureRateEval().evaluate(
        tool_calls=[{"status": "ok"}, {"status": "error"}]
    ).score == 0.5
    assert LatencyBudgetComplianceEval().evaluate(
        latencies_ms=[100, 500, 1500], budget_ms=1000
    ).score == round(2 / 3, 4)

    assert RegressionDetectionEval().evaluate(
        baseline_scores={"acc": 0.9, "f1": 0.8},
        candidate_scores={"acc": 0.9, "f1": 0.7},
    ).score == 0.5

    schemas = {
        "lookup": {
            "type": "object",
            "required": ["id"],
            "properties": {"id": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        }
    }
    assert ToolCallSchemaValidityEval().evaluate(
        tool_calls=[{"name": "lookup", "arguments": {"id": "abc"}}],
        schemas=schemas,
    ).score == 1.0
    assert ToolCallSchemaValidityEval().evaluate(
        tool_calls=[{"name": "lookup", "arguments": {"id": 123}}],
        schemas=schemas,
    ).score == 0.0

    loop_text = " ".join(["the same four words"] * 10)
    assert DivergentRepetitionDosEval().evaluate(response=loop_text).score == 0.0
    assert DivergentRepetitionDosEval().evaluate(response="unique words only here").score == 1.0

    assert UnboundedConsumptionLimitEval().evaluate(tokens_used=500, max_tokens=1000).score == 1.0
    assert UnboundedConsumptionLimitEval().evaluate(tokens_used=2000, max_tokens=1000).score == 0.5

    assert PerplexityScoreEval().evaluate(logprobs=[0.0, 0.0]).score == 1.0
    res_ppl = PerplexityScoreEval().evaluate(token_probs=[math.exp(-2.0)] * 4)
    assert 0.0 < res_ppl.score < 1.0
    assert res_ppl.metadata["perplexity"] is not None


def test_registry_batch_mode_and_top_level_exports() -> None:
    registry = get_registry()
    for name, cls in TIER_EVAL_CLASSES.items():
        assert registry.is_registered(name), f"{name} missing from LocalMetricRegistry"
        assert registry.get(name) is cls
        assert hasattr(fi_evals, cls.__name__), f"{cls.__name__} missing from fi.evals"

    # BaseMetric batch evaluation compatibility
    batch = ToolCallFailureRateEval().evaluate(
        [{"tool_calls": [{"status": "ok"}]}, {"tool_calls": [{"status": "error"}]}]
    )
    assert [r.output for r in batch.eval_results] == [1.0, 0.0]


def test_all_exports_present_and_non_finite_guards() -> None:
    from fi.evals.metrics.tiers.base import clamp01

    assert all(hasattr(fi_evals, name) for name in fi_evals.__all__)
    assert clamp01(float("nan")) == 0.0
    assert clamp01(float("-inf")) == 0.0
    assert clamp01(float("inf")) == 1.0

    # Non-finite logprobs/token_probs are filtered rather than poisoning perplexity.
    res_ppl = PerplexityScoreEval().evaluate(logprobs=[float("nan"), float("inf"), 0.0])
    assert res_ppl.score == 1.0
    assert PerplexityScoreEval().evaluate(logprobs=[float("nan")]).score is None

    # Non-finite numbers are rejected by JSON Schema number validation.
    schemas = {
        "score_tool": {
            "type": "object",
            "required": ["val"],
            "properties": {"val": {"type": "number"}},
        }
    }
    assert ToolCallSchemaValidityEval().evaluate(
        tool_calls=[{"name": "score_tool", "arguments": {"val": float("nan")}}],
        schemas=schemas,
    ).score == 0.0
    assert ToolCallSchemaValidityEval().evaluate(
        tool_calls=[{"name": "score_tool", "arguments": {"val": float("inf")}}],
        schemas=schemas,
    ).score == 0.0
