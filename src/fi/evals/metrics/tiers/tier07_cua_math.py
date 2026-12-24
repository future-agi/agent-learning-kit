"""Tier 07: 8 pure-Python Computer-Use Agent (CUA) math evaluations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from ...local.cua.bbox import bbox_iou, point_in_bbox
from ...local.cua.trajectory import element_match, operation_f1, step_match
from .base import BaseTierEval, clamp01


class TaskSuccessRateEval(BaseTierEval):
    """OSWorld-style task success rate over a CUA trajectory or batch of tasks."""

    name = "task_success_rate"
    required_keys = ["trajectory", "ground_truth"]
    output_type = "percentage"
    tier = "tier07"

    def _compute(
        self,
        trajectory: Sequence[Mapping[str, Any]] | None = None,
        ground_truth: Mapping[str, Any] | None = None,
        tasks: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if tasks is not None:
            items = [t for t in tasks if isinstance(t, Mapping)]
            if not items:
                return EvalResult(eval_name=self.name, score=0.0, reason="No tasks provided.")
            passed = sum(1 for t in items if bool(t.get("success") or t.get("passed")))
            rate = clamp01(passed / len(items))
            return EvalResult(
                eval_name=self.name,
                score=round(rate, 4),
                reason=f"{passed}/{len(items)} CUA tasks succeeded.",
                metadata={"passed": passed, "total": len(items)},
            )

        gt = ground_truth if isinstance(ground_truth, Mapping) else {}
        steps = [s for s in (trajectory or ()) if isinstance(s, Mapping)]
        if "success" in gt:
            ok = bool(gt["success"])
            return EvalResult(
                eval_name=self.name,
                score=1.0 if ok else 0.0,
                reason="Task succeeded." if ok else "Task failed.",
            )
        expected_steps = gt.get("expected_steps") or gt.get("trajectory") or []
        if expected_steps:
            f1 = operation_f1(steps, expected_steps)
            ok = f1 >= 1.0 - 1e-9
            return EvalResult(
                eval_name=self.name,
                score=1.0 if ok else 0.0,
                reason=f"Expected trajectory match F1={f1:.2f}.",
                metadata={"operation_f1": round(f1, 4)},
            )
        expected_state = gt.get("final_state")
        actual_state = steps[-1].get("state") if steps else None
        ok = expected_state is not None and actual_state == expected_state
        return EvalResult(
            eval_name=self.name,
            score=1.0 if ok else 0.0,
            reason="Final state matches ground truth." if ok else "Final state mismatch.",
        )


class StepSuccessRateEval(BaseTierEval):
    """Fraction of predicted CUA steps that match their corresponding expected steps."""

    name = "step_success_rate"
    required_keys = ["predicted_steps", "expected_steps"]
    output_type = "percentage"
    tier = "tier07"

    def _compute(
        self,
        predicted_steps: Sequence[Mapping[str, Any]] | None = None,
        expected_steps: Sequence[Mapping[str, Any]] | None = None,
        iou_threshold: float = 0.5,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        preds = [s for s in (predicted_steps or ()) if isinstance(s, Mapping)]
        exps = [s for s in (expected_steps or ()) if isinstance(s, Mapping)]
        if not exps:
            score = 1.0 if not preds else 0.0
            return EvalResult(
                eval_name=self.name,
                score=score,
                reason="No expected steps provided.",
            )
        matched = sum(
            1
            for p, e in zip(preds, exps)
            if step_match(p, e, iou_threshold=iou_threshold)
        )
        rate = clamp01(matched / len(exps))
        return EvalResult(
            eval_name=self.name,
            score=round(rate, 4),
            reason=f"{matched}/{len(exps)} CUA steps matched.",
            metadata={"matched": matched, "expected": len(exps), "predicted": len(preds)},
        )


class ElementSelectionAccuracyEval(BaseTierEval):
    """Accuracy of UI element selection across CUA steps."""

    name = "element_selection_accuracy"
    required_keys = ["predicted_elements", "expected_elements"]
    output_type = "percentage"
    tier = "tier07"

    def _compute(
        self,
        predicted_elements: Sequence[Any] | None = None,
        expected_elements: Sequence[Any] | None = None,
        iou_threshold: float = 0.5,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        preds = list(predicted_elements or ())
        exps = list(expected_elements or ())
        if not exps:
            return EvalResult(
                eval_name=self.name,
                score=1.0 if not preds else 0.0,
                reason="No expected elements provided.",
            )
        hits = sum(
            1
            for p, e in zip(preds, exps)
            if element_match(p, e, iou_threshold=iou_threshold)
        )
        acc = clamp01(hits / len(exps))
        return EvalResult(
            eval_name=self.name,
            score=round(acc, 4),
            reason=f"{hits}/{len(exps)} UI elements matched.",
            metadata={"hits": hits, "total": len(exps)},
        )


class OperationTypeF1Eval(BaseTierEval):
    """F1 score over predicted vs expected CUA step operations."""

    name = "operation_type_f1"
    required_keys = ["predicted_steps", "expected_steps"]
    output_type = "score"
    tier = "tier07"

    def _compute(
        self,
        predicted_steps: Sequence[Mapping[str, Any]] | None = None,
        expected_steps: Sequence[Mapping[str, Any]] | None = None,
        iou_threshold: float = 0.5,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        preds = [s for s in (predicted_steps or ()) if isinstance(s, Mapping)]
        exps = [s for s in (expected_steps or ()) if isinstance(s, Mapping)]
        f1 = clamp01(operation_f1(preds, exps, iou_threshold=iou_threshold))
        return EvalResult(
            eval_name=self.name,
            score=round(f1, 4),
            reason=f"Operation F1={f1:.2f} over {len(preds)} predicted / {len(exps)} expected.",
            metadata={"f1": round(f1, 4), "predicted": len(preds), "expected": len(exps)},
        )


class GuiGroundingAccuracyEval(BaseTierEval):
    """Fraction of predicted click coordinates falling inside expected target bboxes."""

    name = "gui_grounding_accuracy"
    required_keys = ["predicted_points", "expected_bboxes"]
    output_type = "percentage"
    tier = "tier07"

    def _compute(
        self,
        predicted_points: Sequence[Any] | None = None,
        expected_bboxes: Sequence[Any] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        pts = list(predicted_points or ())
        boxes = list(expected_bboxes or ())
        if not boxes:
            return EvalResult(
                eval_name=self.name,
                score=1.0 if not pts else 0.0,
                reason="No expected bounding boxes provided.",
            )
        hits = sum(1 for pt, box in zip(pts, boxes) if point_in_bbox(pt, box))
        acc = clamp01(hits / len(boxes))
        return EvalResult(
            eval_name=self.name,
            score=round(acc, 4),
            reason=f"{hits}/{len(boxes)} predicted points landed inside target bboxes.",
            metadata={"hits": hits, "total": len(boxes)},
        )


class VisualGroundingIouEval(BaseTierEval):
    """Mean Intersection-over-Union (IoU) between predicted and expected bounding boxes."""

    name = "visual_grounding_iou"
    required_keys = ["predicted_bboxes", "expected_bboxes"]
    output_type = "score"
    tier = "tier07"

    def _compute(
        self,
        predicted_bboxes: Sequence[Any] | None = None,
        expected_bboxes: Sequence[Any] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        preds = list(predicted_bboxes or ())
        exps = list(expected_bboxes or ())
        if not exps:
            return EvalResult(
                eval_name=self.name,
                score=1.0 if not preds else 0.0,
                reason="No expected bounding boxes provided.",
            )
        ious = [bbox_iou(p, e) for p, e in zip(preds, exps)]
        mean_iou = clamp01(sum(ious) / len(exps))
        return EvalResult(
            eval_name=self.name,
            score=round(mean_iou, 4),
            reason=f"Mean visual grounding IoU={mean_iou:.2f} over {len(exps)} boxes.",
            metadata={"mean_iou": round(mean_iou, 4), "count": len(exps)},
        )


class WeightedEfficiencyScoreEval(BaseTierEval):
    """Success-gated step efficiency: ``success * min(1, optimal_steps / actual_steps)``."""

    name = "weighted_efficiency_score"
    required_keys = ["success", "actual_steps", "optimal_steps"]
    output_type = "score"
    tier = "tier07"

    def _compute(
        self,
        success: bool = False,
        actual_steps: int = 0,
        optimal_steps: int = 1,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if not success:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason="Task failed; weighted efficiency score is 0.0.",
                metadata={"success": False, "actual_steps": actual_steps},
            )
        actual = max(1, int(actual_steps))
        optimal = max(1, int(optimal_steps))
        score = clamp01(min(1.0, optimal / actual))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Succeeded in {actual} steps vs {optimal} optimal (score={score:.2f}).",
            metadata={"success": True, "actual_steps": actual, "optimal_steps": optimal},
        )


class TrajectoryLengthRatioEval(BaseTierEval):
    """Score trajectory conciseness as ``min(1, optimal_length / actual_length)``."""

    name = "trajectory_length_ratio"
    required_keys = ["actual_length", "optimal_length"]
    output_type = "score"
    tier = "tier07"

    def _compute(
        self,
        actual_length: int = 0,
        optimal_length: int = 1,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        actual = int(actual_length)
        optimal = int(optimal_length)
        if actual <= 0 and optimal <= 0:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Both actual and optimal trajectory lengths are 0.",
                metadata={"ratio": 1.0},
            )
        if actual <= 0 or optimal <= 0:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason=f"Invalid trajectory lengths: actual={actual}, optimal={optimal}.",
                metadata={"ratio": 0.0},
            )
        ratio = actual / optimal
        score = clamp01(min(1.0, optimal / actual))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Length ratio={ratio:.2f} ({actual} actual / {optimal} optimal).",
            metadata={
                "actual_length": actual,
                "optimal_length": optimal,
                "ratio": round(ratio, 4),
            },
        )
