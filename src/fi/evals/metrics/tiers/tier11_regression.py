"""Tier 11: Metric regression detection evaluation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


class RegressionDetectionEval(BaseTierEval):
    """Detect score regressions between baseline and candidate metric snapshots."""

    name = "regression_detection"
    required_keys = ["baseline_scores", "candidate_scores"]
    output_type = "score"
    tier = "tier11"

    def _compute(
        self,
        baseline_scores: Mapping[str, float] | None = None,
        candidate_scores: Mapping[str, float] | None = None,
        tolerance: float = 0.02,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        base = dict(baseline_scores or {})
        cand = dict(candidate_scores or {})
        shared = sorted(set(base) & set(cand))
        if not shared:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="No shared metrics to compare for regressions.",
                metadata={"regressed": [], "checked": 0},
            )
        regressed: list[str] = []
        for metric in shared:
            if float(cand[metric]) < float(base[metric]) - float(tolerance):
                regressed.append(metric)
        score = clamp01(1.0 - (len(regressed) / len(shared)))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=(
                f"{len(regressed)}/{len(shared)} metrics regressed beyond {tolerance:.3f}"
                + (f": {', '.join(regressed)}." if regressed else ".")
            ),
            metadata={"regressed": regressed, "checked": len(shared), "tolerance": tolerance},
        )
