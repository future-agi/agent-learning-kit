"""Multimodal VQA verifiers: ``bbox_grounding.v1`` and ``table_qa.v1``.

Kept in a dedicated module so Wave 1D stays strictly isolated from ``verdict.py``;
the coordinator registers ``VQA_VERIFIER_REGISTRY`` into ``VERIFIER_REGISTRY``.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from ..terminal_verdict import Decision, scored_decision
from .verdict import (
    PredictionRecord,
    _cfg_get,
    _compare_document_field,
    _FENCED_BLOCK_RE,
    _infer_field_type,
    _parse_non_negative_float,
    _strict_json_loads,
    _SUPPORTED_FIELD_TYPES,
    _verifier_error,
    normalize_text,
    verifier_id_of,
)

# Wrap fi.evals.local.cua.bbox when installed, with an identical inline fallback.
try:  # pragma: no cover - fallback only exercised when fi.evals is absent
    from fi.evals.local.cua.bbox import bbox_iou as _cua_bbox_iou
    from fi.evals.local.cua.bbox import point_in_bbox as _cua_point_in_bbox
except Exception:  # noqa: BLE001

    def _cua_point_in_bbox(
        point: Sequence[float] | Mapping[str, Any],
        bbox: Sequence[float] | Mapping[str, Any],
        *,
        inclusive: bool = True,
    ) -> bool:
        if isinstance(point, Mapping):
            px, py = float(point["x"]), float(point["y"])
        else:
            px, py = float(point[0]), float(point[1])
        if isinstance(bbox, Mapping):
            if all(k in bbox for k in ("x1", "y1", "x2", "y2")):
                x1, y1, x2, y2 = (
                    float(bbox["x1"]),
                    float(bbox["y1"]),
                    float(bbox["x2"]),
                    float(bbox["y2"]),
                )
            else:
                x1, y1 = float(bbox["x"]), float(bbox["y"])
                x2, y2 = x1 + float(bbox["width"]), y1 + float(bbox["height"])
        else:
            x1, y1, x2, y2 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
        if x2 < x1 or y2 < y1:
            return False
        if inclusive:
            return x1 <= px <= x2 and y1 <= py <= y2
        return x1 < px < x2 and y1 < py < y2

    def _cua_bbox_iou(
        box_a: Sequence[float] | Mapping[str, Any],
        box_b: Sequence[float] | Mapping[str, Any],
    ) -> float:
        def _norm(b: Sequence[float] | Mapping[str, Any]) -> tuple[float, float, float, float]:
            if isinstance(b, Mapping):
                if all(k in b for k in ("x1", "y1", "x2", "y2")):
                    return (float(b["x1"]), float(b["y1"]), float(b["x2"]), float(b["y2"]))
                x, y = float(b["x"]), float(b["y"])
                return (x, y, x + float(b["width"]), y + float(b["height"]))
            return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))

        ax1, ay1, ax2, ay2 = _norm(box_a)
        bx1, by1, bx2, by2 = _norm(box_b)
        area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
        area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
        if area_a <= 0.0 or area_b <= 0.0:
            return 0.0
        ix1 = max(ax1, bx1)
        iy1 = max(ay1, by1)
        ix2 = min(ax2, bx2)
        iy2 = min(ay2, by2)
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        union = area_a + area_b - inter
        return (inter / union) if union > 0.0 else 0.0


DEFAULT_BBOX_IOU_THRESHOLD = 0.5

_COORD_NUM_RE = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_TUPLE_4_RE = re.compile(
    rf"[\(\[]\s*({_COORD_NUM_RE})\s*,\s*({_COORD_NUM_RE})\s*,\s*({_COORD_NUM_RE})\s*,\s*({_COORD_NUM_RE})\s*[\)\]]"
)
_TUPLE_2_RE = re.compile(rf"[\(\[]\s*({_COORD_NUM_RE})\s*,\s*({_COORD_NUM_RE})\s*[\)\]]")


def _as_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _coerce_gt_bbox(raw: Any, *, _depth: int = 0) -> tuple[float, float, float, float] | None:
    """Validate and normalize a ground-truth bounding box to ``(x1, y1, x2, y2)``."""
    if _depth > 32:
        return None
    if isinstance(raw, str):
        try:
            raw = _strict_json_loads(raw)
        except (ValueError, TypeError, RecursionError):
            return None
    if isinstance(raw, Mapping):
        if "bbox" in raw:
            return _coerce_gt_bbox(raw["bbox"], _depth=_depth + 1)
        if all(k in raw for k in ("x1", "y1", "x2", "y2")):
            coords = tuple(_as_finite_float(raw[k]) for k in ("x1", "y1", "x2", "y2"))
            if any(c is None for c in coords):
                return None
            x1, y1, x2, y2 = coords  # type: ignore[misc]
            return (x1, y1, x2, y2) if (x2 > x1 and y2 > y1) else None
        if all(k in raw for k in ("x0", "y0", "x1", "y1")):
            coords = tuple(_as_finite_float(raw[k]) for k in ("x0", "y0", "x1", "y1"))
            if any(c is None for c in coords):
                return None
            x1, y1, x2, y2 = coords  # type: ignore[misc]
            return (x1, y1, x2, y2) if (x2 > x1 and y2 > y1) else None
        if all(k in raw for k in ("x", "y", "width", "height")):
            x = _as_finite_float(raw["x"])
            y = _as_finite_float(raw["y"])
            w = _as_finite_float(raw["width"])
            h = _as_finite_float(raw["height"])
            if x is None or y is None or w is None or h is None or w <= 0.0 or h <= 0.0:
                return None
            return (x, y, x + w, y + h)
        return None
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 4:
        coords = tuple(_as_finite_float(v) for v in raw)
        if any(c is None for c in coords):
            return None
        x1, y1, x2, y2 = coords  # type: ignore[misc]
        return (x1, y1, x2, y2) if (x2 > x1 and y2 > y1) else None
    return None


def _coerce_gt_boxes(raw: Any) -> list[tuple[float, float, float, float]] | None:
    """Coerce a single GT bbox or a non-empty list of acceptable GT bboxes."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = _strict_json_loads(raw)
        except (ValueError, TypeError, RecursionError):
            return None
    single = _coerce_gt_bbox(raw)
    if single is not None:
        return [single]
    if isinstance(raw, Mapping) and isinstance(raw.get("bboxes"), Sequence):
        raw = raw["bboxes"]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) > 0:
        boxes: list[tuple[float, float, float, float]] = []
        for item in raw:
            b = _coerce_gt_bbox(item)
            if b is None:
                return None
            boxes.append(b)
        return boxes
    return None


_EXPLICIT_COORD_SPACE_ALIASES: dict[str, str] = {
    "pixel": "pixels",
    "pixels": "pixels",
    "px": "pixels",
    "raw": "pixels",
    "absolute": "pixels",
    "normalized_01": "normalized_01",
    "norm_01": "normalized_01",
    "0-1": "normalized_01",
    "0_1": "normalized_01",
    "fraction": "normalized_01",
    "relative": "normalized_01",
    "normalized_1000": "normalized_1000",
    "norm_1000": "normalized_1000",
    "0-1000": "normalized_1000",
    "0_1000": "normalized_1000",
    "1000": "normalized_1000",
    "gemini_1000": "normalized_1000",
    "normalized_1000_yx": "normalized_1000_yx",
    "ymin_xmin_ymax_xmax": "normalized_1000_yx",
    "yxyx_1000": "normalized_1000_yx",
    "yxyx": "normalized_1000_yx",
}


def _resolve_image_dimensions(record: PredictionRecord) -> tuple[float, float] | None:
    """Resolve ``(image_width, image_height)`` from ``record.metadata`` or ``record.image_size``."""
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    for w_key, h_key in (
        ("image_width", "image_height"),
        ("viewport_width", "viewport_height"),
        ("canvas_width", "canvas_height"),
        ("page_width", "page_height"),
    ):
        w_val = _as_finite_float(meta.get(w_key))
        h_val = _as_finite_float(meta.get(h_key))
        if w_val is not None and h_val is not None and w_val > 0.0 and h_val > 0.0:
            return (w_val, h_val)
    if record.image_size is not None and len(record.image_size) == 2:
        w_val = _as_finite_float(record.image_size[0])
        h_val = _as_finite_float(record.image_size[1])
        if w_val is not None and h_val is not None and w_val > 0.0 and h_val > 0.0:
            return (w_val, h_val)
    return None


def _extract_declared_coord_space(
    obj: Any,
    coords: tuple[float, ...],
    *,
    source_key: str | None = None,
) -> str | None:
    """Detect explicit coordinate-frame declarations in a parsed JSON grounding payload."""
    if not isinstance(obj, Mapping):
        return None
    for key in ("coord_space", "coordinate_space", "coord_frame", "frame", "units"):
        raw_val = obj.get(key)
        if isinstance(raw_val, str) and raw_val.strip():
            norm = raw_val.strip().lower().replace(" ", "_")
            if norm in _EXPLICIT_COORD_SPACE_ALIASES:
                return _EXPLICIT_COORD_SPACE_ALIASES[norm]
            if norm == "normalized":
                max_c = max(coords) if coords else 0.0
                return "normalized_01" if max_c <= 1.0 else "normalized_1000"
        elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
            if float(raw_val) == 1000.0:
                return "normalized_1000"
    raw_norm = obj.get("normalized")
    if isinstance(raw_norm, bool):
        if not raw_norm:
            return "pixels"
        max_c = max(coords) if coords else 0.0
        return "normalized_01" if max_c <= 1.0 else "normalized_1000"
    if source_key == "box_2d":
        return "normalized_1000_yx"
    return None


def _extract_companion_point(obj: Any) -> tuple[float, float] | None:
    """Extract optional top-level ``(x, y)`` click point accompanying a ``bbox`` payload."""
    if not isinstance(obj, Mapping):
        return None
    if "x" in obj and "y" in obj:
        x = _as_finite_float(obj["x"])
        y = _as_finite_float(obj["y"])
        if x is not None and y is not None:
            return (x, y)
    return None


def _extract_pred_geometry_with_source(
    obj: Any,
    *,
    _depth: int = 0,
) -> tuple[str, tuple[float, ...], str | None] | None:
    """Extract ``(kind, coords, source_key)`` from parsed JSON with depth guard."""
    if _depth > 32:
        return None
    if isinstance(obj, Mapping):
        for nested_key in ("point", "click", "coords", "coordinate"):
            if nested_key in obj:
                res = _extract_pred_geometry_with_source(obj[nested_key], _depth=_depth + 1)
                if res is not None:
                    return (res[0], res[1], res[2] or nested_key)
        for nested_key in ("bbox", "box", "rect", "box_2d"):
            if nested_key in obj:
                res = _extract_pred_geometry_with_source(obj[nested_key], _depth=_depth + 1)
                if res is not None:
                    return (res[0], res[1], res[2] or nested_key)
        if all(k in obj for k in ("x1", "y1", "x2", "y2")):
            vals = tuple(_as_finite_float(obj[k]) for k in ("x1", "y1", "x2", "y2"))
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = vals  # type: ignore[misc]
                if x2 > x1 and y2 > y1:
                    return ("bbox", (x1, y1, x2, y2), None)
        if all(k in obj for k in ("x0", "y0", "x1", "y1")):
            vals = tuple(_as_finite_float(obj[k]) for k in ("x0", "y0", "x1", "y1"))
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = vals  # type: ignore[misc]
                if x2 > x1 and y2 > y1:
                    return ("bbox", (x1, y1, x2, y2), None)
        if all(k in obj for k in ("x", "y", "width", "height")):
            x = _as_finite_float(obj["x"])
            y = _as_finite_float(obj["y"])
            w = _as_finite_float(obj["width"])
            h = _as_finite_float(obj["height"])
            if x is not None and y is not None and w is not None and h is not None and w > 0 and h > 0:
                return ("bbox", (x, y, x + w, y + h), "xywh")
        if "x" in obj and "y" in obj:
            x = _as_finite_float(obj["x"])
            y = _as_finite_float(obj["y"])
            if x is not None and y is not None:
                return ("point", (x, y), None)
        return None

    if isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        if len(obj) == 2:
            x = _as_finite_float(obj[0])
            y = _as_finite_float(obj[1])
            if x is not None and y is not None:
                return ("point", (x, y), None)
        if len(obj) == 4:
            vals = tuple(_as_finite_float(v) for v in obj)
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = vals  # type: ignore[misc]
                if x2 > x1 and y2 > y1:
                    return ("bbox", (x1, y1, x2, y2), None)
    return None


def _extract_pred_geometry_from_obj(
    obj: Any,
) -> tuple[str, tuple[float, ...]] | None:
    """Extract ``('point', (x, y))`` or ``('bbox', (x1, y1, x2, y2))`` from parsed JSON."""
    res = _extract_pred_geometry_with_source(obj)
    return (res[0], res[1]) if res is not None else None


def _parse_bbox_or_point_prediction(
    raw: str,
) -> tuple[str | None, tuple[float, ...] | None, str | None, str | None, tuple[float, float] | None]:
    """Parse predicted point/bbox plus optional declared coord_space and companion point."""
    text = unicodedata.normalize("NFC", raw or "").strip()
    if not text:
        return None, None, "empty_answer", None, None

    candidates: list[str] = []
    if "```" in text:
        fenced = _FENCED_BLOCK_RE.findall(text)
        for _lang, body in fenced:
            if body.strip():
                candidates.append(body.strip())
    candidates.append(text)

    for cand in candidates:
        try:
            obj = _strict_json_loads(cand)
        except (ValueError, TypeError, RecursionError):
            obj = None
        if obj is not None:
            geom = _extract_pred_geometry_with_source(obj)
            if geom is not None:
                declared_space = _extract_declared_coord_space(
                    obj, geom[1], source_key=geom[2]
                )
                companion_pt = (
                    _extract_companion_point(obj)
                    if geom[0] == "bbox" and geom[2] != "xywh"
                    else None
                )
                return geom[0], geom[1], None, declared_space, companion_pt

    # Fallback: extract bracketed/parenthesized 4-tuple or 2-tuple from prose.
    m4 = _TUPLE_4_RE.search(text)
    if m4:
        vals = tuple(_as_finite_float(m4.group(i)) for i in range(1, 5))
        if all(v is not None for v in vals):
            x1, y1, x2, y2 = vals  # type: ignore[misc]
            if x2 > x1 and y2 > y1:
                return "bbox", (x1, y1, x2, y2), None, None, None

    m2 = _TUPLE_2_RE.search(text)
    if m2:
        x = _as_finite_float(m2.group(1))
        y = _as_finite_float(m2.group(2))
        if x is not None and y is not None:
            return "point", (x, y), None, None, None

    return None, None, "invalid_prediction_format", None, None


def _convert_coords_to_pixels(
    kind: str,
    coords: tuple[float, ...],
    *,
    img_w: float,
    img_h: float,
    coord_space: str,
) -> tuple[float, ...] | None:
    """Convert normalized coordinates into image pixel space, returning None if out of range."""
    if coord_space == "pixels":
        return coords
    if coord_space == "normalized_01":
        if any(v < 0.0 or v > 1.0 for v in coords):
            return None
        if kind == "point":
            return (coords[0] * img_w, coords[1] * img_h)
        x1, y1, x2, y2 = coords
        return (x1 * img_w, y1 * img_h, x2 * img_w, y2 * img_h)
    if coord_space == "normalized_1000":
        if any(v < 0.0 or v > 1000.0 for v in coords):
            return None
        sx = img_w / 1000.0
        sy = img_h / 1000.0
        if kind == "point":
            return (coords[0] * sx, coords[1] * sy)
        x1, y1, x2, y2 = coords
        return (x1 * sx, y1 * sy, x2 * sx, y2 * sy)
    if coord_space == "normalized_1000_yx":
        if kind != "bbox" or len(coords) != 4 or any(v < 0.0 or v > 1000.0 for v in coords):
            return None
        ymin, xmin, ymax, xmax = coords
        sx = img_w / 1000.0
        sy = img_h / 1000.0
        return (xmin * sx, ymin * sy, xmax * sx, ymax * sy)
    return None


def _grade_bbox_with_optional_point(
    eff_box: tuple[float, ...],
    gt_boxes: Sequence[tuple[float, float, float, float]],
    *,
    iou_threshold: float,
    eff_pt: tuple[float, ...] | None = None,
) -> tuple[bool, float, str, bool | None]:
    """Grade a bounding box plus optional companion ``(x, y)`` click point in pixel space.

    When ``eff_pt`` is supplied alongside a bbox:
    * The click point MUST fall inside a target GT box (rejecting contradictory wrong clicks).
    * Passes when ``IoU >= iou_threshold`` OR when the click point is inside both the target
      and the predicted box with reasonable box localization (``IoU >= min(iou_threshold, 0.25)``),
      keeping scores strictly monotonic (full-screen cheat boxes still fail).
    """
    best_iou = max(_cua_bbox_iou(eff_box, box) for box in gt_boxes)
    best_iou = max(0.0, min(1.0, float(best_iou)))

    if eff_pt is None:
        passed = best_iou >= iou_threshold
        return passed, best_iou, ("ok" if passed else "iou_below_threshold"), None

    point_inside = any(_cua_point_in_bbox(eff_pt, box) for box in gt_boxes)
    if not point_inside:
        return False, 0.0, "point_outside_target", False

    if best_iou >= iou_threshold:
        return True, best_iou, "ok", True

    pt_in_pred_box = _cua_point_in_bbox(eff_pt, eff_box)
    localized_floor = min(iou_threshold, 0.25)
    if pt_in_pred_box and best_iou >= localized_floor:
        return True, max(best_iou, iou_threshold), "ok", True

    return False, best_iou, "iou_below_threshold", True


def bbox_grounding_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Coordinate / bounding-box UI grounding verifier (``bbox_grounding.v1``).

    Accepts pixel coordinates as primary: either a predicted click point
    ``[x, y]`` / ``{"x": x, "y": y}`` or a predicted bounding box
    ``[x1, y1, x2, y2]`` / ``{"x1": ..., "y1": ..., "x2": ..., "y2": ...}``
    (or combined ``{"x": x, "y": y, "bbox": [x1, y1, x2, y2]}``).

    When image dimensions are known, also supports:
    * Explicit coordinate-frame tags (``coord_space`` / ``normalized`` / ``box_2d``)
    * Unambiguous ``[0, 1]`` float normalized coordinates

    Untagged ``0..1000`` coordinates are NOT guessed heuristically so wrong-element pixel
    boxes on desktop or mobile viewports can never falsely rescale onto the target.

    INV-2 safe: never exposes ground-truth coordinates in provenance or failure details.
    """
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    gt_boxes = _coerce_gt_boxes(record.reference)
    if not gt_boxes:
        return _verifier_error()

    raw_thresh = _cfg_get(kwargs, meta, "iou_threshold", DEFAULT_BBOX_IOU_THRESHOLD)
    if isinstance(raw_thresh, bool):
        return _verifier_error()
    try:
        iou_threshold = float(raw_thresh)
    except (TypeError, ValueError):
        return _verifier_error()
    if not math.isfinite(iou_threshold) or not (0.0 < iou_threshold <= 1.0):
        return _verifier_error()

    pred_kind, pred_coords, parse_err, declared_space, companion_pt = (
        _parse_bbox_or_point_prediction(str(record.answer or ""))
    )
    if pred_kind is None or pred_coords is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(bbox_grounding_verifier),
            threshold=iou_threshold,
            provenance={
                "details": {
                    "parsed_ok": False,
                    "prediction_kind": None,
                    "reason": parse_err or "invalid_prediction_format",
                }
            },
        )

    img_dims = _resolve_image_dimensions(record)

    # 1. Explicit coordinate-space declaration (normalized_01, normalized_1000, box_2d)
    if declared_space is not None and declared_space != "pixels":
        if img_dims is None:
            return scored_decision(
                passed=False,
                score=0.0,
                verifier=verifier_id_of(bbox_grounding_verifier),
                threshold=1.0 if pred_kind == "point" else iou_threshold,
                provenance={
                    "details": {
                        "parsed_ok": True,
                        "prediction_kind": pred_kind,
                        "coord_space": declared_space,
                        "reason": "missing_image_dimensions_for_normalization",
                    }
                },
            )
        converted = _convert_coords_to_pixels(
            pred_kind,
            pred_coords,
            img_w=img_dims[0],
            img_h=img_dims[1],
            coord_space=declared_space,
        )
        if converted is None:
            return scored_decision(
                passed=False,
                score=0.0,
                verifier=verifier_id_of(bbox_grounding_verifier),
                threshold=1.0 if pred_kind == "point" else iou_threshold,
                provenance={
                    "details": {
                        "parsed_ok": False,
                        "prediction_kind": pred_kind,
                        "coord_space": declared_space,
                        "reason": "invalid_normalized_range",
                    }
                },
            )
        if pred_kind == "point":
            hit = any(_cua_point_in_bbox(converted, box) for box in gt_boxes)
            return scored_decision(
                passed=hit,
                score=1.0 if hit else 0.0,
                verifier=verifier_id_of(bbox_grounding_verifier),
                threshold=1.0,
                provenance={
                    "details": {
                        "parsed_ok": True,
                        "prediction_kind": "point",
                        "coord_space": declared_space,
                        "point_inside": hit,
                        "reason": "ok" if hit else "point_outside_target",
                    }
                },
            )
        eff_pt: tuple[float, ...] | None = None
        if companion_pt is not None:
            pt_space = "normalized_1000" if declared_space == "normalized_1000_yx" else declared_space
            eff_pt = _convert_coords_to_pixels(
                "point",
                companion_pt,
                img_w=img_dims[0],
                img_h=img_dims[1],
                coord_space=pt_space,
            )
            if eff_pt is None:
                return scored_decision(
                    passed=False,
                    score=0.0,
                    verifier=verifier_id_of(bbox_grounding_verifier),
                    threshold=iou_threshold,
                    provenance={
                        "details": {
                            "parsed_ok": False,
                            "prediction_kind": "bbox",
                            "coord_space": declared_space,
                            "reason": "invalid_normalized_range",
                        }
                    },
                )
        passed, score, reason, pt_inside = _grade_bbox_with_optional_point(
            converted,
            gt_boxes,
            iou_threshold=iou_threshold,
            eff_pt=eff_pt,
        )
        details: dict[str, Any] = {
            "parsed_ok": True,
            "prediction_kind": "bbox",
            "coord_space": declared_space,
            "iou": round(max(0.0, min(1.0, float(max(_cua_bbox_iou(converted, b) for b in gt_boxes)))), 6),
            "iou_threshold": iou_threshold,
            "reason": reason,
        }
        if pt_inside is not None:
            details["point_inside"] = pt_inside
        return scored_decision(
            passed=passed,
            score=score,
            verifier=verifier_id_of(bbox_grounding_verifier),
            threshold=iou_threshold,
            provenance={"details": details},
        )

    # 2. Primary path: raw pixel coordinates
    if pred_kind == "point":
        hit = any(_cua_point_in_bbox(pred_coords, box) for box in gt_boxes)
        coord_space_used = "pixels"
        # Unambiguous untagged [0, 1] float normalized point fallback when raw pixel misses
        if (
            not hit
            and declared_space is None
            and img_dims is not None
            and img_dims[0] >= 10.0
            and img_dims[1] >= 10.0
            and all(0.0 <= v <= 1.0 for v in pred_coords)
            and any(0.0 < v < 1.0 for v in pred_coords)
        ):
            scaled_pt = _convert_coords_to_pixels(
                "point",
                pred_coords,
                img_w=img_dims[0],
                img_h=img_dims[1],
                coord_space="normalized_01",
            )
            if scaled_pt is not None:
                hit = any(_cua_point_in_bbox(scaled_pt, box) for box in gt_boxes)
                coord_space_used = "normalized_01"
        score = 1.0 if hit else 0.0
        return scored_decision(
            passed=hit,
            score=score,
            verifier=verifier_id_of(bbox_grounding_verifier),
            threshold=1.0,
            provenance={
                "details": {
                    "parsed_ok": True,
                    "prediction_kind": "point",
                    "coord_space": coord_space_used,
                    "point_inside": hit,
                    "reason": "ok" if hit else "point_outside_target",
                }
            },
        )

    passed, score, reason, pt_inside = _grade_bbox_with_optional_point(
        pred_coords,
        gt_boxes,
        iou_threshold=iou_threshold,
        eff_pt=companion_pt,
    )
    best_iou = max(0.0, min(1.0, float(max(_cua_bbox_iou(pred_coords, b) for b in gt_boxes))))
    coord_space_used = "pixels"

    if not passed and declared_space is None and img_dims is not None:
        img_w, img_h = img_dims
        # Unambiguous untagged [0, 1] float normalized bbox (and optional companion point)
        all_01 = (
            img_w >= 10.0
            and img_h >= 10.0
            and all(0.0 <= v <= 1.0 for v in pred_coords)
            and any(0.0 < v < 1.0 for v in pred_coords)
            and (companion_pt is None or all(0.0 <= v <= 1.0 for v in companion_pt))
        )
        if all_01:
            scaled_01 = _convert_coords_to_pixels(
                "bbox",
                pred_coords,
                img_w=img_w,
                img_h=img_h,
                coord_space="normalized_01",
            )
            scaled_pt_01 = (
                _convert_coords_to_pixels(
                    "point",
                    companion_pt,
                    img_w=img_w,
                    img_h=img_h,
                    coord_space="normalized_01",
                )
                if companion_pt is not None
                else None
            )
            if scaled_01 is not None:
                p_01, s_01, r_01, pt_in_01 = _grade_bbox_with_optional_point(
                    scaled_01,
                    gt_boxes,
                    iou_threshold=iou_threshold,
                    eff_pt=scaled_pt_01,
                )
                iou_01 = max(
                    0.0, min(1.0, float(max(_cua_bbox_iou(scaled_01, b) for b in gt_boxes)))
                )
                if p_01 or s_01 > score:
                    passed = p_01
                    score = s_01
                    reason = r_01
                    pt_inside = pt_in_01
                    best_iou = iou_01
                    coord_space_used = "normalized_01"

    out_details: dict[str, Any] = {
        "parsed_ok": True,
        "prediction_kind": "bbox",
        "coord_space": coord_space_used,
        "iou": round(best_iou, 6),
        "iou_threshold": iou_threshold,
        "reason": reason,
    }
    if pt_inside is not None:
        out_details["point_inside"] = pt_inside
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(bbox_grounding_verifier),
        threshold=iou_threshold,
        provenance={"details": out_details},
    )


bbox_grounding_verifier.verifier_id = "bbox_grounding.v1"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# table_qa.v1 verifier
# ---------------------------------------------------------------------------


def _parse_json_any(raw: str) -> tuple[Any | None, str | None]:
    text = unicodedata.normalize("NFC", raw or "").strip()
    if not text:
        return None, "empty_answer"
    if "```" in text:
        fenced = _FENCED_BLOCK_RE.findall(text)
        for _lang, body in fenced:
            if not body.strip():
                continue
            try:
                return _strict_json_loads(body.strip()), None
            except (ValueError, TypeError, RecursionError):
                continue
    try:
        return _strict_json_loads(text), None
    except (ValueError, TypeError, RecursionError):
        return None, "invalid_json"


def _normalize_cell_key(row: Any, col: Any, *, case_sensitive: bool) -> tuple[str, str]:
    r_str = normalize_text(str(row), case_fold=not case_sensitive)
    c_str = normalize_text(str(col), case_fold=not case_sensitive)
    return (r_str, c_str)


def _extract_table_cells(
    raw: Any,
    *,
    case_sensitive: bool,
    row_key_column: str | None = None,
) -> list[tuple[str, str, str, str, Any, str | None]] | None:
    """Normalize table payload into ``(norm_r, norm_c, orig_r, orig_c, value, opt_type)`` items.

    Supports:
    - list of ``{"row": ..., "col": ..., "value": ..., "type"?: ...}`` dicts
    - ``{"cells": [...]}`` wrapper
    - list of row dicts ``[{"Region": "North", "Q1": 100}, ...]``
    - nested mapping ``{"North": {"Q1": 100, "Q2": 120}}``
    """
    if isinstance(raw, Mapping):
        for wrap_key in ("cells", "rows", "table", "answer", "value"):
            if (
                wrap_key in raw
                and isinstance(raw[wrap_key], Sequence)
                and not isinstance(raw[wrap_key], (str, bytes))
            ):
                raw = raw[wrap_key]
                break
        else:
            if len(raw) == 1:
                sole_key, sole_val = next(iter(raw.items()))
                if (
                    sole_key in ("answer", "value", "table", "cells", "rows")
                    and isinstance(sole_val, Mapping)
                    and sole_val
                    and all(isinstance(v, Mapping) for v in sole_val.values())
                ):
                    raw = sole_val

    items: list[tuple[str, str, str, str, Any, str | None]] = []

    if isinstance(raw, Mapping):
        if not raw:
            return None
        for r_key, cols in raw.items():
            if not isinstance(cols, Mapping):
                return None
            for c_key, val in cols.items():
                nr, nc = _normalize_cell_key(r_key, c_key, case_sensitive=case_sensitive)
                items.append((nr, nc, str(r_key), str(c_key), val, None))
        return items or None

    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        if not raw:
            return None
        # Check if cell-set format: [{"row": ..., "col": ..., "value": ...}, ...]
        if all(
            isinstance(entry, Mapping)
            and "row" in entry
            and ("col" in entry or "column" in entry)
            and "value" in entry
            for entry in raw
        ):
            for entry in raw:
                r_raw = entry["row"]
                c_raw = entry["col"] if "col" in entry else entry["column"]
                val = entry["value"]
                ctype = entry.get("type") or entry.get("field_type")
                nr, nc = _normalize_cell_key(r_raw, c_raw, case_sensitive=case_sensitive)
                items.append(
                    (
                        nr,
                        nc,
                        str(r_raw),
                        str(c_raw),
                        val,
                        str(ctype).strip().lower() if isinstance(ctype, str) else None,
                    )
                )
            return items or None

        # Row-dict list format: [{"Region": "North", "Q1": 100, ...}, ...]
        if all(isinstance(entry, Mapping) and len(entry) >= 1 for entry in raw):
            for row_idx, entry in enumerate(raw):
                if row_key_column and row_key_column in entry:
                    r_raw = entry[row_key_column]
                    skip_col = row_key_column
                else:
                    # Use first column if >=2 columns, else row index.
                    keys = list(entry.keys())
                    if len(keys) >= 2:
                        skip_col = keys[0]
                        r_raw = entry[skip_col]
                    else:
                        skip_col = None
                        r_raw = str(row_idx)
                for col_name, val in entry.items():
                    if skip_col is not None and col_name == skip_col:
                        continue
                    nr, nc = _normalize_cell_key(r_raw, col_name, case_sensitive=case_sensitive)
                    items.append((nr, nc, str(r_raw), str(col_name), val, None))
            return items or None

    return None


def table_qa_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Structured table cell / row extraction verifier (``table_qa.v1``).

    Grades extracted ``{row, col, value}`` cell sets or row dicts by reusing
    :func:`fi.alk.harness.corpora.verdict._compare_document_field` for type-aware
    numeric/currency/date/bool/string comparison.

    INV-2 safe: never leaks reference values in provenance or details.
    """
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}

    raw_ref = record.reference
    if raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, str):
        try:
            raw_ref = _strict_json_loads(raw_ref)
        except (ValueError, TypeError, RecursionError):
            return _verifier_error()

    case_sensitive = bool(_cfg_get(kwargs, meta, "case_sensitive", False))
    row_key_column = _cfg_get(kwargs, meta, "row_key_column")
    if row_key_column is not None and not isinstance(row_key_column, str):
        return _verifier_error()

    ref_cells = _extract_table_cells(
        raw_ref,
        case_sensitive=case_sensitive,
        row_key_column=row_key_column,
    )
    if not ref_cells:
        return _verifier_error()

    # Resolve optional column/field type overrides.
    raw_col_types = _cfg_get(kwargs, meta, "column_types") or _cfg_get(kwargs, meta, "field_types")
    col_types: dict[str, str] = {}
    if raw_col_types is not None:
        if not isinstance(raw_col_types, Mapping):
            return _verifier_error()
        for k, v in raw_col_types.items():
            if not isinstance(v, str):
                return _verifier_error()
            nt = v.strip().lower()
            if nt not in _SUPPORTED_FIELD_TYPES:
                return _verifier_error()
            col_types[normalize_text(str(k), case_fold=not case_sensitive)] = nt

    raw_date_order = _cfg_get(kwargs, meta, "date_order")
    date_order: str | None = None
    if raw_date_order is not None:
        if not isinstance(raw_date_order, str):
            return _verifier_error()
        norm_order = raw_date_order.strip().lower()
        if norm_order not in ("dmy", "mdy"):
            return _verifier_error()
        date_order = norm_order

    raw_abs_tol = _cfg_get(kwargs, meta, "abs_tol")
    raw_rel_tol = _cfg_get(kwargs, meta, "rel_tol")
    abs_tol_dec: Decimal | None = None
    rel_tol_dec: Decimal | None = None
    if raw_abs_tol is not None:
        abs_f = _parse_non_negative_float(raw_abs_tol)
        if abs_f is None:
            return _verifier_error()
        abs_tol_dec = Decimal(str(abs_f))
    if raw_rel_tol is not None:
        rel_f = _parse_non_negative_float(raw_rel_tol)
        if rel_f is None:
            return _verifier_error()
        rel_tol_dec = Decimal(str(rel_f))

    raw_threshold = _cfg_get(kwargs, meta, "pass_threshold")
    if raw_threshold is None:
        pass_threshold = 1.0
    else:
        if isinstance(raw_threshold, bool):
            return _verifier_error()
        try:
            pass_threshold = float(raw_threshold)
        except (TypeError, ValueError):
            return _verifier_error()
        if not math.isfinite(pass_threshold) or not (0.0 < pass_threshold <= 1.0):
            return _verifier_error()

    # Validate reference cells upfront so malformed references return ERRORED.
    # P2-10: Use index-based labels so reference row/column values NEVER leak in details.
    resolved_ref: list[tuple[tuple[str, str], str, Any, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    row_indices: dict[str, int] = {}
    col_indices: dict[str, int] = {}
    for nr, nc, _orig_r, _orig_c, ref_val, cell_type in ref_cells:
        if (nr, nc) in seen_keys:
            continue
        seen_keys.add((nr, nc))
        if cell_type is not None and cell_type not in _SUPPORTED_FIELD_TYPES:
            return _verifier_error()
        ftype = cell_type or col_types.get(nc) or _infer_field_type(ref_val)
        _, ref_ok = _compare_document_field(
            None,
            ref_val,
            field_type=ftype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        if not ref_ok:
            return _verifier_error()
        r_idx = row_indices.setdefault(nr, len(row_indices))
        c_idx = col_indices.setdefault(nc, len(col_indices))
        resolved_ref.append(((nr, nc), f"row_{r_idx}::col_{c_idx}", ref_val, ftype))

    total_cells = len(resolved_ref)
    pred_raw, parse_err = _parse_json_any(str(record.answer or ""))
    if pred_raw is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(table_qa_verifier),
            threshold=pass_threshold,
            provenance={
                "details": {
                    "parsed_ok": False,
                    "reason": parse_err or "invalid_json",
                    "matched_cells": 0,
                    "total_cells": total_cells,
                    "cell_match_ratio": 0.0,
                    "field_matches": {label: False for _, label, _, _ in resolved_ref},
                }
            },
        )

    pred_cells = _extract_table_cells(
        pred_raw,
        case_sensitive=case_sensitive,
        row_key_column=row_key_column,
    )
    if not pred_cells:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(table_qa_verifier),
            threshold=pass_threshold,
            provenance={
                "details": {
                    "parsed_ok": False,
                    "reason": "expected_table_cells",
                    "matched_cells": 0,
                    "total_cells": total_cells,
                    "cell_match_ratio": 0.0,
                    "field_matches": {label: False for _, label, _, _ in resolved_ref},
                }
            },
        )

    pred_map: dict[tuple[str, str], Any] = {}
    for nr, nc, _orig_r, _orig_c, pval, _pt in pred_cells:
        pred_map[(nr, nc)] = pval

    field_matches: dict[str, bool] = {}
    matched_cells = 0
    for key, label, ref_val, ftype in resolved_ref:
        if key not in pred_map:
            field_matches[label] = False
            continue
        matched, _ = _compare_document_field(
            pred_map[key],
            ref_val,
            field_type=ftype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        field_matches[label] = matched
        if matched:
            matched_cells += 1

    ratio = max(0.0, min(1.0, matched_cells / total_cells))
    passed = (matched_cells == total_cells) if pass_threshold >= 1.0 else (ratio >= pass_threshold)
    return scored_decision(
        passed=passed,
        score=ratio,
        verifier=verifier_id_of(table_qa_verifier),
        threshold=pass_threshold,
        provenance={
            "details": {
                "parsed_ok": True,
                "matched_cells": matched_cells,
                "total_cells": total_cells,
                "cell_match_ratio": round(ratio, 6),
                "field_matches": field_matches,
            }
        },
    )


table_qa_verifier.verifier_id = "table_qa.v1"  # type: ignore[attr-defined]


VQA_VERIFIER_REGISTRY: dict[str, Any] = {
    "bbox_grounding.v1": bbox_grounding_verifier,
    "table_qa.v1": table_qa_verifier,
}

__all__ = [
    "DEFAULT_BBOX_IOU_THRESHOLD",
    "VQA_VERIFIER_REGISTRY",
    "bbox_grounding_verifier",
    "table_qa_verifier",
]
