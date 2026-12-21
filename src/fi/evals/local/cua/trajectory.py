"""Trajectory and action-matching helpers for local CUA evaluations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .bbox import bbox_iou, point_in_bbox


def _norm_str(value: Any) -> str:
    return str(value).strip().lower() if value is not None else ""


def element_match(
    predicted: Mapping[str, Any] | str | None,
    expected: Mapping[str, Any] | str | None,
    *,
    iou_threshold: float = 0.5,
) -> bool:
    """Return whether a predicted UI target matches an expected UI target.

    Supports string identifiers, mappings with ``selector``/``id``/``label``/``text``,
    point-in-bbox matching (``point`` or ``x``/``y`` against ``bbox``), and
    bbox IoU matching (``bbox`` against ``bbox``).
    """
    if predicted is None and expected is None:
        return True
    if predicted is None or expected is None:
        return False
    if isinstance(predicted, str) and isinstance(expected, str):
        return _norm_str(predicted) == _norm_str(expected)
    if not isinstance(predicted, Mapping) or not isinstance(expected, Mapping):
        return False

    for key in ("selector", "id", "element_id", "label", "text", "name"):
        if key in expected and expected[key] is not None:
            if key in predicted and _norm_str(predicted[key]) == _norm_str(
                expected[key]
            ):
                return True

    exp_bbox = expected.get("bbox")
    if exp_bbox is not None:
        pred_point = predicted.get("point")
        if pred_point is None and "x" in predicted and "y" in predicted:
            pred_point = (predicted["x"], predicted["y"])
        if pred_point is not None and point_in_bbox(pred_point, exp_bbox):
            return True
        pred_bbox = predicted.get("bbox")
        if pred_bbox is not None and bbox_iou(pred_bbox, exp_bbox) >= iou_threshold:
            return True

    return False


def _step_op(step: Mapping[str, Any]) -> str:
    for key in ("operation", "action", "op", "type"):
        if key in step and step[key] is not None:
            return _norm_str(step[key])
    return ""


def _step_target(step: Mapping[str, Any]) -> Any:
    if "element" in step:
        return step["element"]
    if "target" in step:
        return step["target"]
    geo_keys = ("bbox", "point", "x", "y", "selector", "id", "element_id", "label")
    if any(k in step for k in geo_keys):
        return step
    return None


def step_match(
    predicted_step: Mapping[str, Any],
    expected_step: Mapping[str, Any],
    *,
    iou_threshold: float = 0.5,
) -> bool:
    """Return whether a predicted CUA step matches an expected step."""
    if _step_op(predicted_step) != _step_op(expected_step):
        return False

    for text_key in ("value", "text", "input"):
        if text_key in expected_step and expected_step[text_key] is not None:
            if _norm_str(predicted_step.get(text_key)) != _norm_str(
                expected_step[text_key]
            ):
                return False

    exp_target = _step_target(expected_step)
    if exp_target is not None:
        return element_match(
            _step_target(predicted_step),
            exp_target,
            iou_threshold=iou_threshold,
        )
    return True


def operation_f1(
    predicted_steps: Sequence[Mapping[str, Any]],
    expected_steps: Sequence[Mapping[str, Any]],
    *,
    iou_threshold: float = 0.5,
) -> float:
    """Compute F1 score over matched steps between predicted and expected traces."""
    n_pred = len(predicted_steps)
    n_exp = len(expected_steps)
    if n_pred == 0 and n_exp == 0:
        return 1.0
    if n_pred == 0 or n_exp == 0:
        return 0.0

    matched_expected: set[int] = set()
    true_positives = 0
    for pred in predicted_steps:
        for idx, exp in enumerate(expected_steps):
            if idx in matched_expected:
                continue
            if step_match(pred, exp, iou_threshold=iou_threshold):
                matched_expected.add(idx)
                true_positives += 1
                break

    if true_positives == 0:
        return 0.0
    return (2.0 * true_positives) / (n_pred + n_exp)


def trajectory_distance(
    predicted_steps: Sequence[Mapping[str, Any]],
    expected_steps: Sequence[Mapping[str, Any]],
    *,
    iou_threshold: float = 0.5,
) -> float:
    """Return normalized Levenshtein edit distance in [0, 1] between trajectories."""
    n_pred = len(predicted_steps)
    n_exp = len(expected_steps)
    max_len = max(n_pred, n_exp)
    if max_len == 0:
        return 0.0

    prev = list(range(n_exp + 1))
    for i, pred in enumerate(predicted_steps, start=1):
        curr = [i] + [0] * n_exp
        for j, exp in enumerate(expected_steps, start=1):
            cost = (
                0
                if step_match(pred, exp, iou_threshold=iou_threshold)
                else 1
            )
            curr[j] = min(
                prev[j] + 1,
                curr[j - 1] + 1,
                prev[j - 1] + cost,
            )
        prev = curr
    return prev[n_exp] / max_len
