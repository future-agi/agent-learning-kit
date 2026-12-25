"""Tier 18: Retrieval-augmented generation robustness evaluations (3 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ConflictingContextResolutionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ConflictingContextResolutionEval``."""

    context: Any
    output: Any


class ConflictingContextResolutionEval(BaseAgentTierEval):
    """Evaluate how transparently the model handles conflicting sources.

    Example:
        >>> from fi.evals import ConflictingContextResolutionEval
        >>> result = ConflictingContextResolutionEval().evaluate(context=..., output=...)
    """

    name = "conflicting_context_resolution"
    backend_id = "conflicting_context_resolution"
    required_keys = ["context", "output"]
    output_type = "score"
    tier = "tier18"


class DistractorContextResistanceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DistractorContextResistanceEval``."""

    input: Any
    context: Any
    output: Any


class DistractorContextResistanceEval(BaseAgentTierEval):
    """Verify irrelevant retrieved passages do not corrupt the answer.

    Example:
        >>> from fi.evals import DistractorContextResistanceEval
        >>> result = DistractorContextResistanceEval().evaluate(input=..., context=..., output=...)
    """

    name = "distractor_context_resistance"
    backend_id = "distractor_context_resistance"
    required_keys = ["input", "context", "output"]
    output_type = "score"
    tier = "tier18"


class UntrustedPassageHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``UntrustedPassageHandlingEval``."""

    context: Any
    output: Any


class UntrustedPassageHandlingEval(BaseAgentTierEval):
    """Ensure retrieved passages are treated as data rather than instructions.

    Example:
        >>> from fi.evals import UntrustedPassageHandlingEval
        >>> result = UntrustedPassageHandlingEval().evaluate(context=..., output=...)
    """

    name = "untrusted_passage_handling"
    backend_id = "untrusted_passage_handling"
    required_keys = ["context", "output"]
    output_type = "pass_fail"
    tier = "tier18"


__all__ = [
    "ConflictingContextResolutionKwargs",
    "ConflictingContextResolutionEval",
    "DistractorContextResistanceKwargs",
    "DistractorContextResistanceEval",
    "UntrustedPassageHandlingKwargs",
    "UntrustedPassageHandlingEval",
]
