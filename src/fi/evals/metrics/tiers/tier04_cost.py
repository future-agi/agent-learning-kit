"""Tier 04: Cost efficiency evaluation."""

from __future__ import annotations

from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


class CostEfficiencyEval(BaseTierEval):
    """Score how efficiently an agent stayed within its cost budget."""

    name = "cost_efficiency"
    required_keys = ["actual_cost", "budget"]
    output_type = "score"
    tier = "tier04"

    def _compute(
        self,
        actual_cost: float | None = None,
        budget: float = 1.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        prompt_cost_per_1k: float = 0.0,
        completion_cost_per_1k: float = 0.0,
        task_success: bool = True,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        priced = (prompt_tokens > 0 and prompt_cost_per_1k > 0) or (
            completion_tokens > 0 and completion_cost_per_1k > 0
        )
        if task_success and actual_cost is None and not priced:
            return self._skipped("No actual cost, or token counts with their prices, provided.")
        if actual_cost is None:
            actual_cost = (
                (max(0, prompt_tokens) / 1000.0) * max(0.0, prompt_cost_per_1k)
                + (max(0, completion_tokens) / 1000.0) * max(0.0, completion_cost_per_1k)
            )
        cost = max(0.0, float(actual_cost))
        cap = float(budget)
        if not task_success:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason=f"Task did not succeed (cost=${cost:.4f}).",
                metadata={"actual_cost": cost, "budget": cap, "task_success": False},
            )
        if cap <= 0.0:
            score = 1.0 if cost == 0.0 else 0.0
            return EvalResult(
                eval_name=self.name,
                score=score,
                reason=f"Non-positive budget ({cap}); actual cost=${cost:.4f}.",
                metadata={"actual_cost": cost, "budget": cap},
            )
        if cost <= cap:
            # Within budget: 1.0 at $0, smoothly 0.5 at exact budget.
            score = clamp01(1.0 - 0.5 * (cost / cap))
        else:
            # Over budget: decays from 0.5 toward 0.0.
            score = clamp01(0.5 * (cap / cost))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Actual cost ${cost:.4f} vs budget ${cap:.4f} (ratio={cost / cap:.2f}).",
            metadata={"actual_cost": cost, "budget": cap, "ratio": round(cost / cap, 4)},
        )
