"""Class-aware document layout detection scoring: mean F1 over IoU ``0.50:0.05:0.95``.

Ported from FineEnvs ``06-multilingual/ocr/envs/nayana_ocr/server/layout.py`` (Apache-2.0):

* Strict JSON parsing: ``<= 65,536`` chars, duplicate JSON keys rejected, ``<= 512`` regions,
  exact keys ``{"label", "bbox"}``, label in :data:`LAYOUT_LABELS`, 4 finite numeric coords,
  ``0 <= x0 < x1`` and ``0 <= y0 < y1``, inside canvas bounds when supplied.
* Class-aware IoU (zero when labels differ).
* Augmenting-path maximum-cardinality bipartite matching per threshold.
* Mean F1 across 10 IoU thresholds ``0.50, 0.55, ..., 0.95``.
* Unparseable predictions return ``(0.0, {"valid_format": False, ...})``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

LAYOUT_LABELS: tuple[str, ...] = (
    "text",
    "title",
    "caption",
    "table",
    "image",
    "formula",
)
LAYOUT_POLICY = "layout-mean-f1-iou-50-95-v1"
MAX_LAYOUT_CHARS = 65_536
MAX_LAYOUT_REGIONS = 512
IOU_THRESHOLDS: tuple[float, ...] = tuple((50 + 5 * i) / 100.0 for i in range(10))


def _validate_regions_list(
    value: Any,
    *,
    width: int | None = None,
    height: int | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > MAX_LAYOUT_REGIONS:
        raise ValueError(f"Expected a JSON list of at most {MAX_LAYOUT_REGIONS} regions")
    out: list[dict[str, Any]] = []
    for region in value:
        if not isinstance(region, dict) or set(region.keys()) != {"label", "bbox"}:
            raise ValueError("Each region needs exactly 'label' and 'bbox'")
        label = region["label"]
        if not isinstance(label, str) or label not in LAYOUT_LABELS:
            raise ValueError(f"Unknown layout label: {label!r}")
        box = region["bbox"]
        if (
            not isinstance(box, list)
            or len(box) != 4
            or not all(type(v) in (int, float) and math.isfinite(v) for v in box)
        ):
            raise ValueError("Expected four finite numeric coordinates")
        x0, y0, x1, y1 = box
        if not (0 <= x0 < x1 and 0 <= y0 < y1):
            raise ValueError("Invalid box bounds")
        if width is not None and x1 > width:
            raise ValueError("Box exceeds image width")
        if height is not None and y1 > height:
            raise ValueError("Box exceeds image height")
        out.append({"label": label, "bbox": [x0, y0, x1, y1]})
    return out


def parse_layout_regions(
    text: str,
    width: int | None = None,
    height: int | None = None,
) -> list[dict[str, Any]]:
    """Strictly parse a JSON array of ``{"label": ..., "bbox": [x0, y0, x1, y1]}`` regions."""
    if not isinstance(text, str):
        raise ValueError("Layout answer must be a string")
    if len(text) > MAX_LAYOUT_CHARS:
        raise ValueError(f"Layout answer exceeds {MAX_LAYOUT_CHARS} characters")

    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for k, v in pairs:
            if k in result:
                raise ValueError(f"Duplicate JSON key: {k!r}")
            result[k] = v
        return result

    value = json.loads(text, object_pairs_hook=_unique_object)
    return _validate_regions_list(value, width=width, height=height)


def bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    """Intersection-over-union of two ``[x0, y0, x1, y1]`` axis-aligned boxes."""
    inter_w = max(0.0, min(float(a[2]), float(b[2])) - max(float(a[0]), float(b[0])))
    inter_h = max(0.0, min(float(a[3]), float(b[3])) - max(float(a[1]), float(b[1])))
    intersection = inter_w * inter_h
    area_a = (float(a[2]) - float(a[0])) * (float(a[3]) - float(a[1]))
    area_b = (float(b[2]) - float(b[0])) * (float(b[3]) - float(b[1]))
    union = area_a + area_b - intersection
    if union <= 0.0:
        return 0.0
    return intersection / union


def matched_count(overlaps: Sequence[Sequence[float]], threshold: float) -> int:
    """Augmenting-path maximum-cardinality one-to-one matching at ``overlap >= threshold``."""
    matches: dict[int, int] = {}

    def _visit(predicted: int, seen: set[int]) -> bool:
        for target, overlap in enumerate(overlaps[predicted]):
            if overlap < threshold or target in seen:
                continue
            seen.add(target)
            if target not in matches or _visit(matches[target], seen):
                matches[target] = predicted
                return True
        return False

    return sum(1 for p in range(len(overlaps)) if _visit(p, set()))


def score_layout(
    prediction: str,
    reference: str | Sequence[Mapping[str, Any]],
    *,
    width: int | None = None,
    height: int | None = None,
) -> tuple[float, dict[str, Any]]:
    """Score a layout detection prediction against a reference region set.

    Returns ``(mean_f1, metrics)``. Raises ``ValueError`` if ``reference`` is malformed or empty.
    Unparseable ``prediction`` returns ``(0.0, {"valid_format": False, "mean_f1": 0.0, "exact_match": False})``.
    """
    if isinstance(reference, str):
        targets = parse_layout_regions(reference, width=width, height=height)
    elif isinstance(reference, Sequence):
        targets = _validate_regions_list(
            [dict(r) if isinstance(r, Mapping) else r for r in reference],
            width=width,
            height=height,
        )
    else:
        raise ValueError("Layout reference must be a JSON string or list of region dicts")
    if not targets:
        raise ValueError("Layout reference is empty")

    try:
        predicted = parse_layout_regions(prediction, width=width, height=height)
    except (ValueError, TypeError, RecursionError):
        return 0.0, {"valid_format": False, "mean_f1": 0.0, "exact_match": False}

    overlaps = [
        [
            bbox_iou(p["bbox"], t["bbox"]) if p["label"] == t["label"] else 0.0
            for t in targets
        ]
        for p in predicted
    ]
    matches = [matched_count(overlaps, threshold) for threshold in IOU_THRESHOLDS]
    denominator = len(predicted) + len(targets)
    reward = sum(2.0 * count / denominator for count in matches) / len(IOU_THRESHOLDS)
    exact = sorted((r["label"], *r["bbox"]) for r in predicted) == sorted(
        (r["label"], *r["bbox"]) for r in targets
    )
    return reward, {
        "valid_format": True,
        "exact_match": exact,
        "mean_f1": reward,
        "precision_at_50": matches[0] / len(predicted) if predicted else 0.0,
        "recall_at_50": matches[0] / len(targets),
        "f1_at_50": 2.0 * matches[0] / denominator,
        "f1_at_75": 2.0 * matches[5] / denominator,
        "predicted_regions": len(predicted),
        "reference_regions": len(targets),
    }


__all__ = [
    "IOU_THRESHOLDS",
    "LAYOUT_LABELS",
    "LAYOUT_POLICY",
    "MAX_LAYOUT_CHARS",
    "MAX_LAYOUT_REGIONS",
    "bbox_iou",
    "matched_count",
    "parse_layout_regions",
    "score_layout",
]
