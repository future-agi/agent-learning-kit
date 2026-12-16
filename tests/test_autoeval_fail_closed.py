"""Regression tests for AutoEvalPipeline fail-closed behavior (PAR-AL30)."""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import patch

import pytest

from fi.evals.autoeval import AutoEvalConfig, AutoEvalPipeline, EvalConfig
from fi.evals.autoeval.pipeline import register_eval_class
from fi.evals.core.result import EvalResult


def test_autoeval_fails_when_sole_core_metric_raises() -> None:
    """Reproduces PAR-AL30: answer_relevancy with augment=True and model=None."""
    config = AutoEvalConfig(
        name="support_bot",
        evaluations=[
            EvalConfig(
                name="answer_relevancy",
                threshold=0.7,
                augment=True,
                model=None,
            )
        ],
        scanners=[],
    )
    pipeline = AutoEvalPipeline.from_config(config)

    result = pipeline.evaluate(
        {
            "query": "How do I reset my password?",
            "response": "Click Forgot Password on the sign-in page.",
        }
    )

    assert result.passed is False
    assert len(result.metric_results) == 1
    metric_res = result.metric_results[0]
    assert metric_res.eval_name == "answer_relevancy"
    assert metric_res.status == "failed"
    assert metric_res.score is None
    assert metric_res.passed is False
    assert metric_res.error and "model=" in metric_res.error
    assert result.errors
    assert any("answer_relevancy" in err for err in result.errors)
    assert result.summary["passed"] is False
    assert result.summary["errors"] == result.errors
    assert result.summary["metric_results"]["answer_relevancy"]["status"] == "failed"
    assert "answer_relevancy" in result.explain()
    assert "FAILED" in result.explain()


def test_autoeval_fails_on_failed_result_none_score_or_nan() -> None:
    for bad_result in (
        EvalResult(
            eval_name="contains",
            score=None,
            passed=None,
            status="failed",
            error="Judge failed",
        ),
        EvalResult(
            eval_name="contains",
            score=None,
            passed=None,
            status="completed",
        ),
        EvalResult(
            eval_name="contains",
            score=float("nan"),
            status="completed",
        ),
    ):
        pipeline = AutoEvalPipeline.from_config(
            AutoEvalConfig(
                name="bad_result",
                evaluations=[EvalConfig(name="contains", threshold=0.5)],
                scanners=[],
            )
        )
        with patch("fi.evals.evaluate", return_value=bad_result):
            res = pipeline.evaluate({"output": "hello", "keyword": "hello"})

        assert res.passed is False
        assert res.errors


def test_autoeval_fails_if_any_metric_errors_even_with_low_global_pass_rate() -> None:
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="mixed",
            evaluations=[
                EvalConfig(name="contains", threshold=0.5),
                EvalConfig(name="answer_relevancy", augment=True, model=None),
            ],
            scanners=[],
            global_pass_rate=0.5,
        )
    )

    res = pipeline.evaluate(
        {
            "query": "hi",
            "output": "hello world",
            "response": "hello world",
            "keyword": "hello",
        }
    )

    assert res.passed is False
    assert len(res.metric_results) == 2
    assert any(r.eval_name == "contains" and r.status == "completed" for r in res.metric_results)
    assert any(r.eval_name == "answer_relevancy" and r.status == "failed" for r in res.metric_results)
    assert any("answer_relevancy" in err for err in res.errors)


def test_autoeval_reconciles_missing_metric_results() -> None:
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="reconcile",
            evaluations=[EvalConfig(name="contains", threshold=0.5)],
            scanners=[],
        )
    )
    with patch.object(pipeline, "_run_core_metrics", return_value=[]):
        res = pipeline.evaluate({"output": "hello", "keyword": "hello"})

    assert res.passed is False
    assert res.errors


def test_autoeval_fails_when_framework_eval_missing_or_broken() -> None:
    missing_pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="missing_eval",
            evaluations=[EvalConfig(name="definitely_missing_eval_xyz")],
            scanners=[],
        )
    )
    # A configured evaluation that cannot be found fails closed at build time.
    with pytest.raises(ValueError, match="definitely_missing_eval_xyz"):
        missing_pipeline.evaluate({"response": "hello"})

    @dataclass
    class _BrokenEval:
        def __init__(self):
            raise RuntimeError("boom during init")

    register_eval_class("_BrokenInitEvalForTest", _BrokenEval)
    broken_pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="broken_eval",
            evaluations=[EvalConfig(name="_BrokenInitEvalForTest")],
            scanners=[],
        )
    )
    with pytest.raises(ValueError, match="_BrokenInitEvalForTest"):
        broken_pipeline.evaluate({"response": "hello"})


def test_autoeval_preserves_passing_behavior_when_metrics_succeed() -> None:
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="passing",
            evaluations=[
                EvalConfig(name="contains", threshold=0.7),
                EvalConfig(name="equals", threshold=0.7),
                EvalConfig(name="answer_relevancy", enabled=False, augment=True, model=None),
            ],
            scanners=[],
            global_pass_rate=0.5,
        )
    )

    res = pipeline.evaluate(
        {
            "output": "Paris is the capital",
            "response": "Paris is the capital",
            "keyword": "Paris",
            "expected_response": "different",
        }
    )

    assert res.passed is True
    assert res.errors == []
    assert len(res.metric_results) == 2


@pytest.mark.parametrize("failure", ["raises", "returns_failed"])
def test_autoeval_one_failed_framework_eval_fails_despite_pass_rate(failure) -> None:
    """Five passing framework evals and one that failed meet 0.8, but must not pass."""

    class _PassingEval:
        def evaluate(self, inputs):
            return EvalResult(eval_name="_PassingFrameworkEval", score=1.0)

    class _FailingEval:
        def evaluate(self, inputs):
            if failure == "raises":
                raise RuntimeError("judge unavailable")
            return EvalResult(
                eval_name="_FailingFrameworkEval", status="failed", error="judge unavailable"
            )

    register_eval_class("_PassingFrameworkEval", _PassingEval)
    register_eval_class("_FailingFrameworkEval", _FailingEval)
    pipeline = AutoEvalPipeline.from_config(
        AutoEvalConfig(
            name="framework_mix",
            evaluations=[EvalConfig(name="_PassingFrameworkEval") for _ in range(5)]
            + [EvalConfig(name="_FailingFrameworkEval")],
            scanners=[],
            execution_mode="blocking",
            global_pass_rate=0.8,
        )
    )

    res = pipeline.evaluate({"response": "hello"})

    assert res.passed is False
    assert any(
        "_FailingFrameworkEval" in err and "judge unavailable" in err for err in res.errors
    )
    assert res.summary["errors"] == res.errors
