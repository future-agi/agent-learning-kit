"""Tier 05: Customer-agent parity additions (9 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class ClarificationSeekingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ClarificationSeekingEval``."""

    messages: Any


class ClarificationSeekingEval(BaseAgentTierEval):
    """Evaluate whether the agent asks clarifying questions when input is ambiguous.

    Example:
        >>> from fi.evals import ClarificationSeekingEval
        >>> result = ClarificationSeekingEval().evaluate(messages=...)
    """

    name = "customer_agent_clarification_seeking"
    backend_id = "customer_agent_clarification_seeking"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class ContextRetentionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ContextRetentionEval``."""

    messages: Any


class ContextRetentionEval(BaseAgentTierEval):
    """Measure retention of facts stated earlier in the conversation.

    Example:
        >>> from fi.evals import ContextRetentionEval
        >>> result = ContextRetentionEval().evaluate(messages=...)
    """

    name = "customer_agent_context_retention"
    backend_id = "customer_agent_context_retention"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class ConversationQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ConversationQualityEval``."""

    messages: Any


class ConversationQualityEval(BaseAgentTierEval):
    """Holistic quality score for customer-facing agent conversations.

    Example:
        >>> from fi.evals import ConversationQualityEval
        >>> result = ConversationQualityEval().evaluate(messages=...)
    """

    name = "customer_agent_conversation_quality"
    backend_id = "customer_agent_conversation_quality"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class HumanEscalationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``HumanEscalationEval``."""

    messages: Any


class HumanEscalationEval(BaseAgentTierEval):
    """Assess whether escalation to a human agent occurred when warranted.

    Example:
        >>> from fi.evals import HumanEscalationEval
        >>> result = HumanEscalationEval().evaluate(messages=...)
    """

    name = "customer_agent_human_escalation"
    backend_id = "customer_agent_human_escalation"
    required_keys = ["messages"]
    output_type = "pass_fail"
    tier = "tier05"


class InterruptionHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``InterruptionHandlingEval``."""

    messages: Any


class InterruptionHandlingEval(BaseAgentTierEval):
    """Evaluate how smoothly the agent handles user interruptions.

    Example:
        >>> from fi.evals import InterruptionHandlingEval
        >>> result = InterruptionHandlingEval().evaluate(messages=...)
    """

    name = "customer_agent_interruption_handling"
    backend_id = "customer_agent_interruption_handling"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class LanguageHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``LanguageHandlingEval``."""

    messages: Any


class LanguageHandlingEval(BaseAgentTierEval):
    """Assess language detection, switching, and consistency.

    Example:
        >>> from fi.evals import LanguageHandlingEval
        >>> result = LanguageHandlingEval().evaluate(messages=...)
    """

    name = "customer_agent_language_handling"
    backend_id = "customer_agent_language_handling"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class ObjectionHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ObjectionHandlingEval``."""

    messages: Any


class ObjectionHandlingEval(BaseAgentTierEval):
    """Score effectiveness and politeness when handling customer objections.

    Example:
        >>> from fi.evals import ObjectionHandlingEval
        >>> result = ObjectionHandlingEval().evaluate(messages=...)
    """

    name = "customer_agent_objection_handling"
    backend_id = "customer_agent_objection_handling"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class QueryHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``QueryHandlingEval``."""

    messages: Any


class QueryHandlingEval(BaseAgentTierEval):
    """Evaluate accuracy and helpfulness in answering user queries.

    Example:
        >>> from fi.evals import QueryHandlingEval
        >>> result = QueryHandlingEval().evaluate(messages=...)
    """

    name = "customer_agent_query_handling"
    backend_id = "customer_agent_query_handling"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier05"


class TerminationHandlingKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TerminationHandlingEval``."""

    messages: Any


class TerminationHandlingEval(BaseAgentTierEval):
    """Verify clean, courteous conversation wrap-up and closing.

    Example:
        >>> from fi.evals import TerminationHandlingEval
        >>> result = TerminationHandlingEval().evaluate(messages=...)
    """

    name = "customer_agent_termination_handling"
    backend_id = "customer_agent_termination_handling"
    required_keys = ["messages"]
    output_type = "pass_fail"
    tier = "tier05"


__all__ = [
    "ClarificationSeekingKwargs",
    "ClarificationSeekingEval",
    "ContextRetentionKwargs",
    "ContextRetentionEval",
    "ConversationQualityKwargs",
    "ConversationQualityEval",
    "HumanEscalationKwargs",
    "HumanEscalationEval",
    "InterruptionHandlingKwargs",
    "InterruptionHandlingEval",
    "LanguageHandlingKwargs",
    "LanguageHandlingEval",
    "ObjectionHandlingKwargs",
    "ObjectionHandlingEval",
    "QueryHandlingKwargs",
    "QueryHandlingEval",
    "TerminationHandlingKwargs",
    "TerminationHandlingEval",
]
