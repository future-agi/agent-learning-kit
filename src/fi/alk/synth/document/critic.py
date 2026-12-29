"""Automated document realism, geometry, legibility, and ground-truth critic.

Pure-function checks returning a list of failure reasons (empty list == pass).
Designed to run inside the rejection-sampling loop and standalone tests.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

from ...image_perturb import resolve_document_scan_profile
from .photo import PHOTO_PROFILES

# Minimum expected field counts per document family (for full v2 realism checks).
MIN_FIELDS_BY_FAMILY: dict[str, int] = {
    "invoice": 18,
    "gst_invoice": 18,
    "bank_statement": 25,
    "statement": 25,
    "lab_report": 30,
    "clinical_lab_report": 30,
    "lab": 30,
    "kyc_form": 20,
    "insurance_claim": 20,
    "customs_form": 20,
    "form": 20,
}

PHOTO_REALISM_PROFILES: frozenset[str] = frozenset(
    k for k, v in PHOTO_PROFILES.items() if v.get("is_photo")
)

DEFAULT_MIN_EFFECTIVE_SCALE: float = 0.48


def _to_rgb_array(image: Image.Image | np.ndarray | bytes) -> np.ndarray:
    if isinstance(image, np.ndarray):
        arr = image
        if arr.ndim == 2:
            arr = np.repeat(arr[..., None], 3, axis=2)
        return np.asarray(arr[:, :, :3], dtype=np.uint8)
    if isinstance(image, (bytes, bytearray)):
        with Image.open(io.BytesIO(image)) as im:
            return np.asarray(im.convert("RGB"), dtype=np.uint8)
    if isinstance(image, Image.Image):
        return np.asarray(image.convert("RGB"), dtype=np.uint8)
    raise TypeError(f"unsupported image type {type(image).__name__}")


def _rgb_to_luma(rgb: np.ndarray) -> np.ndarray:
    return (
        0.299 * rgb[:, :, 0].astype(np.float64)
        + 0.587 * rgb[:, :, 1].astype(np.float64)
        + 0.114 * rgb[:, :, 2].astype(np.float64)
    )


def box_iou(box_a: Sequence[float], box_b: Sequence[float]) -> float:
    """Compute intersection-over-union between two ``[x0, y0, x1, y1]`` boxes."""
    ax0, ay0 = min(float(box_a[0]), float(box_a[2])), min(float(box_a[1]), float(box_a[3]))
    ax1, ay1 = max(float(box_a[0]), float(box_a[2])), max(float(box_a[1]), float(box_a[3]))
    bx0, by0 = min(float(box_b[0]), float(box_b[2])), min(float(box_b[1]), float(box_b[3]))
    bx1, by1 = max(float(box_b[0]), float(box_b[2])), max(float(box_b[1]), float(box_b[3]))

    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    union = area_a + area_b - inter
    return float(inter / union) if union > 0.0 else 0.0


def _inside_canvas_fraction(box: Sequence[float], width: int, height: int) -> float:
    x0, y0 = min(float(box[0]), float(box[2])), min(float(box[1]), float(box[3]))
    x1, y1 = max(float(box[0]), float(box[2])), max(float(box[1]), float(box[3]))
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if area <= 0.0:
        return 0.0
    cx0, cy0 = max(0.0, min(float(width), x0)), max(0.0, min(float(height), y0))
    cx1, cy1 = max(0.0, min(float(width), x1)), max(0.0, min(float(height), y1))
    inside = max(0.0, cx1 - cx0) * max(0.0, cy1 - cy0)
    return float(inside / area)


def _laplacian_variance(patch: np.ndarray) -> float:
    """Compute 4-neighbor discrete Laplacian variance in pure NumPy."""
    if patch.shape[0] < 3 or patch.shape[1] < 3:
        return 0.0
    p = patch.astype(np.float64)
    lap = (
        -4.0 * p[1:-1, 1:-1]
        + p[:-2, 1:-1]
        + p[2:, 1:-1]
        + p[1:-1, :-2]
        + p[1:-1, 2:]
    )
    return float(np.var(lap))


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _compute_effective_resolution_scale(gt: Mapping[str, Any]) -> float:
    """Compute cumulative effective scale factor across all resolution_drop / low_dpi operators."""
    ops_raw = gt.get("operators_applied") or gt.get("mutations_applied") or ()
    if not isinstance(ops_raw, Sequence) or isinstance(ops_raw, (str, bytes)):
        return 1.0
    eff_scale = 1.0
    for rec in ops_raw:
        if not isinstance(rec, Mapping):
            continue
        op_name = str(rec.get("operator") or rec.get("op") or "").strip().lower()
        if op_name not in ("resolution_drop", "low_dpi"):
            continue
        raw_sc = rec.get("scale")
        if raw_sc is None and rec.get("dpi") is not None:
            try:
                raw_sc = max(0.25, min(1.0, float(rec["dpi"]) / 180.0))
            except (TypeError, ValueError):
                raw_sc = None
        if raw_sc is None:
            sc = 0.5 if op_name == "resolution_drop" else 0.58
        else:
            try:
                sc = float(raw_sc)
            except (TypeError, ValueError):
                sc = 0.58
        eff_scale *= max(0.05, min(1.0, sc))
    return round(eff_scale, 4)


def critique_document(
    image: Image.Image | np.ndarray | bytes,
    gt: Mapping[str, Any],
    *,
    profile: str | None = None,
    is_final_page: bool = True,
    enforce_field_density: bool = True,
    enforce_fill_ratio: bool = True,
    enforce_crop_legibility: bool = True,
    enforce_page_text_consistency: bool = True,
    laplacian_bounds: tuple[float, float] = (10.0, 120000.0),
    min_cap_height_px: float = 9.0,
    min_contrast_luma: float = 60.0,
    min_effective_scale: float = DEFAULT_MIN_EFFECTIVE_SCALE,
) -> list[str]:
    """Audit a rendered/degraded document image + ground truth and return failure reasons.

    Runs on ALL profiles (``clean``, ``office_scan``, ``phone_photo``, ``fax``, ``thermal_faded``,
    and v2 photo profiles), scoping photo-realism checks strictly to photo profiles while enforcing
    a legibility floor (including rejecting stacked ``fax + low_dpi`` resolution drops) everywhere.
    An empty return list means the document passes every realism, legibility, geometry,
    and ground-truth consistency gate.
    """
    reasons: list[str] = []
    rgb = _to_rgb_array(image)
    h, w, _ = rgb.shape
    luma = _rgb_to_luma(rgb)

    eff_profile = resolve_document_scan_profile(
        str(profile or gt.get("perturb_profile") or gt.get("profile") or "")
    )
    is_photo = bool(gt.get("is_photo_profile")) or (eff_profile in PHOTO_REALISM_PROFILES)

    # 1. Fill ratio: bounding box around ink (luma < 200) spans >=75% height non-final / >=45% final.
    # For photo profiles where the page is inset inside a dark desk, measure ink within the page ROI.
    page_quad = gt.get("page_quad")
    if page_quad and len(page_quad) == 4:
        xs = [float(p[0]) for p in page_quad]
        ys = [float(p[1]) for p in page_quad]
        px0 = max(0, int(round(min(xs))) + 4)
        px1 = min(w, int(round(max(xs))) - 4)
        py0 = max(0, int(round(min(ys))) + 4)
        py1 = min(h, int(round(max(ys))) - 4)
        roi_luma = luma[py0:py1, px0:px1] if (px1 > px0 + 16 and py1 > py0 + 16) else luma
    else:
        roi_luma = luma

    roi_h = max(1, roi_luma.shape[0])
    ink_rows = np.where((roi_luma < 200.0).any(axis=1))[0]
    if ink_rows.size == 0:
        reasons.append("fill_ratio_no_ink: zero pixels with luma < 200")
    elif enforce_fill_ratio:
        ink_span = float(int(ink_rows[-1]) - int(ink_rows[0]) + 1) / float(roi_h)
        min_fill = 0.45 if is_final_page else 0.75
        if ink_span < min_fill:
            reasons.append(
                f"fill_ratio_too_low: ink spans {ink_span:.2f} of page height (min {min_fill:.2f})"
            )

    # 2. Field density per family.
    fields = gt.get("fields") or {}
    if isinstance(fields, Mapping) and enforce_field_density:
        family = str(gt.get("family") or gt.get("document_family") or "").strip().lower()
        min_fields = MIN_FIELDS_BY_FAMILY.get(family)
        if min_fields is not None and len(fields) < min_fields:
            reasons.append(
                f"field_density_too_low: family={family!r} has {len(fields)} fields (min {min_fields})"
            )

    # 3. Damage hits target & declared occluded targets are in occluded_fields.
    occluded_set = {str(k) for k in (gt.get("occluded_fields") or ())}
    damage_records = gt.get("damage_records") or []
    if not damage_records and isinstance(gt.get("mutations_applied"), Sequence):
        damage_records = [
            rec
            for rec in gt["mutations_applied"]
            if isinstance(rec, Mapping) and ("damage_bbox" in rec or "iou_with_target" in rec)
        ]

    for rec in damage_records:
        if not isinstance(rec, Mapping):
            continue
        op = str(rec.get("op") or rec.get("operator") or "damage")
        target_field = rec.get("target_field")
        dmg_box = rec.get("damage_bbox")
        tgt_box = rec.get("target_bbox")
        recorded_iou = rec.get("iou_with_target")
        if dmg_box is not None and tgt_box is not None:
            iou_val = box_iou(dmg_box, tgt_box)
        elif recorded_iou is not None:
            iou_val = float(recorded_iou)
        else:
            iou_val = None
        if target_field and iou_val is not None and iou_val <= 0.0:
            reasons.append(
                f"damage_missed_target: op={op!r} target_field={target_field!r} iou={iou_val:.4f}"
            )
        if rec.get("expect_occluded") and target_field and str(target_field) not in occluded_set:
            reasons.append(
                f"declared_occluded_target_missing: target_field={target_field!r} not in occluded_fields"
            )

    for decl_occ in gt.get("declared_occluded_targets") or ():
        if str(decl_occ) not in occluded_set:
            reasons.append(
                f"declared_occluded_target_missing: target_field={decl_occ!r} not in occluded_fields"
            )

    # 4. Ground-truth visibility after degradation (>=85% inside canvas for every non-occluded field).
    unclamped_boxes = gt.get("unclamped_field_bboxes") or gt.get("field_bboxes") or {}
    clamped_boxes = gt.get("field_bboxes") or {}
    if isinstance(unclamped_boxes, Mapping):
        for k, box in unclamped_boxes.items():
            if str(k) in occluded_set or (isinstance(fields, Mapping) and fields.get(k) is None):
                continue
            if not isinstance(box, Sequence) or len(box) != 4:
                continue
            inside_frac = _inside_canvas_fraction(box, w, h)
            if inside_frac < 0.85:
                reasons.append(
                    f"field_clipped_off_canvas: key={k!r} inside_frac={inside_frac:.3f} (< 0.85)"
                )

    # 5. Legibility floor:
    #    (a) Reject unreadable stacked resolution drops (e.g. fax 0.65 * low_dpi 0.556 = 0.36 < 0.48).
    #    (b) Median cap-height >= 9px, local contrast (p98 - p2) >= 60, Laplacian variance in [lo, hi].
    eff_scale = _compute_effective_resolution_scale(gt)
    if eff_scale < float(min_effective_scale):
        reasons.append(
            f"legibility_stacked_resolution_drop: effective_scale={eff_scale:.3f} (min {min_effective_scale:.2f})"
        )

    crop_heights: list[float] = []
    crop_contrasts: list[float] = []
    crop_laps: list[float] = []
    if isinstance(clamped_boxes, Mapping) and clamped_boxes:
        for k, box in clamped_boxes.items():
            if str(k) in occluded_set or (isinstance(fields, Mapping) and fields.get(k) is None):
                continue
            if not isinstance(box, Sequence) or len(box) != 4:
                continue
            x0 = max(0, int(np.floor(min(float(box[0]), float(box[2])))))
            y0 = max(0, int(np.floor(min(float(box[1]), float(box[3])))))
            x1 = min(w, int(np.ceil(max(float(box[0]), float(box[2])))))
            y1 = min(h, int(np.ceil(max(float(box[1]), float(box[3])))))
            bh = float(y1 - y0)
            if bh <= 0.0 or x1 <= x0:
                continue
            crop_heights.append(bh)
            # Pad crop slightly so both background paper & ink strokes are captured.
            py0, py1 = max(0, y0 - 2), min(h, y1 + 2)
            px0, px1 = max(0, x0 - 2), min(w, x1 + 2)
            patch = luma[py0:py1, px0:px1]
            if patch.size >= 9:
                p2, p98 = np.percentile(patch, [2, 98])
                crop_contrasts.append(float(p98 - p2))
                crop_laps.append(_laplacian_variance(patch))

    if crop_heights:
        med_h = float(np.median(crop_heights))
        if med_h < float(min_cap_height_px):
            reasons.append(
                f"legibility_cap_height_too_small: median={med_h:.1f}px (min {min_cap_height_px:.1f}px)"
            )
    if enforce_crop_legibility:
        if crop_contrasts:
            med_contrast = float(np.median(crop_contrasts))
            if med_contrast < float(min_contrast_luma):
                reasons.append(
                    f"legibility_low_contrast: median p98-p2={med_contrast:.1f} (min {min_contrast_luma:.1f})"
                )
        else:
            p2, p98 = np.percentile(roi_luma, [2, 98])
            if float(p98 - p2) < float(min_contrast_luma):
                reasons.append(
                    f"legibility_low_contrast: page p98-p2={float(p98 - p2):.1f} (min {min_contrast_luma:.1f})"
                )

        if crop_laps:
            med_lap = float(np.median(crop_laps))
            lo_lap, hi_lap = float(laplacian_bounds[0]), float(laplacian_bounds[1])
            if med_lap < lo_lap or med_lap > hi_lap:
                reasons.append(
                    f"legibility_laplacian_out_of_bounds: median={med_lap:.1f} not in [{lo_lap:.1f}, {hi_lap:.1f}]"
                )
    else:
        p2, p98 = np.percentile(roi_luma, [2, 98])
        if float(p98 - p2) < float(min_contrast_luma):
            reasons.append(
                f"legibility_low_contrast: page p98-p2={float(p98 - p2):.1f} (min {min_contrast_luma:.1f})"
            )

    # 6. Ground-truth consistency: every non-null fields[k] appears in page_text; overwrites replace struck value.
    page_text = _norm_ws(str(gt.get("page_text") or ""))
    if enforce_page_text_consistency and page_text and isinstance(fields, Mapping):
        for k, v in fields.items():
            if v is None or str(k) in occluded_set:
                continue
            v_norm = _norm_ws(str(v))
            if v_norm and v_norm not in page_text:
                reasons.append(
                    f"gt_page_text_mismatch: field {k!r} value {v_norm!r} missing from page_text"
                )
        field_meta = gt.get("field_metadata") or {}
        if isinstance(field_meta, Mapping):
            other_vals = {
                _norm_ws(str(val))
                for fk, val in fields.items()
                if val is not None and not (isinstance(field_meta.get(fk), Mapping) and field_meta[fk].get("was_overwritten"))
            }
            for k, meta in field_meta.items():
                if not isinstance(meta, Mapping) or not meta.get("was_overwritten"):
                    continue
                corr = _norm_ws(str(meta.get("corrected_value") or ""))
                orig = _norm_ws(str(meta.get("original_value") or ""))
                if corr and corr not in page_text:
                    reasons.append(
                        f"gt_overwrite_missing_from_page_text: key={k!r} corrected={corr!r}"
                    )
                if orig and orig != corr and orig not in other_vals and orig in page_text:
                    reasons.append(
                        f"gt_overwrite_stale_original_in_page_text: key={k!r} original={orig!r}"
                    )

    # 7. Realism checks (photo profiles only).
    if is_photo:
        border_px = max(3, min(18, int(round(min(w, h) * 0.02))))
        edges = (
            luma[:border_px, :],
            luma[-border_px:, :],
            luma[:, :border_px],
            luma[:, -border_px:],
        )
        # Background visible on >= 2 edges (not pure white page flush against canvas border).
        bg_edges = sum(1 for strip in edges if float(np.median(strip)) < 230.0)
        if bg_edges < 2:
            reasons.append(
                f"photo_realism_no_background: background visible on only {bg_edges} edges (min 2)"
            )
        # Non-trivial lighting: std of low-pass luma map >= 8.
        small_w = max(16, w // 12)
        small_h = max(16, h // 12)
        lowpass_img = Image.fromarray(np.clip(luma, 0, 255).astype(np.uint8), mode="L").resize(
            (small_w, small_h), Image.Resampling.BILINEAR
        ).filter(ImageFilter.GaussianBlur(radius=2.0))
        lp_std = float(np.asarray(lowpass_img, dtype=np.float64).std())
        if lp_std < 8.0:
            reasons.append(
                f"photo_realism_flat_lighting: low-pass luma std={lp_std:.2f} (min 8.0)"
            )
        if float(luma.mean()) >= 248.0:
            reasons.append(
                f"photo_realism_pure_white: mean luma={float(luma.mean()):.1f} (>= 248.0)"
            )

    return reasons


__all__ = [
    "MIN_FIELDS_BY_FAMILY",
    "PHOTO_REALISM_PROFILES",
    "box_iou",
    "critique_document",
]
