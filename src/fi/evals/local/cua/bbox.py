"""Bounding-box geometry helpers for local CUA evaluations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

BBoxInput = Sequence[float] | Mapping[str, Any]
PointInput = Sequence[float] | Mapping[str, Any]


def _coerce_bbox(bbox: BBoxInput) -> tuple[float, float, float, float]:
    """Normalize a bounding box into ``(x1, y1, x2, y2)`` float coordinates."""
    if isinstance(bbox, Mapping):
        if all(k in bbox for k in ("x1", "y1", "x2", "y2")):
            return (
                float(bbox["x1"]),
                float(bbox["y1"]),
                float(bbox["x2"]),
                float(bbox["y2"]),
            )
        if all(k in bbox for k in ("x", "y", "width", "height")):
            x = float(bbox["x"])
            y = float(bbox["y"])
            return (x, y, x + float(bbox["width"]), y + float(bbox["height"]))
        raise ValueError(
            "bbox mapping must contain (x1, y1, x2, y2) or (x, y, width, height)"
        )
    if len(bbox) != 4:
        raise ValueError(f"bbox sequence must have 4 elements, got {len(bbox)}")
    return (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))


def _coerce_point(point: PointInput) -> tuple[float, float]:
    """Normalize a 2D point into ``(x, y)`` float coordinates."""
    if isinstance(point, Mapping):
        if "x" in point and "y" in point:
            return (float(point["x"]), float(point["y"]))
        raise ValueError("point mapping must contain 'x' and 'y'")
    if len(point) != 2:
        raise ValueError(f"point sequence must have 2 elements, got {len(point)}")
    return (float(point[0]), float(point[1]))


def bbox_area(bbox: BBoxInput) -> float:
    """Return the non-negative area of a bounding box."""
    x1, y1, x2, y2 = _coerce_bbox(bbox)
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def bbox_center(bbox: BBoxInput) -> tuple[float, float]:
    """Return the ``(cx, cy)`` midpoint of a bounding box."""
    x1, y1, x2, y2 = _coerce_bbox(bbox)
    return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


def point_in_bbox(
    point: PointInput,
    bbox: BBoxInput,
    *,
    inclusive: bool = True,
) -> bool:
    """Return whether ``point`` falls inside ``bbox``."""
    px, py = _coerce_point(point)
    x1, y1, x2, y2 = _coerce_bbox(bbox)
    if x2 < x1 or y2 < y1:
        return False
    if inclusive:
        return x1 <= px <= x2 and y1 <= py <= y2
    return x1 < px < x2 and y1 < py < y2


def bbox_iou(box_a: BBoxInput, box_b: BBoxInput) -> float:
    """Return the Intersection over Union (IoU) of two bounding boxes in [0, 1]."""
    ax1, ay1, ax2, ay2 = _coerce_bbox(box_a)
    bx1, by1, bx2, by2 = _coerce_bbox(box_b)

    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    if area_a == 0.0 or area_b == 0.0:
        return 0.0

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return inter / union
