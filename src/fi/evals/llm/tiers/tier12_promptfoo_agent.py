"""Tier 12: Rubric and structured comparison Agent evaluations (2 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class LlmRubricKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``LlmRubricEval``."""

    input: Any
    output: Any
    rubric: Any


class LlmRubricEval(BaseAgentTierEval):
    """Score output against a user-supplied evaluation rubric.

    Example:
        >>> from fi.evals import LlmRubricEval
        >>> result = LlmRubricEval().evaluate(input=..., output=..., rubric=...)
    """

    name = "llm_rubric"
    backend_id = "llm_rubric"
    required_keys = ["input", "output", "rubric"]
    output_type = "score"
    tier = "tier12"


class ModelGradedFactualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ModelGradedFactualityEval``."""

    input: Any
    output: Any
    expected: Any


class ModelGradedFactualityEval(BaseAgentTierEval):
    """Compare factual agreement between candidate output and reference.

    Example:
        >>> from fi.evals import ModelGradedFactualityEval
        >>> result = ModelGradedFactualityEval().evaluate(input=..., output=..., expected=...)
    """

    name = "model_graded_factuality"
    backend_id = "model_graded_factuality"
    required_keys = ["input", "output", "expected"]
    output_type = "score"
    tier = "tier12"


__all__ = [
    "LlmRubricKwargs",
    "LlmRubricEval",
    "ModelGradedFactualityKwargs",
    "ModelGradedFactualityEval",
]
