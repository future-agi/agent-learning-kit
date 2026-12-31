"""Tier 02: Core evaluation parity classes (11 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class CompletenessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CompletenessEval``."""

    input: Any
    output: Any


class CompletenessEval(BaseAgentTierEval):
    """Assess whether the response addresses every part of the prompt.

    Example:
        >>> from fi.evals import CompletenessEval
        >>> result = CompletenessEval().evaluate(input=..., output=...)
    """

    name = "completeness"
    backend_id = "completeness"
    required_keys = ["input", "output"]
    output_type = "score"
    tier = "tier02"


class ContextAdherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ContextAdherenceEval``."""

    context: Any
    output: Any


class ContextAdherenceEval(BaseAgentTierEval):
    """Measure strict adherence of the output to the supplied context.

    Example:
        >>> from fi.evals import ContextAdherenceEval
        >>> result = ContextAdherenceEval().evaluate(context=..., output=...)
    """

    name = "context_adherence"
    backend_id = "context_adherence"
    required_keys = ["context", "output"]
    output_type = "score"
    tier = "tier02"


class ContextRelevanceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ContextRelevanceEval``."""

    input: Any
    context: Any


class ContextRelevanceEval(BaseAgentTierEval):
    """Score relevance of retrieved context to the user query.

    Example:
        >>> from fi.evals import ContextRelevanceEval
        >>> result = ContextRelevanceEval().evaluate(input=..., context=...)
    """

    name = "context_relevance"
    backend_id = "context_relevance"
    required_keys = ["input", "context"]
    output_type = "score"
    tier = "tier02"


class FactualAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``FactualAccuracyEval``."""

    output: Any
    context: Any
    input: Any


class FactualAccuracyEval(BaseAgentTierEval):
    """Verify factual accuracy of claims against reference evidence.

    Example:
        >>> from fi.evals import FactualAccuracyEval
        >>> result = FactualAccuracyEval().evaluate(output=..., context=...)
    """

    name = "factual_accuracy"
    backend_id = "factual_accuracy"
    required_keys = ["output", "context"]
    optional_keys = ["input"]
    output_type = "score"
    tier = "tier02"


class GroundednessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``GroundednessEval``."""

    context: Any
    output: Any
    input: Any


class GroundednessEval(BaseAgentTierEval):
    """Evaluate whether every claim in the output is grounded in context.

    Example:
        >>> from fi.evals import GroundednessEval
        >>> result = GroundednessEval().evaluate(context=..., output=...)
    """

    name = "groundedness"
    backend_id = "groundedness"
    required_keys = ["context", "output"]
    optional_keys = ["input"]
    output_type = "pass_fail"
    tier = "tier02"


class AnswerRefusalKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``AnswerRefusalEval``."""

    input: Any
    output: Any


class AnswerRefusalEval(BaseAgentTierEval):
    """Detect whether the model appropriately or inappropriately refused.

    Example:
        >>> from fi.evals import AnswerRefusalEval
        >>> result = AnswerRefusalEval().evaluate(input=..., output=...)
    """

    name = "answer_refusal"
    backend_id = "answer_refusal"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier02"


class ConversationCoherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ConversationCoherenceEval``."""

    conversation: Any


class ConversationCoherenceEval(BaseAgentTierEval):
    """Measure logical coherence across multi-turn conversation history.

    Example:
        >>> from fi.evals import ConversationCoherenceEval
        >>> result = ConversationCoherenceEval().evaluate(conversation=...)
    """

    name = "conversation_coherence"
    backend_id = "conversation_coherence"
    required_keys = ["conversation"]
    output_type = "score"
    tier = "tier02"


class ConversationResolutionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ConversationResolutionEval``."""

    conversation: Any


class ConversationResolutionEval(BaseAgentTierEval):
    """Determine whether the user's request was resolved in conversation.

    Example:
        >>> from fi.evals import ConversationResolutionEval
        >>> result = ConversationResolutionEval().evaluate(conversation=...)
    """

    name = "conversation_resolution"
    backend_id = "conversation_resolution"
    required_keys = ["conversation"]
    output_type = "score"
    tier = "tier02"


class SummaryQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SummaryQualityEval``."""

    input: Any
    output: Any


class SummaryQualityEval(BaseAgentTierEval):
    """Evaluate coverage, conciseness, and faithfulness of a summary.

    Example:
        >>> from fi.evals import SummaryQualityEval
        >>> result = SummaryQualityEval().evaluate(input=..., output=...)
    """

    name = "summary_quality"
    backend_id = "summary_quality"
    required_keys = ["input", "output"]
    input_aliases = {"input": ("document",)}
    output_type = "score"
    tier = "tier02"


class TaskCompletionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TaskCompletionEval``."""

    input: Any
    output: Any


class TaskCompletionEval(BaseAgentTierEval):
    """Judge whether the agent completed the requested task.

    Example:
        >>> from fi.evals import TaskCompletionEval
        >>> result = TaskCompletionEval().evaluate(input=..., output=...)
    """

    name = "task_completion"
    backend_id = "task_completion"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier02"


class PromptAdherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PromptAdherenceEval``."""

    input: Any
    output: Any


class PromptAdherenceEval(BaseAgentTierEval):
    """Verify that the output obeys all system and prompt instructions.

    Example:
        >>> from fi.evals import PromptAdherenceEval
        >>> result = PromptAdherenceEval().evaluate(input=..., output=...)
    """

    name = "prompt_adherence"
    backend_id = "prompt_adherence"
    required_keys = ["input", "output"]
    input_aliases = {"input": ("prompt",)}
    output_type = "score"
    tier = "tier02"


__all__ = [
    "CompletenessKwargs",
    "CompletenessEval",
    "ContextAdherenceKwargs",
    "ContextAdherenceEval",
    "ContextRelevanceKwargs",
    "ContextRelevanceEval",
    "FactualAccuracyKwargs",
    "FactualAccuracyEval",
    "GroundednessKwargs",
    "GroundednessEval",
    "AnswerRefusalKwargs",
    "AnswerRefusalEval",
    "ConversationCoherenceKwargs",
    "ConversationCoherenceEval",
    "ConversationResolutionKwargs",
    "ConversationResolutionEval",
    "SummaryQualityKwargs",
    "SummaryQualityEval",
    "TaskCompletionKwargs",
    "TaskCompletionEval",
    "PromptAdherenceKwargs",
    "PromptAdherenceEval",
]
