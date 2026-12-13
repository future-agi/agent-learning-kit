from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from fi.opt.base.evaluator import Evaluator
from fi.opt.deployment import (
    check_agent_deployment_promotion,
    check_agent_deployment_rollback,
)
from fi.opt.simulation import SimulationEvaluator, _coerce_score
from fi.opt.targets import AgentCandidate, CandidateEvaluation
from fi.opt.types import EvaluationResult


@pytest.mark.parametrize(
    "raw",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "-Infinity",
    ],
)
def test_coerce_score_rejects_nonfinite_values(raw) -> None:
    assert _coerce_score(raw) is None


def test_coerce_score_preserves_finite_and_label_values() -> None:
    assert _coerce_score(True) == 1.0
    assert _coerce_score(False) == 0.0
    assert _coerce_score("pass") == 1.0
    assert _coerce_score("fail") == 0.0
    assert _coerce_score(0.75) == 0.75
    assert _coerce_score("0.4") == 0.4
    assert _coerce_score(-0.5) == 0.0
    assert _coerce_score(1.8) == 1.0


def test_simulation_score_report_ignores_nonfinite_scores() -> None:
    candidate = AgentCandidate.from_config({"prompt": "hi"})
    evaluator = SimulationEvaluator()
    report = SimpleNamespace(
        score=float("nan"),
        results=[
            SimpleNamespace(evaluation={"a": {"score": float("nan")}}),
            SimpleNamespace(evaluation={"b": {"score": float("inf")}}),
            SimpleNamespace(evaluation={"c": {"score": "nan"}}),
        ],
    )
    assert evaluator._score_report(report, candidate) == 0.0

    mixed_report = SimpleNamespace(
        score=float("inf"),
        results=[
            SimpleNamespace(evaluation={"a": {"score": float("nan")}}),
            SimpleNamespace(evaluation={"b": {"score": 0.4}}),
        ],
    )
    assert evaluator._score_report(mixed_report, candidate) == pytest.approx(0.4)

    custom_nan = SimulationEvaluator(report_scorer=lambda _r, _c: float("nan"))
    assert custom_nan._score_report(report, candidate) == 0.0


@pytest.mark.parametrize("bad_output", [float("nan"), float("inf"), float("-inf")])
def test_base_evaluator_local_and_online_reject_nonfinite_outputs(bad_output: float) -> None:
    local_eval = Evaluator.__new__(Evaluator)
    local_eval._strategy = "local"
    local_eval._metric_instance = SimpleNamespace(
        evaluate=lambda _inputs: SimpleNamespace(
            eval_results=[SimpleNamespace(output=bad_output, reason="bad")]
        )
    )
    local_res = local_eval._evaluate_local([{"input": "x"}])
    assert len(local_res) == 1
    assert local_res[0].score == 0.0

    online_eval = Evaluator.__new__(Evaluator)
    online_eval._strategy = "fagi"
    online_eval._online_eval_template = "tpl"
    online_eval._online_model_name = "model"
    online_eval._online_client = SimpleNamespace(
        evaluate=lambda **_kw: SimpleNamespace(
            eval_results=[SimpleNamespace(output=bad_output, reason="bad")]
        )
    )
    online_res = online_eval._evaluate_online([{"input": "x"}])
    assert len(online_res) == 1
    assert online_res[0].score == 0.0


@pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), float("-inf")])
def test_promotion_gate_rejects_nonfinite_staging_score(bad_score: float) -> None:
    candidate = AgentCandidate.from_config({"prompt": "hi"})
    check = check_agent_deployment_promotion(
        candidate,
        staging_evaluation=CandidateEvaluation(candidate=candidate, score=bad_score),
        min_score=0.5,
    )
    assert check.promotable is False
    assert check.failures
    assert any("not finite" in msg for msg in check.failures)


def test_promotion_gate_rejects_nonfinite_required_metric() -> None:
    candidate = AgentCandidate.from_config({"prompt": "hi"})
    eval_obj = CandidateEvaluation(
        candidate=candidate,
        score=0.9,
        metadata={
            "agent_report_evaluation": {
                "summary": {"metric_averages": {"accuracy": float("nan")}}
            }
        },
    )
    check = check_agent_deployment_promotion(
        candidate,
        staging_evaluation=eval_obj,
        min_score=0.5,
        required_metrics={"accuracy": 0.8},
    )
    assert check.promotable is False
    assert check.metric_checks[0].passed is False


@pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), float("-inf")])
def test_rollback_gate_counts_nonfinite_observations_as_failures(bad_score: float) -> None:
    candidate = AgentCandidate.from_config({"prompt": "hi"})
    decision = check_agent_deployment_rollback(
        candidate,
        live_evaluations=[
            EvaluationResult(score=bad_score),
            EvaluationResult(score=bad_score),
        ],
        min_score=0.5,
        consecutive_failures=2,
        min_evaluations=2,
    )
    assert decision.rollback_required is True
    assert decision.failure_count == 2
    assert all(not obs.passed for obs in decision.observations)
    assert decision.average_score is None or math.isfinite(decision.average_score)


def test_deployment_gates_reject_nonfinite_threshold_inputs() -> None:
    candidate = AgentCandidate.from_config({"prompt": "hi"})
    with pytest.raises(ValueError):
        check_agent_deployment_promotion(
            candidate,
            staging_evaluation=0.9,
            min_score=float("nan"),
        )
    with pytest.raises(ValueError):
        check_agent_deployment_promotion(
            candidate,
            staging_evaluation=0.9,
            max_score_drop=float("nan"),
        )
    with pytest.raises(ValueError):
        check_agent_deployment_promotion(
            candidate,
            staging_evaluation=0.9,
            min_score=0.5,
            required_metrics={"accuracy": float("nan")},
        )
    with pytest.raises(ValueError):
        check_agent_deployment_rollback(
            candidate,
            live_evaluations=[0.9, 0.9],
            min_score=float("nan"),
        )
    with pytest.raises(ValueError):
        check_agent_deployment_rollback(
            candidate,
            live_evaluations=[0.9, 0.9],
            max_score_drop=float("inf"),
        )


def test_deployment_rollback_sanitizes_nonfinite_deployment_final_score():
    from fi.opt.deployment import (
        AgentDeploymentExport,
        check_agent_deployment_rollback,
    )

    for bad_final in (float("nan"), float("inf"), float("-inf")):
        export = AgentDeploymentExport(
            framework="generic",
            candidate_id="cand-bad-final",
            final_score=bad_final,
            config={"prompt": "v1"},
        )
        decision = check_agent_deployment_rollback(
            export,
            live_evaluations=[0.95, 0.96],
            min_evaluations=2,
            consecutive_failures=2,
        )
        assert decision.baseline_score is None
        assert decision.min_score == 0.0
        assert decision.score_delta is None
        assert decision.rollback_required is False


def test_deployment_rollback_sanitizes_nonfinite_promotion_min_score_and_baseline():
    from fi.opt.deployment import (
        AgentDeploymentExport,
        AgentPromotionCheck,
        check_agent_deployment_rollback,
    )

    export = AgentDeploymentExport(
        framework="generic",
        candidate_id="cand-promo-nan",
        final_score=0.90,
        config={"prompt": "v1"},
    )
    promotion = AgentPromotionCheck(
        promotable=True,
        framework="generic",
        candidate_id="cand-promo-nan",
        staging_score=float("nan"),
        optimized_score=0.90,
        min_score=float("nan"),
        max_score_drop=0.05,
        deployment=export,
    )
    decision = check_agent_deployment_rollback(
        promotion,
        live_evaluations=[0.0, 0.0],
        min_evaluations=2,
        consecutive_failures=2,
    )
    assert decision.baseline_score == 0.90
    assert decision.min_score == pytest.approx(0.85)
    assert decision.rollback_required is True
    assert decision.failure_count == 2


def test_observation_failures_rejects_nonfinite_min_score():
    from fi.opt.deployment import _observation_failures

    for bad_min in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="min_score must be finite"):
            _observation_failures(
                evaluation_score=0.0,
                min_score=bad_min,
                metrics={},
                required_metrics=None,
            )
    with pytest.raises(ValueError, match="threshold must be finite"):
        _observation_failures(
            evaluation_score=0.9,
            min_score=0.5,
            metrics={"accuracy": 0.9},
            required_metrics={"accuracy": float("nan")},
        )
