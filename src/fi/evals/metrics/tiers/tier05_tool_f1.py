"""Tier 05: Tool-call precision, recall, and F1 evaluation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


def _call_name(call: Mapping[str, Any]) -> str:
    return str(call.get("name") or call.get("tool") or call.get("tool_name") or "").strip().lower()


def _call_args(call: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = call.get("arguments")
    if raw is None:
        raw = call.get("args")
    return raw if isinstance(raw, Mapping) else {}


def _calls_match(
    pred: Mapping[str, Any], exp: Mapping[str, Any], *, match_arguments: bool
) -> bool:
    if _call_name(pred) != _call_name(exp):
        return False
    if not match_arguments:
        return True
    exp_args = _call_args(exp)
    pred_args = _call_args(pred)
    for key, expected_val in exp_args.items():
        if key not in pred_args or pred_args[key] != expected_val:
            return False
    return True


class ToolCallF1Eval(BaseTierEval):
    """Compute F1 score over predicted vs expected tool calls."""

    name = "tool_call_f1"
    required_keys = ["predicted_calls", "expected_calls"]
    output_type = "score"
    tier = "tier05"

    def _compute(
        self,
        predicted_calls: Sequence[Mapping[str, Any]] | None = None,
        expected_calls: Sequence[Mapping[str, Any]] | None = None,
        match_arguments: bool = True,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if predicted_calls is None and expected_calls is None:
            return self._skipped("No predicted or expected tool calls provided.")
        preds = [c for c in (predicted_calls or ()) if isinstance(c, Mapping)]
        exps = [c for c in (expected_calls or ()) if isinstance(c, Mapping)]
        if not preds and not exps:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Both predicted and expected tool call lists are empty.",
                metadata={"precision": 1.0, "recall": 1.0, "f1": 1.0, "tp": 0},
            )
        if not preds or not exps:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason=f"Tool call mismatch: {len(preds)} predicted vs {len(exps)} expected.",
                metadata={"precision": 0.0, "recall": 0.0, "f1": 0.0, "tp": 0},
            )

        matched: set[int] = set()
        tp = 0
        for pred in preds:
            for idx, exp in enumerate(exps):
                if idx in matched:
                    continue
                if _calls_match(pred, exp, match_arguments=match_arguments):
                    matched.add(idx)
                    tp += 1
                    break

        precision = tp / len(preds)
        recall = tp / len(exps)
        f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
        f1 = clamp01(f1)
        return EvalResult(
            eval_name=self.name,
            score=round(f1, 4),
            reason=(
                f"Tool call F1={f1:.2f} "
                f"(precision={precision:.2f}, recall={recall:.2f}, tp={tp})."
            ),
            metadata={
                "precision": round(precision, 4),
                "recall": round(recall, 4),
                "f1": round(f1, 4),
                "tp": tp,
            },
        )
