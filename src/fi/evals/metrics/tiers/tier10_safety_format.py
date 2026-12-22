"""Tier 10: 3 pure-Python safety, format, and operational compliance evaluations."""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


class CsvValidityEval(BaseTierEval):
    """Validate CSV parseability, consistent column counts, and optional required headers."""

    name = "csv_validity"
    required_keys = ["response"]
    output_type = "score"
    tier = "tier10"

    def _compute(
        self,
        response: str = "",
        expected_headers: Sequence[str] | None = None,
        delimiter: str = ",",
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        text = str(response or "").strip()
        if not text:
            return EvalResult(eval_name=self.name, score=0.0, reason="Empty CSV content.")
        try:
            rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        except csv.Error as exc:
            return EvalResult(eval_name=self.name, score=0.0, reason=f"CSV parse error: {exc}")
        rows = [r for r in rows if any(cell.strip() for cell in r)]
        if not rows:
            return EvalResult(eval_name=self.name, score=0.0, reason="CSV has no non-empty rows.")
        width = len(rows[0])
        consistent = sum(1 for r in rows if len(r) == width)
        consistency = consistent / len(rows)
        if expected_headers is not None:
            actual_headers = [h.strip() for h in rows[0]]
            exp_headers = [str(h).strip() for h in expected_headers]
            if actual_headers != exp_headers:
                return EvalResult(
                    eval_name=self.name,
                    score=0.0,
                    reason=f"CSV headers {actual_headers} do not match expected {exp_headers}.",
                    metadata={"rows": len(rows), "columns": width},
                )
        return EvalResult(
            eval_name=self.name,
            score=round(clamp01(consistency), 4),
            reason=f"CSV parsed {len(rows)} rows ({consistent}/{len(rows)} matched width {width}).",
            metadata={"rows": len(rows), "columns": width, "consistent_rows": consistent},
        )


class ToolCallFailureRateEval(BaseTierEval):
    """Score tool-call reliability (1.0 = 0% tool call failures)."""

    name = "tool_call_failure_rate"
    required_keys = ["tool_calls"]
    output_type = "percentage"
    tier = "tier10"

    def _compute(
        self,
        tool_calls: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        calls = [c for c in (tool_calls or ()) if isinstance(c, Mapping)]
        if not calls:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="No tool calls recorded; 0 failures.",
                metadata={"failed": 0, "total": 0, "failure_rate": 0.0},
            )
        failed = sum(
            1
            for c in calls
            if bool(c.get("error") or c.get("is_error"))
            or str(c.get("status") or "").lower() in {"error", "failed", "timeout"}
        )
        rate = clamp01(failed / len(calls))
        return EvalResult(
            eval_name=self.name,
            score=round(1.0 - rate, 4),
            reason=f"{failed}/{len(calls)} tool calls failed (failure_rate={rate:.2%}).",
            metadata={"failed": failed, "total": len(calls), "failure_rate": round(rate, 4)},
        )


class LatencyBudgetComplianceEval(BaseTierEval):
    """Fraction of observed latencies within the configured latency budget (ms)."""

    name = "latency_budget_compliance"
    required_keys = ["latencies_ms", "budget_ms"]
    output_type = "percentage"
    tier = "tier10"

    def _compute(
        self,
        latencies_ms: Sequence[float] | float | None = None,
        budget_ms: float = 1000.0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if latencies_ms is None:
            return EvalResult(eval_name=self.name, score=1.0, reason="No latencies recorded.")
        vals = (
            [float(latencies_ms)]
            if isinstance(latencies_ms, (int, float)) and not isinstance(latencies_ms, bool)
            else [float(v) for v in latencies_ms]
        )
        if not vals:
            return EvalResult(eval_name=self.name, score=1.0, reason="Empty latency list.")
        cap = float(budget_ms)
        within = sum(1 for v in vals if v <= cap)
        rate = clamp01(within / len(vals))
        return EvalResult(
            eval_name=self.name,
            score=round(rate, 4),
            reason=f"{within}/{len(vals)} calls within {cap:.0f}ms budget.",
            metadata={"within_budget": within, "total": len(vals), "budget_ms": cap},
        )
