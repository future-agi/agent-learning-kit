"""Tests for LLM-judge failure contract, decision/ routing, CLI judge setup errors, LICENSE, and README."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import litellm
import pytest

from fi.evals.core.engines import LLMEngine, TuringEngine, _extract_result
from fi.evals.core.evaluate import evaluate
from fi.evals.core.registry import is_turing_model, resolve_engine
from fi.evals.core.result import EvalResult as CoreEvalResult
from fi.evals.llm.base_llm_provider import LLMProvider
from fi.evals.llm.providers.litellm import LiteLLMProvider
from fi.evals.metrics.llm_as_judges.custom_judge.metric import CustomLLMJudge
from fi.evals.types import BatchRunResult, EvalResult as MetricEvalResult
from fi.simulate.suite import _evaluate_fi_eval_assertion

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FailingProvider(LLMProvider):
    def __init__(self, exc: Exception):
        self._exc = exc

    def get_completion(self, model, messages, response_format=None, **kwargs):
        raise self._exc


class _StaticProvider(LLMProvider):
    def __init__(self, text: str):
        self._text = text

    def get_completion(self, model, messages, response_format=None, **kwargs):
        return self._text


@pytest.mark.parametrize(
    "case_name,exc",
    [
        ("missing_key", RuntimeError("AuthenticationError: OPENAI_API_KEY is not set")),
        ("invalid_model", RuntimeError("BadRequestError: openrouter/nonexistent/x is not a valid model ID")),
        ("invalid_key", RuntimeError("AuthenticationError: User not found")),
        ("dead_endpoint", RuntimeError("APIConnectionError: Connection refused to 127.0.0.1:9")),
    ],
)
def test_llm_judge_provider_failures_return_failed_not_zero(case_name, exc):
    judge = CustomLLMJudge(
        provider=_FailingProvider(exc),
        config={"grading_criteria": "Score 1 if polite, else 0", "model": "gpt-4o-mini"},
    )
    batch = judge.evaluate([{"output": "Hello there"}])
    res = _extract_result("politeness", batch, 12.0)

    assert res.status == "failed"
    assert res.error is not None and str(exc) in res.error
    assert res.score is None
    assert res.passed is None


def test_llm_judge_parse_failure_returns_failed_not_zero():
    judge = CustomLLMJudge(
        provider=_StaticProvider("not valid json at all"),
        config={"grading_criteria": "Score 1 if polite, else 0", "model": "gpt-4o-mini"},
    )
    batch = judge.evaluate([{"output": "Hello there"}])
    res = _extract_result("politeness", batch, 5.0)

    assert res.status == "failed"
    assert res.error is not None and "Failed to parse" in res.error
    assert res.score is None
    assert res.passed is None


def test_llm_judge_real_quality_fail_still_scores_zero_completed():
    judge = CustomLLMJudge(
        provider=_StaticProvider(json.dumps({"score": 0.0, "reason": "Rude reply"})),
        config={"grading_criteria": "Score 1 if polite, else 0", "model": "gpt-4o-mini"},
    )
    batch = judge.evaluate([{"output": "Go away"}])
    res = _extract_result("politeness", batch, 8.0)

    assert res.status == "completed"
    assert res.error is None
    assert res.score == 0.0
    assert res.passed is False


def test_llm_engine_no_model_raises_clear_error():
    with pytest.raises(ValueError, match="explicit .*model"):
        evaluate(
            "politeness",
            prompt="Score 1 if polite, else 0",
            engine="llm",
            output="Hello",
        )


def test_evaluate_strict_mode_raises_on_provider_failure():
    with patch.object(LiteLLMProvider, "get_completion", side_effect=RuntimeError("API key missing")):
        res = evaluate(
            "politeness",
            prompt="Score 1 if polite, else 0",
            engine="llm",
            model="gpt-4o-mini",
            output="Hello",
        )
        assert res.status == "failed"
        assert res.score is None
        assert res.passed is None
        assert res.error and "API key missing" in res.error

        with pytest.raises(RuntimeError, match="API key missing"):
            evaluate(
                "politeness",
                prompt="Score 1 if polite, else 0",
                engine="llm",
                model="gpt-4o-mini",
                output="Hello",
                strict=True,
            )


def test_litellm_provider_suppresses_banners_by_default(monkeypatch):
    monkeypatch.delenv("LITELLM_LOG", raising=False)
    monkeypatch.delenv("LITELLM_VERBOSE", raising=False)
    litellm.suppress_debug_info = False
    LiteLLMProvider()
    assert litellm.suppress_debug_info is True


def test_decision_models_route_to_platform_turing_engine():
    model_id = "decision/openrouter/typesafe/jev-1.14"
    assert is_turing_model(model_id) is True
    assert resolve_engine("toxicity", model=model_id) == "turing"

    fake_batch = BatchRunResult(
        eval_results=[MetricEvalResult(name="toxicity", output=1.0, reason="Jev probability 0.86")]
    )
    mock_evaluator = MagicMock()
    mock_evaluator._base_url = "http://127.0.0.1:8000"
    mock_evaluator._fi_api_key = "k"
    mock_evaluator._fi_secret_key = "s"
    mock_evaluator.evaluate.return_value = fake_batch

    with patch.object(TuringEngine, "_get_evaluator", return_value=mock_evaluator), patch(
        "fi.evals.core.cloud_registry.map_inputs_to_backend",
        side_effect=lambda name, inputs, **kw: inputs,
    ):
        res = evaluate("toxicity", model=model_id, output="Hello world")

    assert res.status == "completed"
    assert res.score == 1.0
    mock_evaluator.evaluate.assert_called_once()
    assert mock_evaluator.evaluate.call_args.kwargs["model_name"] == model_id


def test_turing_http_400_returns_failed_not_completed():
    batch = BatchRunResult(
        eval_results=[
            MetricEvalResult(
                name="toxicity",
                output=None,
                reason="turing_flash is not enabled on this install",
                status_code=400,
            )
        ]
    )
    res = _extract_result("toxicity", batch, 15.0)
    assert res.status == "failed"
    assert res.score is None
    assert res.passed is None
    assert res.error and "turing_flash is not enabled" in res.error


def test_fi_eval_assertion_marks_judge_setup_error_instead_of_zero():
    failed_result = CoreEvalResult(
        eval_name="politeness",
        score=None,
        passed=None,
        status="failed",
        error="LLM provider failed: missing OPENAI_API_KEY",
        reason="LLM provider failed: missing OPENAI_API_KEY",
    )
    with patch("fi.evals.evaluate", return_value=failed_result):
        out = _evaluate_fi_eval_assertion(
            {"type": "fi_eval", "eval": "politeness", "engine": "llm", "model": "gpt-4o-mini"},
            output="Hello",
            variables={},
        )
    assert out["passed"] is False
    assert out["actual"] is None
    assert out["error_kind"] == "judge_setup_error"
    assert "OPENAI_API_KEY" in out["error"]


def test_alk_cli_eval_prints_judge_setup_error_separately(tmp_path, capsys):
    from fi.alk import cli as alk_cli

    suite_file = tmp_path / "suite.json"
    suite_file.write_text("{}", encoding="utf-8")
    fake_payload = {
        "exit_code": 1,
        "status": "failed",
        "cases": [
            {
                "id": "case_1",
                "assertions": [
                    {
                        "type": "fi_eval",
                        "eval": "politeness",
                        "passed": False,
                        "actual": None,
                        "error": "LLM provider failed: missing OPENAI_API_KEY",
                        "error_kind": "judge_setup_error",
                    }
                ],
            }
        ],
    }
    with patch("fi.alk.evals.load_eval_suite_file", return_value={}), patch(
        "fi.alk.evals.run_eval_suite_file", return_value=fake_payload
    ):
        rc = alk_cli._eval([str(suite_file), "--quiet"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "judge setup error" in captured.err
    assert "OPENAI_API_KEY" in captured.err


def test_canonical_apache_license_and_coinstall_readme():
    lic = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Notwithstanding the above, nothing herein shall supersede or modify" in lic
    assert "APPENDIX: How to apply the Apache License to your work." in lic

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "python3 -m venv" in readme
    assert "pip install --force-reinstall --no-deps futureagi" in readme
