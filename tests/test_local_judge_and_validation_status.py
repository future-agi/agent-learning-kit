"""Regression tests for local LLM judge parsing and metric input validation status."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from fi.evals.core.evaluate import evaluate
from fi.evals.local.evaluator import HybridEvaluator
from fi.evals.local.llm import LocalLLMConfig, OllamaLLM
from fi.evals.metrics.base_metric import BaseMetric
from fi.evals.types import TextMetricInput


class _StubLocalLLM(OllamaLLM):
    def __init__(self, reply: str | Exception) -> None:
        super().__init__(LocalLLMConfig(model="stub"))
        self._reply = reply

    def generate(self, prompt: str, system: str | None = None, **kwargs: Any) -> str:
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply


class _DummyTextMetric(BaseMetric[TextMetricInput]):
    @property
    def metric_name(self) -> str:
        return "dummy_text_metric"

    def compute_one(self, inputs: TextMetricInput) -> dict[str, Any]:
        return {"output": 1.0, "reason": f"ok:{inputs.response}"}


@pytest.mark.parametrize(
    "raw_reply",
    [
        "",
        "   \n  ",
        "I cannot evaluate this right now without a numeric value.",
        '{"reason": "looks reasonable"}',
        '{"score": null, "reason": "missing"}',
        '{"score": "not-a-number", "reason": "bad"}',
        '{"score": true, "reason": "bool is not a score"}',
    ],
    ids=[
        "empty",
        "whitespace",
        "unparseable_text",
        "json_missing_score_key",
        "json_null_score",
        "json_non_numeric_score",
        "json_bool_score",
    ],
)
def test_local_llm_judge_never_invents_score_on_empty_unparseable_or_missing_score(
    raw_reply: str,
) -> None:
    llm = _StubLocalLLM(raw_reply)
    parsed = llm.judge(query="q", response="r", criteria="c")
    assert parsed["score"] is None
    assert parsed["passed"] is None
    assert parsed["reason"]
    assert parsed.get("parse_error") is True


def test_local_llm_judge_exception_returns_none_score_with_reason() -> None:
    llm = _StubLocalLLM(RuntimeError("backend unavailable"))
    parsed = llm.judge(query="q", response="r", criteria="c")
    assert parsed["score"] is None
    assert parsed["passed"] is None
    assert "backend unavailable" in parsed["reason"]
    assert parsed.get("error") is True


def test_local_llm_judge_valid_json_and_text_score_still_parse() -> None:
    json_llm = _StubLocalLLM('{"score": 0.85, "passed": true, "reason": "good"}')
    parsed = json_llm.judge(query="q", response="r", criteria="c")
    assert parsed == {"score": 0.85, "passed": True, "reason": "good"}

    text_llm = _StubLocalLLM("Overall score: 0.75 based on completeness")
    parsed_text = text_llm.judge(query="q", response="r", criteria="c")
    assert parsed_text["score"] == pytest.approx(0.75)
    assert parsed_text["passed"] is True


def test_evaluate_with_local_llm_records_none_output_when_score_key_missing() -> None:
    evaluator = HybridEvaluator.__new__(HybridEvaluator)
    evaluator.local_llm = MagicMock()
    evaluator.local_llm.judge.return_value = {"reason": "no score emitted"}

    out = evaluator._evaluate_with_local_llm(
        [{"metric_name": "custom_judge", "inputs": [{"input": "q", "output": "a"}], "config": {}}]
    )
    assert len(out.results.eval_results) == 1
    row = out.results.eval_results[0]
    assert row is not None
    assert row.output is None
    assert row.status == "failed"
    assert row.error == "no score emitted"
    assert row.reason == "no score emitted"
    assert "custom_judge" in out.errors
    assert "custom_judge" not in out.executed_locally


def test_evaluate_with_local_llm_exception_records_none_output_and_failed_status() -> None:
    evaluator = HybridEvaluator.__new__(HybridEvaluator)
    evaluator.local_llm = MagicMock()
    evaluator.local_llm.judge.side_effect = RuntimeError("ollama timeout")

    out = evaluator._evaluate_with_local_llm(
        [{"metric_name": "custom_judge", "inputs": [{"input": "q", "output": "a"}], "config": {}}]
    )
    assert len(out.results.eval_results) == 1
    row = out.results.eval_results[0]
    assert row is not None
    assert row.output is None
    assert row.status == "failed"
    assert "ollama timeout" in (row.error or "")
    assert "ollama timeout" in (row.reason or "")


def test_base_metric_invalid_input_marks_failed_with_none_output_and_valid_row_succeeds() -> None:
    metric = _DummyTextMetric()
    batch = metric.evaluate(
        [
            {"wrong_key": "missing response"},
            {"response": "valid text"},
        ]
    )
    assert len(batch.eval_results) == 2

    invalid_row = batch.eval_results[0]
    assert invalid_row is not None
    assert invalid_row.output is None
    assert invalid_row.status == "failed"
    assert invalid_row.error is not None
    assert "Input validation failed" in invalid_row.error
    assert "Input validation failed" in (invalid_row.reason or "")

    valid_row = batch.eval_results[1]
    assert valid_row is not None
    assert valid_row.output == 1.0
    assert valid_row.status is None
    assert valid_row.error is None


def test_core_evaluate_marks_invalid_metric_input_as_failed_and_valid_as_completed() -> None:
    bad = evaluate(
        "contains",
        wrong_key="missing response",
        config={"keyword": "hello"},
        engine="local",
    )
    assert bad.score is None
    assert bad.passed is None
    assert bad.status == "failed"
    assert bad.error is not None
    assert "Input validation failed" in bad.error or "validation" in bad.error.lower()

    good = evaluate(
        "contains",
        output="hello world",
        config={"keyword": "hello"},
        engine="local",
    )
    assert good.status == "completed"
    assert good.score == 1.0
