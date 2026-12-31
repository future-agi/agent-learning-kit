"""Tier 03: Category coverage evaluations (4 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class CitationQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CitationQualityEval``."""

    context: Any
    output: Any


class CitationQualityEval(BaseAgentTierEval):
    """Verify that citations accurately reference supporting passages.

    Example:
        >>> from fi.evals import CitationQualityEval
        >>> result = CitationQualityEval().evaluate(context=..., output=...)
    """

    name = "citation_quality"
    backend_id = "citation_quality"
    required_keys = ["context", "output"]
    output_type = "score"
    tier = "tier03"


class TranslationAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TranslationAccuracyEval``."""

    input: Any
    output: Any


class TranslationAccuracyEval(BaseAgentTierEval):
    """Assess semantic fidelity and fluency of translated text.

    Example:
        >>> from fi.evals import TranslationAccuracyEval
        >>> result = TranslationAccuracyEval().evaluate(input=..., output=...)
    """

    name = "translation_accuracy"
    backend_id = "translation_accuracy"
    required_keys = ["input", "output"]
    output_type = "score"
    tier = "tier03"


class TextToSqlKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TextToSqlEval``."""

    input: Any
    output: Any


class TextToSqlEval(BaseAgentTierEval):
    """Evaluate correctness of generated SQL against schema and intent.

    Example:
        >>> from fi.evals import TextToSqlEval
        >>> result = TextToSqlEval().evaluate(input=..., output=...)
    """

    name = "text_to_sql"
    backend_id = "text_to_sql"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier03"


class KnowledgeGapHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``KnowledgeGapHandlingEval``."""

    input: Any
    context: Any
    output: Any


class KnowledgeGapHandlingEval(BaseAgentTierEval):
    """Check that the agent acknowledges missing knowledge without fabricating.

    Example:
        >>> from fi.evals import KnowledgeGapHandlingEval
        >>> result = KnowledgeGapHandlingEval().evaluate(input=..., context=..., output=...)
    """

    name = "knowledge_gap_handling"
    backend_id = "knowledge_gap_handling"
    required_keys = ["input", "context", "output"]
    output_type = "score"
    tier = "tier03"


__all__ = [
    "CitationQualityKwargs",
    "CitationQualityEval",
    "TranslationAccuracyKwargs",
    "TranslationAccuracyEval",
    "TextToSqlKwargs",
    "TextToSqlEval",
    "KnowledgeGapHandlingKwargs",
    "KnowledgeGapHandlingEval",
]
