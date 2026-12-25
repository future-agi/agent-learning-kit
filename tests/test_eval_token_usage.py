"""Regression tests for end-to-end provider token usage tracking (ALK-30)."""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fi.evals.core.evaluate import evaluate
from fi.evals.core.result import BatchResult, EvalResult
from fi.evals.llm.base_llm_provider import LLMProvider
from fi.evals.llm.providers.litellm import LiteLLMProvider
from fi.evals.metrics.llm_as_judges.custom_judge.metric import CustomLLMJudge
from fi.evals.metrics.llm_as_judges.types import CustomInput
from fi.simulate.suite import run_eval_suite


def _fake_model_response(
    content: str,
    *,
    model: str = "gpt-4o-mini",
    prompt_tokens: int = 17,
    completion_tokens: int = 5,
    total_tokens: int = 22,
    cost: float | None = None,
):
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )
    if cost is not None:
        usage.cost = cost
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=usage,
        _hidden_params={},
    )


def test_litellm_provider_preserves_str_return_and_records_usage_and_cost() -> None:
    resp = _fake_model_response('{"score": 1.0, "reason": "ok"}', model="gpt-4o-mini")
    provider = LiteLLMProvider()

    with patch("fi.evals.llm.providers.litellm.litellm.completion", return_value=resp):
        text = provider.get_completion(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )

    assert type(text) is str
    assert text == '{"score": 1.0, "reason": "ok"}'
    usage = provider.get_last_usage()
    assert usage is not None
    assert usage["model"] == "gpt-4o-mini"
    assert usage["prompt_tokens"] == 17
    assert usage["completion_tokens"] == 5
    assert usage["total_tokens"] == 22
    assert usage["cost_known"] is True
    assert usage["cost_status"] == "known"
    assert usage["cost_usd"] > 0

    with patch("fi.evals.llm.providers.litellm.litellm.completion", return_value=resp):
        text2, usage2 = provider.get_completion_with_usage(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert text2 == text
    assert usage2 == usage


def test_litellm_provider_distinguishes_unknown_cost_from_zero_cost() -> None:
    unknown_resp = _fake_model_response("ok", model="custom/unpriced-model-xyz")
    free_resp = _fake_model_response("ok", model="custom/free-model", cost=0.0)
    provider = LiteLLMProvider()

    with patch("fi.evals.llm.providers.litellm.litellm.completion", return_value=unknown_resp):
        provider.get_completion(
            model="custom/unpriced-model-xyz",
            messages=[{"role": "user", "content": "hi"}],
        )
    unknown_usage = provider.get_last_usage()
    assert unknown_usage is not None
    assert unknown_usage["prompt_tokens"] == 17
    assert unknown_usage["completion_tokens"] == 5
    assert unknown_usage["total_tokens"] == 22
    assert unknown_usage["cost_usd"] is None
    assert unknown_usage["cost_known"] is False
    assert unknown_usage["cost_status"] == "unavailable"

    with patch("fi.evals.llm.providers.litellm.litellm.completion", return_value=free_resp):
        provider.get_completion(
            model="custom/free-model",
            messages=[{"role": "user", "content": "hi"}],
        )
    free_usage = provider.get_last_usage()
    assert free_usage is not None
    assert free_usage["cost_usd"] == 0.0
    assert free_usage["cost_known"] is True
    assert free_usage["cost_status"] == "known"


def test_evaluate_llm_engine_and_serialization_preserve_token_usage() -> None:
    resp = _fake_model_response(
        json.dumps({"score": 1.0, "reason": "Accurate response."}),
        model="gpt-4o-mini",
        prompt_tokens=17,
        completion_tokens=5,
        total_tokens=22,
    )
    with (
        patch("fi.evals.llm.providers.litellm.litellm.completion", return_value=resp),
        patch("fi.evals.llm.providers.litellm.litellm.supports_response_schema", return_value=True),
    ):
        res = evaluate(
            "accuracy",
            prompt="Grade {output}",
            engine="llm",
            model="gpt-4o-mini",
            output="Paris is the capital of France.",
        )

    assert isinstance(res, EvalResult)
    assert res.status == "completed"
    assert res.score == pytest.approx(1.0)
    assert res.usage is not None
    assert res.usage["prompt_tokens"] == 17
    assert res.usage["completion_tokens"] == 5
    assert res.usage["total_tokens"] == 22
    assert res.usage["model"] == "gpt-4o-mini"
    assert res.to_dict()["usage"] == res.usage
    assert dataclasses.asdict(res)["usage"] == res.usage


def test_batch_result_aggregates_token_usage() -> None:
    resp1 = _fake_model_response(
        json.dumps({"score": 1.0, "reason": "ok"}),
        model="gpt-4o-mini",
        prompt_tokens=17,
        completion_tokens=5,
        total_tokens=22,
    )
    resp2 = _fake_model_response(
        json.dumps({"score": 0.0, "reason": "no"}),
        model="gpt-4o-mini",
        prompt_tokens=17,
        completion_tokens=5,
        total_tokens=22,
    )
    with (
        patch(
            "fi.evals.llm.providers.litellm.litellm.completion",
            side_effect=[resp1, resp2],
        ),
        patch("fi.evals.llm.providers.litellm.litellm.supports_response_schema", return_value=True),
    ):
        batch = evaluate(
            ["accuracy_a", "accuracy_b"],
            prompt="Grade {output}",
            engine="llm",
            model="gpt-4o-mini",
            output="Paris",
        )

    assert isinstance(batch, BatchResult)
    assert batch.usage is not None
    assert batch.usage["prompt_tokens"] == 34
    assert batch.usage["completion_tokens"] == 10
    assert batch.usage["total_tokens"] == 44
    assert batch.usage["cost_known"] is True
    assert batch.to_dict()["usage"] == batch.usage


def test_eval_suite_two_case_litellm_reports_case_and_summary_usage() -> None:
    """Reproduces ALK-30: two-case LiteLLM suite reports 34 prompt + 10 completion tokens."""
    responses = [
        _fake_model_response(
            "Paris",
            model="custom/test-astra",
            prompt_tokens=17,
            completion_tokens=5,
            total_tokens=22,
        ),
        _fake_model_response(
            "Tokyo",
            model="custom/test-astra",
            prompt_tokens=17,
            completion_tokens=5,
            total_tokens=22,
        ),
    ]
    suite = {
        "name": "alk-30-metering",
        "providers": [
            {"id": "llm", "type": "litellm", "model": "custom/test-astra"},
        ],
        "prompts": [
            {"id": "qa", "template": "Capital of {{country}}?"},
        ],
        "tests": [
            {
                "id": "france",
                "vars": {"country": "France"},
                "assert": [{"type": "contains", "value": "Paris"}],
            },
            {
                "id": "japan",
                "vars": {"country": "Japan"},
                "assert": [{"type": "contains", "value": "Tokyo"}],
            },
        ],
    }

    with patch("litellm.completion", side_effect=responses):
        result = run_eval_suite(suite)

    assert result["status"] == "passed"
    cases = result["eval_suite"]["cases"]
    assert len(cases) == 2
    for case in cases:
        assert case["model"] == "custom/test-astra"
        assert case["usage"]["prompt_tokens"] == 17
        assert case["usage"]["completion_tokens"] == 5
        assert case["usage"]["total_tokens"] == 22
        assert case["usage"]["cost_usd"] is None
        assert case["usage"]["cost_known"] is False
        assert case["usage"]["cost_status"] == "unavailable"

    summary_usage = result["summary"]["usage"]
    assert summary_usage["model"] == "custom/test-astra"
    assert summary_usage["prompt_tokens"] == 34
    assert summary_usage["completion_tokens"] == 10
    assert summary_usage["total_tokens"] == 44
    assert summary_usage["cost_usd"] is None
    assert summary_usage["cost_known"] is False
    assert summary_usage["cost_status"] == "unavailable"
    assert result["evaluation"]["usage"] == summary_usage


def test_custom_string_provider_remains_backward_compatible() -> None:
    class _PlainProvider(LLMProvider):
        def get_completion(self, model, messages, response_format=None, **kwargs):
            return json.dumps({"score": 1.0, "reason": "ok"})

    judge = CustomLLMJudge(
        provider=_PlainProvider(),
        config={"grading_criteria": "Check", "model": "gpt-4o-mini"},
    )
    raw = judge.compute_one(CustomInput(output="hello"))
    assert "usage" not in raw
    batch = judge.evaluate([{"output": "hello"}])
    assert batch.eval_results[0].usage is None

    res = EvalResult(eval_name="contains", score=1.0)
    assert res.usage is None
    assert "usage" not in res.to_dict()
