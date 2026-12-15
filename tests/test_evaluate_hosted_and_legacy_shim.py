"""Regression tests for hosted evaluate() error reporting and legacy parameter shim:
1. Hosted evaluate() never returns status='completed' with score=None when the
   platform is unreachable or returns no score.
2. Legacy ai-evaluation call form evaluate(eval_templates=..., inputs=...)
   works via compatibility shim with a DeprecationWarning naming the new form.
3. Common aliases exact_match and json_validity work, and unknown metric names
   suggest the closest valid local metrics.
"""

import warnings
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from fi.evals import evaluate
from fi.evals.core.engines import TuringEngine, _extract_result
from fi.evals.core.result import BatchResult, EvalResult
from fi.evals.templates import ContextAdherence


def _make_batch(output, reason="", eval_id=None, output_type=None, status_code=None):
    row = SimpleNamespace(
        output=output,
        reason=reason,
        eval_id=eval_id,
        output_type=output_type,
        status_code=status_code,
    )
    return SimpleNamespace(eval_results=[row])


class TestHostedUnreachableAndNoScoreFailsLoudly:
    def test_unreachable_platform_returns_failed_not_completed(self, monkeypatch):
        monkeypatch.setenv("FI_BASE_URL", "http://127.0.0.1:9")
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setenv("FI_SECRET_KEY", "test-secret")

        result = evaluate(
            "context_adherence",
            output="Paris",
            context="Paris is the capital of France.",
            model="turing_flash",
        )

        assert isinstance(result, EvalResult)
        assert result.status == "failed"
        assert result.score is None
        assert result.passed is None
        assert result.error is not None
        assert "127.0.0.1:9" in result.error
        assert "new-eval" in result.error

    def test_extract_result_never_completes_with_none_score(self):
        batch = _make_batch(
            output=None,
            reason="Connection refused",
            status_code=503,
        )
        res = _extract_result(
            "context_adherence",
            batch,
            12.5,
            endpoint="http://127.0.0.1:9/sdk/api/v1/new-eval/",
        )
        assert res.status == "failed"
        assert res.score is None
        assert res.passed is None
        assert res.error is not None
        assert "http://127.0.0.1:9/sdk/api/v1/new-eval/" in res.error
        assert "Connection refused" in res.error
        assert res.metadata.get("status_code") == 503

    def test_extract_result_unparseable_output_fails_loudly(self):
        batch = _make_batch(output="not-a-score", reason="malformed payload")
        res = _extract_result("toxicity", batch, 5.0)
        assert res.status == "failed"
        assert res.score is None
        assert res.error is not None
        assert "malformed payload" in res.error

    def test_hosted_success_returns_completed_with_score(self):
        fake_evaluator = MagicMock()
        fake_evaluator._base_url = "https://api.futureagi.com"
        fake_evaluator._fi_api_key = "k"
        fake_evaluator._fi_secret_key = "s"
        fake_evaluator.evaluate.return_value = _make_batch(
            output=0.95,
            reason="Output is fully supported by context.",
            eval_id="eval-123",
            output_type="score",
        )

        with (
            patch.object(TuringEngine, "_get_evaluator", return_value=fake_evaluator),
            patch(
                "fi.evals.core.cloud_registry.map_inputs_to_backend",
                side_effect=lambda _name, inp, **_kw: inp,
            ),
        ):
            res = evaluate(
                "context_adherence",
                output="Paris",
                context="Paris is the capital of France.",
                model="turing_flash",
            )

        assert res.status == "completed"
        assert res.score == pytest.approx(0.95)
        assert res.passed is True
        assert res.error is None
        assert res.metadata["eval_id"] == "eval-123"


class TestLegacyAiEvaluationCompatibilityShim:
    def test_legacy_local_metric_returns_score_and_warns(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            res = evaluate(
                eval_templates="contains",
                inputs={"output": "Paris is in France", "keyword": "Paris"},
            )

        assert isinstance(res, EvalResult)
        assert res.status == "completed"
        assert res.score == 1.0
        assert res.passed is True
        dep_msgs = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
        assert dep_msgs, "Expected a DeprecationWarning for legacy eval_templates/inputs form"
        assert "eval_templates" in dep_msgs[0]
        assert "evaluate('contains'" in dep_msgs[0]

    def test_legacy_cloud_template_auto_routes_to_turing_and_returns_score(self):
        fake_evaluator = MagicMock()
        fake_evaluator._base_url = "https://api.futureagi.com"
        fake_evaluator._fi_api_key = "k"
        fake_evaluator._fi_secret_key = "s"
        fake_evaluator.evaluate.return_value = _make_batch(
            output=0.92,
            reason="Adheres to context.",
        )

        with (
            warnings.catch_warnings(record=True) as caught,
            patch.object(TuringEngine, "_get_evaluator", return_value=fake_evaluator),
            patch(
                "fi.evals.core.cloud_registry.map_inputs_to_backend",
                side_effect=lambda _name, inp, **_kw: inp,
            ),
        ):
            warnings.simplefilter("always")
            res = evaluate(
                eval_templates="context_adherence",
                inputs={"output": "Paris", "context": "Paris is the capital of France."},
            )

        assert res.status == "completed"
        assert res.score == pytest.approx(0.92)
        assert res.passed is True
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)

    def test_legacy_cloud_template_unreachable_never_reports_custom_prompt_error(self, monkeypatch):
        monkeypatch.setenv("FI_BASE_URL", "http://127.0.0.1:9")
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setenv("FI_SECRET_KEY", "test-secret")

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            res = evaluate(
                eval_templates="context_adherence",
                inputs={"output": "Paris", "context": "Paris is the capital of France."},
            )

        assert res.status == "failed"
        assert res.score is None
        assert res.error is not None
        assert "custom_prompt" not in res.error
        assert "127.0.0.1:9" in res.error
        assert any(issubclass(w.category, DeprecationWarning) for w in caught)

    def test_legacy_template_class_and_model_name(self):
        fake_evaluator = MagicMock()
        fake_evaluator._base_url = "https://api.futureagi.com"
        fake_evaluator._fi_api_key = "k"
        fake_evaluator._fi_secret_key = "s"
        fake_evaluator.evaluate.return_value = _make_batch(output=1.0, reason="ok")

        with (
            warnings.catch_warnings(record=True),
            patch.object(TuringEngine, "_get_evaluator", return_value=fake_evaluator),
            patch(
                "fi.evals.core.cloud_registry.map_inputs_to_backend",
                side_effect=lambda _name, inp, **_kw: inp,
            ),
        ):
            warnings.simplefilter("always")
            res = evaluate(
                eval_templates=ContextAdherence,
                inputs={"output": "Paris", "context": "Paris is the capital of France."},
                model_name="turing_flash",
            )

        assert res.status == "completed"
        assert res.score == 1.0
        assert fake_evaluator.evaluate.call_args.kwargs["model_name"] == "turing_flash"

    def test_legacy_list_of_inputs_returns_batch_result(self):
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            batch = evaluate(
                eval_templates="contains",
                inputs=[
                    {"output": "Paris", "keyword": "Paris"},
                    {"output": "London", "keyword": "Paris"},
                ],
            )

        assert isinstance(batch, BatchResult)
        assert len(batch) == 2
        assert [r.score for r in batch] == [1.0, 0.0]


class TestAliasesAndUnknownMetricSuggestions:
    def test_exact_match_alias(self):
        ok = evaluate("exact_match", output="Paris", expected_output="Paris")
        bad = evaluate("exact_match", output="London", expected_output="Paris")
        assert ok.status == "completed" and ok.score == 1.0 and ok.passed is True
        assert bad.status == "completed" and bad.score == 0.0 and bad.passed is False

    def test_json_validity_alias(self):
        ok = evaluate("json_validity", output='{"a": 1}')
        bad = evaluate("json_validity", output="not json")
        assert ok.status == "completed" and ok.score == 1.0 and ok.passed is True
        assert bad.status == "completed" and bad.score == 0.0 and bad.passed is False

    def test_unknown_metric_suggests_closest_valid_names(self):
        res = evaluate("containz", output="hello")
        assert res.status == "failed"
        assert res.score is None
        assert res.error is not None
        assert "Did you mean:" in res.error
        assert "contains" in res.error

    def test_completely_unknown_metric_lists_available_metrics(self):
        res = evaluate("qqqxxxzzzwww", output="hello")
        assert res.status == "failed"
        assert res.score is None
        assert res.error is not None
        assert "Available metrics include:" in res.error
