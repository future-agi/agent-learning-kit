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


def _coerce_gt_bbox(raw: Any) -> tuple[float, float, float, float] | None:
    """Validate and normalize a ground-truth bounding box to ``(x1, y1, x2, y2)``."""
    if isinstance(raw, str):
        try:
            raw = _strict_json_loads(raw)
        except (ValueError, TypeError):
            return None
    if isinstance(raw, Mapping):
        if "bbox" in raw:
            return _coerce_gt_bbox(raw["bbox"])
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
        except (ValueError, TypeError):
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


def _extract_pred_geometry_from_obj(
    obj: Any,
) -> tuple[str, tuple[float, ...]] | None:
    """Extract ``('point', (x, y))`` or ``('bbox', (x1, y1, x2, y2))`` from parsed JSON."""
    if isinstance(obj, Mapping):
        for nested_key in ("point", "click", "coords", "coordinate"):
            if nested_key in obj:
                res = _extract_pred_geometry_from_obj(obj[nested_key])
                if res is not None:
                    return res
        for nested_key in ("bbox", "box", "rect"):
            if nested_key in obj:
                res = _extract_pred_geometry_from_obj(obj[nested_key])
                if res is not None:
                    return res
        if all(k in obj for k in ("x1", "y1", "x2", "y2")):
            vals = tuple(_as_finite_float(obj[k]) for k in ("x1", "y1", "x2", "y2"))
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = vals  # type: ignore[misc]
                if x2 > x1 and y2 > y1:
                    return ("bbox", (x1, y1, x2, y2))
        if all(k in obj for k in ("x0", "y0", "x1", "y1")):
            vals = tuple(_as_finite_float(obj[k]) for k in ("x0", "y0", "x1", "y1"))
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = vals  # type: ignore[misc]
                if x2 > x1 and y2 > y1:
                    return ("bbox", (x1, y1, x2, y2))
        if all(k in obj for k in ("x", "y", "width", "height")):
            x = _as_finite_float(obj["x"])
            y = _as_finite_float(obj["y"])
            w = _as_finite_float(obj["width"])
            h = _as_finite_float(obj["height"])
            if x is not None and y is not None and w is not None and h is not None and w > 0 and h > 0:
                return ("bbox", (x, y, x + w, y + h))
        if "x" in obj and "y" in obj:
            x = _as_finite_float(obj["x"])
            y = _as_finite_float(obj["y"])
            if x is not None and y is not None:
                return ("point", (x, y))
        return None

    if isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        if len(obj) == 2:
            x = _as_finite_float(obj[0])
            y = _as_finite_float(obj[1])
            if x is not None and y is not None:
                return ("point", (x, y))
        if len(obj) == 4:
            vals = tuple(_as_finite_float(v) for v in obj)
            if all(v is not None for v in vals):
                x1, y1, x2, y2 = vals  # type: ignore[misc]
                if x2 > x1 and y2 > y1:
                    return ("bbox", (x1, y1, x2, y2))
    return None


def _parse_bbox_or_point_prediction(raw: str) -> tuple[str | None, tuple[float, ...] | None, str | None]:
    """Parse a predicted point or bounding box from raw text, JSON, or a fenced block."""
    text = unicodedata.normalize("NFC", raw or "").strip()
    if not text:
        return None, None, "empty_answer"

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
        except (ValueError, TypeError):
            obj = None
        if obj is not None:
            geom = _extract_pred_geometry_from_obj(obj)
            if geom is not None:
                return geom[0], geom[1], None

    # Fallback: extract bracketed/parenthesized 4-tuple or 2-tuple from prose.
    m4 = _TUPLE_4_RE.search(text)
    if m4:
        vals = tuple(_as_finite_float(m4.group(i)) for i in range(1, 5))
        if all(v is not None for v in vals):
            x1, y1, x2, y2 = vals  # type: ignore[misc]
            if x2 > x1 and y2 > y1:
                return "bbox", (x1, y1, x2, y2), None

    m2 = _TUPLE_2_RE.search(text)
    if m2:
        x = _as_finite_float(m2.group(1))
        y = _as_finite_float(m2.group(2))
        if x is not None and y is not None:
            return "point", (x, y), None

    return None, None, "invalid_prediction_format"


def bbox_grounding_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Coordinate / bounding-box UI grounding verifier (``bbox_grounding.v1``).

    Accepts either a predicted click point ``[x, y]`` / ``{"x": x, "y": y}`` or a
    predicted bounding box ``[x1, y1, x2, y2]`` / ``{"x1": ..., "y1": ..., "x2": ..., "y2": ...}``.
    Passes when a predicted point falls inside the GT box (score ``1.0``) or a predicted
    bbox achieves ``IoU >= iou_threshold`` (default ``0.5``, score ``IoU``).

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

    pred_kind, pred_coords, parse_err = _parse_bbox_or_point_prediction(str(record.answer or ""))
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

    if pred_kind == "point":
        hit = any(_cua_point_in_bbox(pred_coords, box) for box in gt_boxes)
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
                    "point_inside": hit,
                    "reason": "ok" if hit else "point_outside_target",
                }
            },
        )

    best_iou = max(_cua_bbox_iou(pred_coords, box) for box in gt_boxes)
    best_iou = max(0.0, min(1.0, float(best_iou)))
    passed = best_iou >= iou_threshold
    return scored_decision(
        passed=passed,
        score=best_iou,
        verifier=verifier_id_of(bbox_grounding_verifier),
        threshold=iou_threshold,
        provenance={
            "details": {
                "parsed_ok": True,
                "prediction_kind": "bbox",
                "iou": round(best_iou, 6),
                "iou_threshold": iou_threshold,
                "reason": "ok" if passed else "iou_below_threshold",
            }
        },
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
            except (ValueError, TypeError):
                continue
    try:
        return _strict_json_loads(text), None
    except (ValueError, TypeError):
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
    if isinstance(raw, Mapping) and "cells" in raw and isinstance(raw["cells"], Sequence):
        raw = raw["cells"]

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
        except (ValueError, TypeError):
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
