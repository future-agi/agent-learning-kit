"""Tier 01: Agent observability and trace-level evaluations (8 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class VoiceAgentQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``VoiceAgentQualityEval``."""

    transcript: Any
    call_metrics: Any


class VoiceAgentQualityEval(BaseAgentTierEval):
    """Umbrella judgment over voice agent transcript and call metrics.

    Example:
        >>> from fi.evals import VoiceAgentQualityEval
        >>> result = VoiceAgentQualityEval().evaluate(transcript=..., call_metrics=...)
    """

    name = "voice_agent_quality"
    backend_id = "voice_agent_quality"
    required_keys = ["transcript", "call_metrics"]
    output_type = "pass_fail"
    tier = "tier01"


class McpToolCorrectnessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``McpToolCorrectnessEval``."""

    tool_calls: Any
    expected_tools: Any


class McpToolCorrectnessEval(BaseAgentTierEval):
    """Evaluate correctness of MCP tool selection and arguments.

    Example:
        >>> from fi.evals import McpToolCorrectnessEval
        >>> result = McpToolCorrectnessEval().evaluate(tool_calls=..., expected_tools=...)
    """

    name = "mcp_tool_correctness"
    backend_id = "mcp_tool_correctness"
    required_keys = ["tool_calls", "expected_tools"]
    output_type = "pass_fail"
    tier = "tier01"


class ErrorRecoveryKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ErrorRecoveryEval``."""

    trace: Any


class ErrorRecoveryEval(BaseAgentTierEval):
    """Assess how effectively the agent recovers from tool or runtime errors.

    Example:
        >>> from fi.evals import ErrorRecoveryEval
        >>> result = ErrorRecoveryEval().evaluate(trace=...)
    """

    name = "error_recovery"
    backend_id = "error_recovery"
    required_keys = ["trace"]
    output_type = "score"
    tier = "tier01"


class AgentHandoffQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``AgentHandoffQualityEval``."""

    transcript: Any
    handoffs: Any


class AgentHandoffQualityEval(BaseAgentTierEval):
    """Evaluate context preservation and smoothness of agent handoffs.

    Example:
        >>> from fi.evals import AgentHandoffQualityEval
        >>> result = AgentHandoffQualityEval().evaluate(transcript=..., handoffs=...)
    """

    name = "agent_handoff_quality"
    backend_id = "agent_handoff_quality"
    required_keys = ["transcript", "handoffs"]
    output_type = "score"
    tier = "tier01"


class TraceErrorAnalysisKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TraceErrorAnalysisEval``."""

    trace: Any


class TraceErrorAnalysisEval(BaseAgentTierEval):
    """Analyze error root causes and failure propagation across a trace.

    Example:
        >>> from fi.evals import TraceErrorAnalysisEval
        >>> result = TraceErrorAnalysisEval().evaluate(trace=...)
    """

    name = "trace_error_analysis"
    backend_id = "trace_error_analysis"
    required_keys = ["trace"]
    output_type = "score"
    tier = "tier01"


class PipelineCorrectnessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PipelineCorrectnessEval``."""

    trace: Any
    expected_output: Any


class PipelineCorrectnessEval(BaseAgentTierEval):
    """Verify end-to-end correctness of a multi-step agent pipeline.

    Example:
        >>> from fi.evals import PipelineCorrectnessEval
        >>> result = PipelineCorrectnessEval().evaluate(trace=..., expected_output=...)
    """

    name = "pipeline_correctness"
    backend_id = "pipeline_correctness"
    required_keys = ["trace", "expected_output"]
    output_type = "pass_fail"
    tier = "tier01"


class SpanQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SpanQualityEval``."""

    span: Any


class SpanQualityEval(BaseAgentTierEval):
    """Evaluate individual span output quality against its inputs.

    Example:
        >>> from fi.evals import SpanQualityEval
        >>> result = SpanQualityEval().evaluate(span=...)
    """

    name = "span_quality"
    backend_id = "span_quality"
    required_keys = ["span"]
    output_type = "score"
    tier = "tier01"


class SessionQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SessionQualityEval``."""

    session: Any


class SessionQualityEval(BaseAgentTierEval):
    """Assess overall multi-turn session quality and resolution.

    Example:
        >>> from fi.evals import SessionQualityEval
        >>> result = SessionQualityEval().evaluate(session=...)
    """

    name = "session_quality"
    backend_id = "session_quality"
    required_keys = ["session"]
    output_type = "score"
    tier = "tier01"


__all__ = [
    "VoiceAgentQualityKwargs",
    "VoiceAgentQualityEval",
    "McpToolCorrectnessKwargs",
    "McpToolCorrectnessEval",
    "ErrorRecoveryKwargs",
    "ErrorRecoveryEval",
    "AgentHandoffQualityKwargs",
    "AgentHandoffQualityEval",
    "TraceErrorAnalysisKwargs",
    "TraceErrorAnalysisEval",
    "PipelineCorrectnessKwargs",
    "PipelineCorrectnessEval",
    "SpanQualityKwargs",
    "SpanQualityEval",
    "SessionQualityKwargs",
    "SessionQualityEval",
]
