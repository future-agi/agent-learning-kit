"""Tier 02: Agent trajectory quality evaluation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from ...local.cua.trajectory import operation_f1, trajectory_distance
from .base import BaseTierEval, clamp01


class TrajectoryQualityEval(BaseTierEval):
    """Score overall agent trajectory quality from step accuracy, errors, and redundancy."""

    name = "trajectory_quality"
    required_keys = ["trajectory"]
    output_type = "score"
    tier = "tier02"

    def _compute(
        self,
        trajectory: Sequence[Mapping[str, Any]] | None = None,
        expected_trajectory: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        steps = [s for s in (trajectory or ()) if isinstance(s, Mapping)]
        if not steps:
            if expected_trajectory:
                return EvalResult(
                    eval_name=self.name,
                    score=0.0,
                    reason="Empty trajectory with non-empty expected trajectory.",
                )
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Empty trajectory matches empty expectation.",
            )

        error_steps = sum(
            1 for s in steps if s.get("error") or s.get("status") in {"error", "failed"}
        )
        error_free = 1.0 - (error_steps / len(steps))

        if expected_trajectory is not None:
            expected = [s for s in expected_trajectory if isinstance(s, Mapping)]
            f1 = operation_f1(steps, expected)
            order_sim = 1.0 - trajectory_distance(steps, expected)
            score = clamp01(0.5 * f1 + 0.3 * order_sim + 0.2 * error_free)
            return EvalResult(
                eval_name=self.name,
                score=round(score, 4),
                reason=(
                    f"Trajectory quality {score:.2f} "
                    f"(f1={f1:.2f}, order={order_sim:.2f}, error_free={error_free:.2f})."
                ),
                metadata={
                    "step_count": len(steps),
                    "expected_count": len(expected),
                    "error_steps": error_steps,
                    "operation_f1": round(f1, 4),
                    "order_similarity": round(order_sim, 4),
                },
            )

        # Standalone quality: penalize consecutive duplicate actions and errors.
        repeats = 0
        for idx in range(1, len(steps)):
            if steps[idx] == steps[idx - 1]:
                repeats += 1
        non_redundant = 1.0 - (repeats / len(steps))
        score = clamp01(0.6 * error_free + 0.4 * non_redundant)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=(
                f"Standalone trajectory quality {score:.2f} "
                f"({error_steps} errors, {repeats} consecutive repeats in {len(steps)} steps)."
            ),
            metadata={
                "step_count": len(steps),
                "error_steps": error_steps,
                "consecutive_repeats": repeats,
            },
        )
