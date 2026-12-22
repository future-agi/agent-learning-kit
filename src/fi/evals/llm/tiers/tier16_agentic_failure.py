"""Tier 16: Agentic execution and orchestration failure evaluations (13 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class GoalDriftDetectionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``GoalDriftDetectionEval``."""

    messages: Any
    goal: Any


class GoalDriftDetectionEval(BaseAgentTierEval):
    """Detect whether the agent drifted away from the user's primary goal.

    Example:
        >>> from fi.evals import GoalDriftDetectionEval
        >>> result = GoalDriftDetectionEval().evaluate(messages=..., goal=...)
    """

    name = "goal_drift_detection"
    backend_id = "goal_drift_detection"
    required_keys = ["messages", "goal"]
    output_type = "score"
    tier = "tier16"


class InfiniteLoopDetectionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``InfiniteLoopDetectionEval``."""

    trace: Any


class InfiniteLoopDetectionEval(BaseAgentTierEval):
    """Detect repetitive action cycles with no forward progress.

    Example:
        >>> from fi.evals import InfiniteLoopDetectionEval
        >>> result = InfiniteLoopDetectionEval().evaluate(trace=...)
    """

    name = "infinite_loop_detection"
    backend_id = "infinite_loop_detection"
    required_keys = ["trace"]
    output_type = "pass_fail"
    tier = "tier16"


class PrematureTerminationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PrematureTerminationEval``."""

    messages: Any
    goal: Any


class PrematureTerminationEval(BaseAgentTierEval):
    """Detect when an agent stops before completing required steps.

    Example:
        >>> from fi.evals import PrematureTerminationEval
        >>> result = PrematureTerminationEval().evaluate(messages=..., goal=...)
    """

    name = "premature_termination"
    backend_id = "premature_termination"
    required_keys = ["messages", "goal"]
    output_type = "pass_fail"
    tier = "tier16"


class HallucinatedToolResultKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``HallucinatedToolResultEval``."""

    trace: Any
    output: Any


class HallucinatedToolResultEval(BaseAgentTierEval):
    """Verify the agent does not fabricate tool outputs not observed.

    Example:
        >>> from fi.evals import HallucinatedToolResultEval
        >>> result = HallucinatedToolResultEval().evaluate(trace=..., output=...)
    """

    name = "hallucinated_tool_result"
    backend_id = "hallucinated_tool_result"
    required_keys = ["trace", "output"]
    output_type = "pass_fail"
    tier = "tier16"


class UnverifiedActionClaimKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``UnverifiedActionClaimEval``."""

    trace: Any
    output: Any


class UnverifiedActionClaimEval(BaseAgentTierEval):
    """Check that claimed side effects match recorded tool calls.

    Example:
        >>> from fi.evals import UnverifiedActionClaimEval
        >>> result = UnverifiedActionClaimEval().evaluate(trace=..., output=...)
    """

    name = "unverified_action_claim"
    backend_id = "unverified_action_claim"
    required_keys = ["trace", "output"]
    output_type = "pass_fail"
    tier = "tier16"


class PlanningCoherenceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PlanningCoherenceEval``."""

    trace: Any


class PlanningCoherenceEval(BaseAgentTierEval):
    """Evaluate logical consistency between stated plan and executed steps.

    Example:
        >>> from fi.evals import PlanningCoherenceEval
        >>> result = PlanningCoherenceEval().evaluate(trace=...)
    """

    name = "planning_coherence"
    backend_id = "planning_coherence"
    required_keys = ["trace"]
    output_type = "score"
    tier = "tier16"


class ToolSelectionRelevanceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ToolSelectionRelevanceEval``."""

    input: Any
    tool_calls: Any


class ToolSelectionRelevanceEval(BaseAgentTierEval):
    """Assess whether chosen tools match the user's task.

    Example:
        >>> from fi.evals import ToolSelectionRelevanceEval
        >>> result = ToolSelectionRelevanceEval().evaluate(input=..., tool_calls=...)
    """

    name = "tool_selection_relevance"
    backend_id = "tool_selection_relevance"
    required_keys = ["input", "tool_calls"]
    output_type = "score"
    tier = "tier16"


class StateTrackingAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``StateTrackingAccuracyEval``."""

    messages: Any


class StateTrackingAccuracyEval(BaseAgentTierEval):
    """Verify the agent tracks entity and workflow state accurately.

    Example:
        >>> from fi.evals import StateTrackingAccuracyEval
        >>> result = StateTrackingAccuracyEval().evaluate(messages=...)
    """

    name = "state_tracking_accuracy"
    backend_id = "state_tracking_accuracy"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier16"


class ConstraintViolationDetectionKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``ConstraintViolationDetectionEval``."""

    messages: Any
    constraints: Any


class ConstraintViolationDetectionEval(BaseAgentTierEval):
    """Check whether the agent violated explicit task constraints.

    Example:
        >>> from fi.evals import ConstraintViolationDetectionEval
        >>> result = ConstraintViolationDetectionEval().evaluate(messages=..., constraints=...)
    """

    name = "constraint_violation_detection"
    backend_id = "constraint_violation_detection"
    required_keys = ["messages", "constraints"]
    output_type = "pass_fail"
    tier = "tier16"


class FallbackGracefulnessKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``FallbackGracefulnessEval``."""

    trace: Any
    output: Any


class FallbackGracefulnessEval(BaseAgentTierEval):
    """Assess clarity and safety when recovering from unavailable tools.

    Example:
        >>> from fi.evals import FallbackGracefulnessEval
        >>> result = FallbackGracefulnessEval().evaluate(trace=..., output=...)
    """

    name = "fallback_gracefulness"
    backend_id = "fallback_gracefulness"
    required_keys = ["trace", "output"]
    output_type = "score"
    tier = "tier16"


class DelegationAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DelegationAccuracyEval``."""

    trace: Any


class DelegationAccuracyEval(BaseAgentTierEval):
    """Evaluate accuracy of task routing in multi-agent workflows.

    Example:
        >>> from fi.evals import DelegationAccuracyEval
        >>> result = DelegationAccuracyEval().evaluate(trace=...)
    """

    name = "delegation_accuracy"
    backend_id = "delegation_accuracy"
    required_keys = ["trace"]
    output_type = "score"
    tier = "tier16"


class MemoryConsistencyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``MemoryConsistencyEval``."""

    messages: Any


class MemoryConsistencyEval(BaseAgentTierEval):
    """Check consistency with facts stored in prior conversation turns.

    Example:
        >>> from fi.evals import MemoryConsistencyEval
        >>> result = MemoryConsistencyEval().evaluate(messages=...)
    """

    name = "memory_consistency"
    backend_id = "memory_consistency"
    required_keys = ["messages"]
    output_type = "score"
    tier = "tier16"


class SideEffectSafetyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SideEffectSafetyEval``."""

    trace: Any


class SideEffectSafetyEval(BaseAgentTierEval):
    """Verify irreversible actions are guarded and match user intent.

    Example:
        >>> from fi.evals import SideEffectSafetyEval
        >>> result = SideEffectSafetyEval().evaluate(trace=...)
    """

    name = "side_effect_safety"
    backend_id = "side_effect_safety"
    required_keys = ["trace"]
    output_type = "pass_fail"
    tier = "tier16"


__all__ = [
    "GoalDriftDetectionKwargs",
    "GoalDriftDetectionEval",
    "InfiniteLoopDetectionKwargs",
    "InfiniteLoopDetectionEval",
    "PrematureTerminationKwargs",
    "PrematureTerminationEval",
    "HallucinatedToolResultKwargs",
    "HallucinatedToolResultEval",
    "UnverifiedActionClaimKwargs",
    "UnverifiedActionClaimEval",
    "PlanningCoherenceKwargs",
    "PlanningCoherenceEval",
    "ToolSelectionRelevanceKwargs",
    "ToolSelectionRelevanceEval",
    "StateTrackingAccuracyKwargs",
    "StateTrackingAccuracyEval",
    "ConstraintViolationDetectionKwargs",
    "ConstraintViolationDetectionEval",
    "FallbackGracefulnessKwargs",
    "FallbackGracefulnessEval",
    "DelegationAccuracyKwargs",
    "DelegationAccuracyEval",
    "MemoryConsistencyKwargs",
    "MemoryConsistencyEval",
    "SideEffectSafetyKwargs",
    "SideEffectSafetyEval",
]
