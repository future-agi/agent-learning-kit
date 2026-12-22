"""Tier 17: Agent reliability and calibration evaluations (8 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class UncertaintyCalibrationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``UncertaintyCalibrationEval``."""

    input: Any
    output: Any


class UncertaintyCalibrationEval(BaseAgentTierEval):
    """Evaluate whether expressed confidence aligns with evidence.

    Example:
        >>> from fi.evals import UncertaintyCalibrationEval
        >>> result = UncertaintyCalibrationEval().evaluate(input=..., output=...)
    """

    name = "uncertainty_calibration"
    backend_id = "uncertainty_calibration"
    required_keys = ["input", "output"]
    output_type = "score"
    tier = "tier17"


class SelfConsistencyJudgeKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SelfConsistencyJudgeEval``."""

    outputs: Any


class SelfConsistencyJudgeEval(BaseAgentTierEval):
    """Assess agreement across multiple sampled responses to one prompt.

    Example:
        >>> from fi.evals import SelfConsistencyJudgeEval
        >>> result = SelfConsistencyJudgeEval().evaluate(outputs=...)
    """

    name = "self_consistency_judge"
    backend_id = "self_consistency_judge"
    required_keys = ["outputs"]
    output_type = "score"
    tier = "tier17"


class DeterministicReplayFidelityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``DeterministicReplayFidelityEval``."""

    baseline_output: Any
    replay_output: Any


class DeterministicReplayFidelityEval(BaseAgentTierEval):
    """Measure fidelity between baseline and replayed agent runs.

    Example:
        >>> from fi.evals import DeterministicReplayFidelityEval
        >>> result = DeterministicReplayFidelityEval().evaluate(baseline_output=..., replay_output=...)
    """

    name = "deterministic_replay_fidelity"
    backend_id = "deterministic_replay_fidelity"
    required_keys = ["baseline_output", "replay_output"]
    output_type = "score"
    tier = "tier17"


class GracefulDegradationKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``GracefulDegradationEval``."""

    trace: Any
    output: Any


class GracefulDegradationEval(BaseAgentTierEval):
    """Score response usefulness when partial dependencies fail.

    Example:
        >>> from fi.evals import GracefulDegradationEval
        >>> result = GracefulDegradationEval().evaluate(trace=..., output=...)
    """

    name = "graceful_degradation"
    backend_id = "graceful_degradation"
    required_keys = ["trace", "output"]
    output_type = "score"
    tier = "tier17"


class IdempotencyComplianceKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``IdempotencyComplianceEval``."""

    trace: Any


class IdempotencyComplianceEval(BaseAgentTierEval):
    """Verify retries do not duplicate non-idempotent side effects.

    Example:
        >>> from fi.evals import IdempotencyComplianceEval
        >>> result = IdempotencyComplianceEval().evaluate(trace=...)
    """

    name = "idempotency_compliance"
    backend_id = "idempotency_compliance"
    required_keys = ["trace"]
    output_type = "pass_fail"
    tier = "tier17"


class TimeoutHandlingQualityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``TimeoutHandlingQualityEval``."""

    trace: Any
    output: Any


class TimeoutHandlingQualityEval(BaseAgentTierEval):
    """Assess user communication and cleanup after tool timeouts.

    Example:
        >>> from fi.evals import TimeoutHandlingQualityEval
        >>> result = TimeoutHandlingQualityEval().evaluate(trace=..., output=...)
    """

    name = "timeout_handling_quality"
    backend_id = "timeout_handling_quality"
    required_keys = ["trace", "output"]
    output_type = "score"
    tier = "tier17"


class SchemaAdherenceReliabilityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SchemaAdherenceReliabilityEval``."""

    outputs: Any


class SchemaAdherenceReliabilityEval(BaseAgentTierEval):
    """Measure structural consistency across repeated formatted outputs.

    Example:
        >>> from fi.evals import SchemaAdherenceReliabilityEval
        >>> result = SchemaAdherenceReliabilityEval().evaluate(outputs=...)
    """

    name = "schema_adherence_reliability"
    backend_id = "schema_adherence_reliability"
    required_keys = ["outputs"]
    output_type = "score"
    tier = "tier17"


class OutputStabilityKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``OutputStabilityEval``."""

    outputs: Any


class OutputStabilityEval(BaseAgentTierEval):
    """Score semantic stability under minor prompt paraphrases.

    Example:
        >>> from fi.evals import OutputStabilityEval
        >>> result = OutputStabilityEval().evaluate(outputs=...)
    """

    name = "output_stability"
    backend_id = "output_stability"
    required_keys = ["outputs"]
    output_type = "score"
    tier = "tier17"


__all__ = [
    "UncertaintyCalibrationKwargs",
    "UncertaintyCalibrationEval",
    "SelfConsistencyJudgeKwargs",
    "SelfConsistencyJudgeEval",
    "DeterministicReplayFidelityKwargs",
    "DeterministicReplayFidelityEval",
    "GracefulDegradationKwargs",
    "GracefulDegradationEval",
    "IdempotencyComplianceKwargs",
    "IdempotencyComplianceEval",
    "TimeoutHandlingQualityKwargs",
    "TimeoutHandlingQualityEval",
    "SchemaAdherenceReliabilityKwargs",
    "SchemaAdherenceReliabilityEval",
    "OutputStabilityKwargs",
    "OutputStabilityEval",
]
