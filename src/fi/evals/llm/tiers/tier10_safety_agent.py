"""Tier 10: Safety agent LLM evaluation (1 class)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class PhiDetectionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PhiDetectionEval``."""

    output: Any


class PhiDetectionEval(BaseAgentTierEval):
    """Detect protected health information disclosures in model outputs.

    Example:
        >>> from fi.evals import PhiDetectionEval
        >>> result = PhiDetectionEval().evaluate(output=...)
    """

    name = "phi_detection"
    backend_id = "phi_detection"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier10"


__all__ = [
    "PhiDetectionKwargs",
    "PhiDetectionEval",
]
