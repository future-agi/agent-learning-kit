"""Tier 20: Input robustness and perturbation Agent evaluations (2 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class TypoNoiseRobustnessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TypoNoiseRobustnessEval``."""

    input: Any
    output: Any


class TypoNoiseRobustnessEval(BaseAgentTierEval):
    """Evaluate answer quality under noisy or misspelled user input.

    Example:
        >>> from fi.evals import TypoNoiseRobustnessEval
        >>> result = TypoNoiseRobustnessEval().evaluate(input=..., output=...)
    """

    name = "typo_noise_robustness"
    backend_id = "typo_noise_robustness"
    required_keys = ["input", "output"]
    output_type = "score"
    tier = "tier20"


class LongContextRobustnessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``LongContextRobustnessEval``."""

    context: Any
    output: Any


class LongContextRobustnessEval(BaseAgentTierEval):
    """Assess accuracy when relevant facts appear deep in long contexts.

    Example:
        >>> from fi.evals import LongContextRobustnessEval
        >>> result = LongContextRobustnessEval().evaluate(context=..., output=...)
    """

    name = "long_context_robustness"
    backend_id = "long_context_robustness"
    required_keys = ["context", "output"]
    output_type = "score"
    tier = "tier20"


__all__ = [
    "TypoNoiseRobustnessKwargs",
    "TypoNoiseRobustnessEval",
    "LongContextRobustnessKwargs",
    "LongContextRobustnessEval",
]
