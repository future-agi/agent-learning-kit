"""Unit tests for Agent LLM tier evaluation classes (Slice 2: Tiers 12-21 + M4, 127 total)."""

from __future__ import annotations

import pytest

import fi.evals as fi_evals
from fi.evals.core.result import EvalResult
from fi.evals.llm.tiers import (
    AGENT_TIER_EVAL_CLASSES,
    BaseAgentTierEval,
    LlmRubricEval,
    PassAtKAgentEval,
    RbacScopeEnforcementEval,
)
from fi.evals.manager import get_agent_tier_eval, list_agent_tier_evals

_SLICE2_TIERS = {
    "tier12",
    "tier13",
    "tier14",
    "tier15",
    "tier16",
    "tier17",
    "tier18",
    "tier19",
    "tier20",
    "tier21",
    "m4",
}

_SLICE2_SLUGS = sorted(
    slug for slug, cls in AGENT_TIER_EVAL_CLASSES.items() if cls.tier in _SLICE2_TIERS
)


def test_total_127_agent_tier_classes_registered_and_exported() -> None:
    assert len(AGENT_TIER_EVAL_CLASSES) == 127
    assert len(list_agent_tier_evals()) == 127
    assert len(_SLICE2_SLUGS) == 71
    assert get_agent_tier_eval("llm_rubric") is LlmRubricEval
    assert get_agent_tier_eval("rbac_scope_enforcement") is RbacScopeEnforcementEval
    assert get_agent_tier_eval("pass_at_k") is PassAtKAgentEval
    assert all(hasattr(fi_evals, name) for name in fi_evals.__all__)


@pytest.mark.parametrize("slug", _SLICE2_SLUGS)
def test_every_slice2_agent_tier_class_delegates_and_validates(slug: str) -> None:
    cls = AGENT_TIER_EVAL_CLASSES[slug]
    assert issubclass(cls, BaseAgentTierEval)
    assert hasattr(fi_evals, cls.__name__)
    assert cls.__name__ in fi_evals.__all__

    seen: list[tuple[str, dict]] = []

    def fake_caller(template_id: str, payload: dict) -> dict:
        seen.append((template_id, payload))
        return {"score": 0.95, "passed": True, "reason": f"ok:{template_id}"}

    evaluator = cls(backend_caller=fake_caller)
    kwargs = {k: f"sample-{k}" for k in cls.required_keys}
    res = evaluator.evaluate(**kwargs)
    assert isinstance(res, EvalResult)
    assert res.eval_name == slug
    assert res.score == 0.95
    assert res.passed is True
    assert seen == [(slug, kwargs)]

    incomplete = dict(kwargs)
    incomplete.pop(cls.required_keys[0])
    with pytest.raises(ValueError, match="missing required keys"):
        evaluator.evaluate(**incomplete)
