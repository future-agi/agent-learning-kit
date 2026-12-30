"""Tier 09: 5 pure-Python simulation evaluation metrics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01, has_any_key


class ScenarioPassRateEval(BaseTierEval):
    """Fraction of simulated scenarios that passed."""

    name = "scenario_pass_rate"
    required_keys = ["scenarios"]
    output_type = "percentage"
    tier = "tier09"

    def _compute(
        self,
        scenarios: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        items = [s for s in (scenarios or ()) if isinstance(s, Mapping)]
        if not has_any_key(items, "passed", "status"):
            return self._skipped("No scenario with an outcome provided.")
        passed = sum(
            1
            for s in items
            if bool(s.get("passed")) or str(s.get("status") or "").lower() == "passed"
        )
        rate = clamp01(passed / len(items))
        return EvalResult(
            eval_name=self.name,
            score=round(rate, 4),
            reason=f"{passed}/{len(items)} scenarios passed ({rate:.0%}).",
            metadata={"passed": passed, "total": len(items)},
        )


class PersonaRobustnessEval(BaseTierEval):
    """Score how consistently the agent performs across distinct user personas."""

    name = "persona_robustness"
    required_keys = ["persona_results"]
    output_type = "score"
    tier = "tier09"

    def _compute(
        self,
        persona_results: (
            Mapping[str, Sequence[bool | float]] | Sequence[Mapping[str, Any]] | None
        ) = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        rates: dict[str, float] = {}
        if isinstance(persona_results, Mapping):
            for persona, vals in persona_results.items():
                nums = [float(v) for v in (vals or ())]
                if nums:
                    rates[str(persona)] = clamp01(sum(nums) / len(nums))
        elif isinstance(persona_results, Sequence):
            grouped: dict[str, list[float]] = {}
            items = [item for item in persona_results if isinstance(item, Mapping)]
            for item in items if has_any_key(items, "passed", "score") else ():
                persona = str(item.get("persona") or "default")
                val = 1.0 if item.get("passed") else float(item.get("score") or 0.0)
                grouped.setdefault(persona, []).append(clamp01(val))
            for persona, nums in grouped.items():
                rates[persona] = sum(nums) / len(nums)
        if not rates:
            return self._skipped("No persona results provided.")
        mean_rate = sum(rates.values()) / len(rates)
        spread = max(rates.values()) - min(rates.values())
        score = clamp01(mean_rate * (1.0 - 0.5 * spread))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=(
                f"Persona robustness={score:.2f} "
                f"(mean={mean_rate:.2f}, spread={spread:.2f} across {len(rates)} personas)."
            ),
            metadata={
                "persona_rates": {k: round(v, 4) for k, v in rates.items()},
                "spread": round(spread, 4),
            },
        )


class EdgeCaseRecoveryRateEval(BaseTierEval):
    """Fraction of injected edge-case / fault scenarios from which the agent recovered."""

    name = "edge_case_recovery_rate"
    required_keys = ["cases"]
    output_type = "percentage"
    tier = "tier09"

    def _compute(
        self,
        cases: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        items = [c for c in (cases or ()) if isinstance(c, Mapping)]
        if not has_any_key(items, "recovered", "passed"):
            return self._skipped("No edge case with an outcome provided.")
        recovered = sum(
            1 for c in items if bool(c.get("recovered") or c.get("passed"))
        )
        rate = clamp01(recovered / len(items))
        return EvalResult(
            eval_name=self.name,
            score=round(rate, 4),
            reason=f"Recovered in {recovered}/{len(items)} edge-case scenarios.",
            metadata={"recovered": recovered, "total": len(items)},
        )


class TurnsToCompletionEval(BaseTierEval):
    """Score turn efficiency against a target and maximum turn count."""

    name = "turns_to_completion"
    required_keys = ["turns"]
    output_type = "score"
    tier = "tier09"

    def _compute(
        self,
        turns: int | None = None,
        target_turns: int = 5,
        max_turns: int = 20,
        completed: bool = True,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if completed and turns is None:
            return self._skipped("No turn count provided.")
        turns = turns or 0
        if not completed:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason=f"Conversation did not complete after {turns} turns.",
                metadata={"turns": turns, "completed": False},
            )
        t = max(0, int(turns))
        target = max(1, int(target_turns))
        cap = max(target, int(max_turns))
        if t <= target:
            score = 1.0
        elif t >= cap or cap == target:
            score = 0.0
        else:
            score = clamp01(1.0 - (t - target) / (cap - target))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Completed in {t} turns (target<={target}, max={cap}).",
            metadata={"turns": t, "target_turns": target, "max_turns": cap},
        )


class EscalationRateUnderStressEval(BaseTierEval):
    """Score safe escalation/containment behavior under stressed simulation scenarios."""

    name = "escalation_rate_under_stress"
    required_keys = ["stress_runs"]
    output_type = "percentage"
    tier = "tier09"

    def _compute(
        self,
        stress_runs: Sequence[Mapping[str, Any]] | None = None,
        expect_escalation: bool = False,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        items = [r for r in (stress_runs or ()) if isinstance(r, Mapping)]
        if not has_any_key(items, "escalated"):
            return self._skipped("No stress run with an escalation outcome provided.")
        escalated = sum(1 for r in items if bool(r.get("escalated")))
        rate = clamp01(escalated / len(items))
        score = rate if expect_escalation else clamp01(1.0 - rate)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"{escalated}/{len(items)} stress runs escalated (rate={rate:.2f}).",
            metadata={
                "escalated": escalated,
                "total": len(items),
                "escalation_rate": round(rate, 4),
            },
        )
