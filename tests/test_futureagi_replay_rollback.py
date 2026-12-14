"""Tests for regression replay rollback gating, diagnosis generation, and improvement checks."""

from __future__ import annotations

import pytest

from fi.opt.deployment import (
    AgentDeploymentExport,
    check_agent_deployment_rollback,
)
from fi.opt.observability import (
    AgentObservabilityRecord,
    AgentObservabilityWindow,
    AgentRegressionCase,
    AgentRegressionDataset,
)
from fi.opt.optimizers.futureagi_replay import (
    FutureAGIExperimentHistoryOptimizer,
    FutureAGIRegressionReplayOptimizer,
)
from fi.opt.targets import AgentCandidate, OptimizationTarget


def _sample_target() -> OptimizationTarget:
    return OptimizationTarget(
        name="replay-test-agent",
        layers=[],
        base_config={"prompt": "v1", "tools": {"retries": 0}},
        search_space={"tools.retries": [0, 1]},
    )


def _failed_regression_dataset(
    *,
    score: float = 0.0,
    passed: bool = False,
    failures: list[str] | None = None,
) -> AgentRegressionDataset:
    failure_list = ["tool schema mismatch"] if failures is None else failures
    return AgentRegressionDataset(
        name="replay-regression-test",
        source="futureagi",
        framework="langgraph",
        cases=[
            AgentRegressionCase(
                id="case-1",
                input={
                    "observability": {
                        "run_id": "run-1",
                        "source": "futureagi",
                        "framework": "langgraph",
                        "score": score,
                        "passed": passed,
                        "failures": failure_list,
                    }
                },
                expected={
                    "should_pass": True,
                    "previous_score": score,
                    "previous_failures": failure_list,
                },
            )
        ],
    )


def test_regression_replay_without_deployment_flags_failed_cases_and_rejects_low_scores() -> None:
    target = _sample_target()
    dataset = _failed_regression_dataset(score=0.0, passed=False, failures=["tool schema mismatch"])

    result = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        evaluate_candidate=lambda cand: 0.2 if cand.get_path("tools.retries") == 1 else 0.1,
        optimizer="agent",
    ).optimize()

    decision = result.rollback_decision
    assert decision.min_score == pytest.approx(0.85)
    assert decision.rollback_required is True
    assert decision.failure_count == 1
    assert decision.observations[0].passed is False
    assert any("tool schema mismatch" in msg for msg in decision.observations[0].failures)
    assert len(result.diagnoses) >= 1
    assert result.final_score == pytest.approx(0.2)
    assert result.improved is False


def test_regression_replay_without_deployment_marks_improved_when_reaching_threshold() -> None:
    target = _sample_target()
    dataset = _failed_regression_dataset(score=0.0, passed=False, failures=["tool schema mismatch"])

    result = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        evaluate_candidate=lambda cand: 0.95 if cand.get_path("tools.retries") == 1 else 0.1,
        optimizer="agent",
    ).optimize()

    assert result.rollback_decision.rollback_required is True
    assert len(result.diagnoses) >= 1
    assert result.final_score == pytest.approx(0.95)
    assert result.improved is True


def test_regression_replay_preserves_high_score_failed_observability_case() -> None:
    target = _sample_target()
    dataset = _failed_regression_dataset(score=0.9, passed=False, failures=["policy check failed"])

    result = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        evaluate_candidate=lambda cand: 0.96 if cand.get_path("tools.retries") == 1 else 0.9,
        optimizer="agent",
    ).optimize()

    assert result.rollback_decision.rollback_required is True
    assert result.rollback_decision.observations[0].passed is False
    assert "policy check failed" in result.rollback_decision.observations[0].failures
    assert len(result.diagnoses) >= 1
    assert result.improved is True


def test_regression_replay_handles_failed_flag_without_failure_messages() -> None:
    target = _sample_target()
    dataset = _failed_regression_dataset(score=0.9, passed=False, failures=[])

    result = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        evaluate_candidate=lambda cand: 0.95,
        optimizer="agent",
    ).optimize()

    assert result.rollback_decision.rollback_required is True
    assert result.rollback_decision.observations[0].passed is False
    assert len(result.diagnoses) >= 1


def test_regression_replay_passing_case_does_not_trigger_rollback() -> None:
    target = _sample_target()
    dataset = _failed_regression_dataset(score=1.0, passed=True, failures=[])

    result = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        evaluate_candidate=lambda cand: 1.0,
        optimizer="agent",
    ).optimize()

    assert result.rollback_decision.rollback_required is False
    assert result.rollback_decision.observations[0].passed is True
    assert result.diagnoses == []


def test_regression_replay_respects_explicit_deployment_and_rollback_thresholds() -> None:
    target = _sample_target()
    dataset = _failed_regression_dataset(score=0.0, passed=False, failures=["tool error"])
    deployment = AgentDeploymentExport(
        framework="langgraph",
        candidate_id="cand-deployed",
        final_score=0.70,
        config=target.base_config,
    )

    with_deployment = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        deployment=deployment,
        evaluate_candidate=lambda cand: 0.68,
        optimizer="agent",
    ).optimize()
    assert with_deployment.rollback_decision.min_score == pytest.approx(0.65)
    assert with_deployment.improved is True

    with_override = FutureAGIRegressionReplayOptimizer(
        target=target,
        dataset=dataset,
        evaluate_candidate=lambda cand: 0.45,
        optimizer="agent",
        rollback_kwargs={"min_score": 0.4},
    ).optimize()
    assert with_override.rollback_decision.min_score == pytest.approx(0.4)
    assert with_override.improved is True


def test_experiment_history_optimizer_without_deployment_uses_default_replay_threshold() -> None:
    target = _sample_target()
    history = AgentObservabilityWindow(
        source="futureagi",
        framework="langgraph",
        records=[
            AgentObservabilityRecord(
                index=1,
                source="futureagi",
                framework="langgraph",
                run_id="exp-run-1",
                score=0.0,
                passed=False,
                failures=["tool invocation failed"],
            )
        ],
    )

    result = FutureAGIExperimentHistoryOptimizer(
        target=target,
        experiment_history=history,
        evaluate_candidate=lambda cand: 0.2,
        optimizer="agent",
    ).optimize()

    assert result.rollback_decision.min_score == pytest.approx(0.85)
    assert result.rollback_decision.rollback_required is True
    assert len(result.diagnoses) >= 1
    assert result.improved is False


def test_check_agent_deployment_rollback_honors_observability_failures_even_at_zero_min_score() -> None:
    candidate = AgentCandidate.from_config({"prompt": "v1"})
    window = AgentObservabilityWindow(
        source="futureagi",
        framework="langgraph",
        records=[
            AgentObservabilityRecord(
                index=1,
                source="futureagi",
                framework="langgraph",
                run_id="obs-1",
                score=0.0,
                passed=False,
                failures=["tool call failed"],
            )
        ],
    )

    decision = check_agent_deployment_rollback(
        candidate,
        live_evaluations=window.to_live_evaluations(candidate=candidate),
        min_score=0.0,
        consecutive_failures=1,
        min_evaluations=1,
    )

    assert decision.rollback_required is True
    assert decision.failure_count == 1
    assert decision.observations[0].passed is False
    assert "tool call failed" in decision.observations[0].failures
