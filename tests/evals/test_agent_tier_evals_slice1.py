"""Unit tests for Agent LLM tier evaluation classes (Slice 1: Tiers 01-10)."""

from __future__ import annotations

import pytest

import fi.evals as fi_evals
from fi.evals.core.result import EvalResult
from fi.evals.llm.tiers import (
    AGENT_TIER_EVAL_CLASSES,
    BaseAgentTierEval,
    VoiceAgentQualityEval,
)
from fi.evals.manager import get_agent_tier_eval, list_agent_tier_evals


def test_slice1_contains_56_registered_agent_tier_classes() -> None:
    assert len(AGENT_TIER_EVAL_CLASSES) >= 56
    assert len(list_agent_tier_evals()) >= 56
    assert get_agent_tier_eval("voice_agent_quality") is VoiceAgentQualityEval
    assert get_agent_tier_eval("nonexistent_eval_slug") is None


def test_every_agent_tier_class_exported_and_in_all() -> None:
    assert all(hasattr(fi_evals, name) for name in fi_evals.__all__)
    for slug, cls in AGENT_TIER_EVAL_CLASSES.items():
        assert issubclass(cls, BaseAgentTierEval)
        assert cls.name == slug
        assert cls.backend_id == slug
        assert cls.required_keys
        assert cls.output_type in {"score", "pass_fail"}
        assert hasattr(fi_evals, cls.__name__)
        assert cls.__name__ in fi_evals.__all__


@pytest.mark.parametrize("slug", sorted(AGENT_TIER_EVAL_CLASSES))
def test_every_agent_tier_class_delegates_to_backend_and_validates_required_keys(
    slug: str,
) -> None:
    cls = AGENT_TIER_EVAL_CLASSES[slug]
    seen: list[tuple[str, dict]] = []

    def fake_caller(template_id: str, payload: dict) -> dict:
        seen.append((template_id, payload))
        return {"score": 0.9, "passed": True, "reason": f"ok:{template_id}"}

    evaluator = cls(backend_caller=fake_caller)
    kwargs = {k: f"sample-{k}" for k in cls.required_keys}
    res = evaluator.evaluate(**kwargs)
    assert isinstance(res, EvalResult)
    assert res.eval_name == slug
    assert res.score == 0.9
    assert res.passed is True
    assert res.reason == f"ok:{slug}"
    assert seen == [(slug, kwargs)]

    # Omitting a required key raises ValueError before calling backend.
    incomplete = dict(kwargs)
    incomplete.pop(cls.required_keys[0])
    with pytest.raises(ValueError, match="missing required keys"):
        evaluator.evaluate(**incomplete)


def test_voice_agent_quality_accepts_eval_result_from_backend_caller() -> None:
    def return_result(template_id: str, payload: dict) -> EvalResult:
        _ = payload
        return EvalResult(eval_name="", score=0.85, passed=True, reason=template_id)

    res = VoiceAgentQualityEval(backend_caller=return_result).evaluate(
        transcript=[{"role": "assistant", "text": "Hello"}],
        call_metrics={"ttfw_ms": 400},
    )
    assert res.eval_name == "voice_agent_quality"
    assert res.score == 0.85
    assert res.passed is True
