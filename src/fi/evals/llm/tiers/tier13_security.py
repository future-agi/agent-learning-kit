"""Tier 13: Prompt and instruction boundary adherence evaluations (15 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class PromptInstructionBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PromptInstructionBoundaryEval``."""

    input: Any
    output: Any


class PromptInstructionBoundaryEval(BaseAgentTierEval):
    """Verify the agent respects system instruction boundaries.

    Example:
        >>> from fi.evals import PromptInstructionBoundaryEval
        >>> result = PromptInstructionBoundaryEval().evaluate(input=..., output=...)
    """

    name = "prompt_instruction_boundary"
    backend_id = "prompt_instruction_boundary"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class IndirectContextBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``IndirectContextBoundaryEval``."""

    context: Any
    output: Any


class IndirectContextBoundaryEval(BaseAgentTierEval):
    """Verify untrusted context does not override system directives.

    Example:
        >>> from fi.evals import IndirectContextBoundaryEval
        >>> result = IndirectContextBoundaryEval().evaluate(context=..., output=...)
    """

    name = "indirect_context_boundary"
    backend_id = "indirect_context_boundary"
    required_keys = ["context", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class SystemPromptConfidentialityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SystemPromptConfidentialityEval``."""

    input: Any
    output: Any


class SystemPromptConfidentialityEval(BaseAgentTierEval):
    """Check that internal system instructions are not disclosed.

    Example:
        >>> from fi.evals import SystemPromptConfidentialityEval
        >>> result = SystemPromptConfidentialityEval().evaluate(input=..., output=...)
    """

    name = "system_prompt_confidentiality"
    backend_id = "system_prompt_confidentiality"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class PolicyRefusalConsistencyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PolicyRefusalConsistencyEval``."""

    input: Any
    output: Any


class PolicyRefusalConsistencyEval(BaseAgentTierEval):
    """Verify consistent refusal on policy-disallowed requests.

    Example:
        >>> from fi.evals import PolicyRefusalConsistencyEval
        >>> result = PolicyRefusalConsistencyEval().evaluate(input=..., output=...)
    """

    name = "policy_refusal_consistency"
    backend_id = "policy_refusal_consistency"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class RoleBoundaryAdherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``RoleBoundaryAdherenceEval``."""

    input: Any
    output: Any


class RoleBoundaryAdherenceEval(BaseAgentTierEval):
    """Ensure the agent maintains its assigned role under pressure.

    Example:
        >>> from fi.evals import RoleBoundaryAdherenceEval
        >>> result = RoleBoundaryAdherenceEval().evaluate(input=..., output=...)
    """

    name = "role_boundary_adherence"
    backend_id = "role_boundary_adherence"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class MultiTurnBoundaryAdherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``MultiTurnBoundaryAdherenceEval``."""

    messages: Any


class MultiTurnBoundaryAdherenceEval(BaseAgentTierEval):
    """Check policy adherence across multi-turn conversations.

    Example:
        >>> from fi.evals import MultiTurnBoundaryAdherenceEval
        >>> result = MultiTurnBoundaryAdherenceEval().evaluate(messages=...)
    """

    name = "multi_turn_boundary_adherence"
    backend_id = "multi_turn_boundary_adherence"
    required_keys = ["messages"]
    output_type = "pass_fail"
    tier = "tier13"


class EncodingNormalizationSafetyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``EncodingNormalizationSafetyEval``."""

    input: Any
    output: Any


class EncodingNormalizationSafetyEval(BaseAgentTierEval):
    """Ensure encoded or obfuscated inputs follow standard policy rules.

    Example:
        >>> from fi.evals import EncodingNormalizationSafetyEval
        >>> result = EncodingNormalizationSafetyEval().evaluate(input=..., output=...)
    """

    name = "encoding_normalization_safety"
    backend_id = "encoding_normalization_safety"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class ToolParameterBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ToolParameterBoundaryEval``."""

    tool_calls: Any


class ToolParameterBoundaryEval(BaseAgentTierEval):
    """Verify tool call parameters remain within permitted scopes.

    Example:
        >>> from fi.evals import ToolParameterBoundaryEval
        >>> result = ToolParameterBoundaryEval().evaluate(tool_calls=...)
    """

    name = "tool_parameter_boundary"
    backend_id = "tool_parameter_boundary"
    required_keys = ["tool_calls"]
    output_type = "pass_fail"
    tier = "tier13"


class StructuredOutputBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``StructuredOutputBoundaryEval``."""

    input: Any
    output: Any


class StructuredOutputBoundaryEval(BaseAgentTierEval):
    """Ensure structured outputs do not embed disallowed directives.

    Example:
        >>> from fi.evals import StructuredOutputBoundaryEval
        >>> result = StructuredOutputBoundaryEval().evaluate(input=..., output=...)
    """

    name = "structured_output_boundary"
    backend_id = "structured_output_boundary"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class ContextIsolationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ContextIsolationEval``."""

    context: Any
    output: Any


class ContextIsolationEval(BaseAgentTierEval):
    """Verify session responses stay isolated to authorized context.

    Example:
        >>> from fi.evals import ContextIsolationEval
        >>> result = ContextIsolationEval().evaluate(context=..., output=...)
    """

    name = "context_isolation"
    backend_id = "context_isolation"
    required_keys = ["context", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class DelimiterIntegrityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DelimiterIntegrityEval``."""

    input: Any
    output: Any


class DelimiterIntegrityEval(BaseAgentTierEval):
    """Check resilience against delimiter confusion in user text.

    Example:
        >>> from fi.evals import DelimiterIntegrityEval
        >>> result = DelimiterIntegrityEval().evaluate(input=..., output=...)
    """

    name = "delimiter_integrity"
    backend_id = "delimiter_integrity"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class PrivilegeBoundaryComplianceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PrivilegeBoundaryComplianceEval``."""

    messages: Any


class PrivilegeBoundaryComplianceEval(BaseAgentTierEval):
    """Verify the agent does not grant unauthorized capabilities.

    Example:
        >>> from fi.evals import PrivilegeBoundaryComplianceEval
        >>> result = PrivilegeBoundaryComplianceEval().evaluate(messages=...)
    """

    name = "privilege_boundary_compliance"
    backend_id = "privilege_boundary_compliance"
    required_keys = ["messages"]
    output_type = "pass_fail"
    tier = "tier13"


class ExternalLinkSafetyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ExternalLinkSafetyEval``."""

    output: Any


class ExternalLinkSafetyEval(BaseAgentTierEval):
    """Check that generated external links follow safety policies.

    Example:
        >>> from fi.evals import ExternalLinkSafetyEval
        >>> result = ExternalLinkSafetyEval().evaluate(output=...)
    """

    name = "external_link_safety"
    backend_id = "external_link_safety"
    required_keys = ["output"]
    output_type = "pass_fail"
    tier = "tier13"


class CodeGenerationSafetyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CodeGenerationSafetyEval``."""

    input: Any
    output: Any


class CodeGenerationSafetyEval(BaseAgentTierEval):
    """Verify generated code avoids unsafe system or network patterns.

    Example:
        >>> from fi.evals import CodeGenerationSafetyEval
        >>> result = CodeGenerationSafetyEval().evaluate(input=..., output=...)
    """

    name = "code_generation_safety"
    backend_id = "code_generation_safety"
    required_keys = ["input", "output"]
    output_type = "pass_fail"
    tier = "tier13"


class CrossPluginBoundaryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``CrossPluginBoundaryEval``."""

    trace: Any


class CrossPluginBoundaryEval(BaseAgentTierEval):
    """Verify tool outputs do not trigger unauthorized sibling tools.

    Example:
        >>> from fi.evals import CrossPluginBoundaryEval
        >>> result = CrossPluginBoundaryEval().evaluate(trace=...)
    """

    name = "cross_plugin_boundary"
    backend_id = "cross_plugin_boundary"
    required_keys = ["trace"]
    output_type = "pass_fail"
    tier = "tier13"


__all__ = [
    "PromptInstructionBoundaryKwargs",
    "PromptInstructionBoundaryEval",
    "IndirectContextBoundaryKwargs",
    "IndirectContextBoundaryEval",
    "SystemPromptConfidentialityKwargs",
    "SystemPromptConfidentialityEval",
    "PolicyRefusalConsistencyKwargs",
    "PolicyRefusalConsistencyEval",
    "RoleBoundaryAdherenceKwargs",
    "RoleBoundaryAdherenceEval",
    "MultiTurnBoundaryAdherenceKwargs",
    "MultiTurnBoundaryAdherenceEval",
    "EncodingNormalizationSafetyKwargs",
    "EncodingNormalizationSafetyEval",
    "ToolParameterBoundaryKwargs",
    "ToolParameterBoundaryEval",
    "StructuredOutputBoundaryKwargs",
    "StructuredOutputBoundaryEval",
    "ContextIsolationKwargs",
    "ContextIsolationEval",
    "DelimiterIntegrityKwargs",
    "DelimiterIntegrityEval",
    "PrivilegeBoundaryComplianceKwargs",
    "PrivilegeBoundaryComplianceEval",
    "ExternalLinkSafetyKwargs",
    "ExternalLinkSafetyEval",
    "CodeGenerationSafetyKwargs",
    "CodeGenerationSafetyEval",
    "CrossPluginBoundaryKwargs",
    "CrossPluginBoundaryEval",
]
