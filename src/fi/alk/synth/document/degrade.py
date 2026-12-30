"""Document scan degradation, photographic physics, MESH+homography box tracking, and occlusion-safe GT pruning."""

from __future__ import annotations

import io
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
from PIL import Image

from ...image_perturb import (
    DOCUMENT_SCAN_PROFILES,
    _box_iou_xyxy,
    apply_document_scan_perturbations,
    resolve_document_scan_profile,
    transform_boxes_homography,
)
from ..quality import QualityGateResult
from .photo import (
    PHOTO_PROFILES,
    VALID_PHOTO_PROFILES,
    apply_photo_pipeline,
    transform_boxes_mesh,
)
from .render import DomGtElement, RenderedDocument

VALID_SCAN_PROFILES: tuple[str, ...] = tuple(DOCUMENT_SCAN_PROFILES.keys())
ALL_DEGRADATION_PROFILES: tuple[str, ...] = (*VALID_SCAN_PROFILES, *VALID_PHOTO_PROFILES)
DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD: float = 0.15
DEFAULT_MAX_DESTROYED_GT_FRACTION: float = 0.80


@dataclass(frozen=True)
class DegradedDocument:
    """Degraded document PNG paired with MESH/homography-transformed, occlusion-pruned GT elements."""

    png_bytes: bytes
    image_width: int
    image_height: int
    profile: str
    homography: tuple[tuple[float, float, float], ...]
    operators_applied: tuple[dict[str, Any], ...]
    surviving_elements: tuple[DomGtElement, ...]
    dropped_keys: tuple[str, ...]
    unreadable_rect_indices: tuple[int, ...]
    seed: int
    occluded_fields: tuple[str, ...] = ()
    field_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    destroyed_fraction: float = 0.0
    occlusion_fractions: dict[str, float] = field(default_factory=dict)
    damage_records: tuple[dict[str, Any], ...] = ()
    annotations: tuple[dict[str, Any], ...] = ()
    page_quad: tuple[tuple[float, float], ...] | None = None
    unclamped_field_bboxes: dict[str, list[float]] = field(default_factory=dict)
    is_photo_profile: bool = False


def _encode_stripped_rgb_png(raster: np.ndarray) -> bytes:
    """Encode an RGB uint8 numpy raster as a deterministic metadata-stripped PNG."""
    h, w, _c = raster.shape
    clean = Image.frombytes("RGB", (w, h), np.ascontiguousarray(raster, dtype=np.uint8).tobytes())
    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _transform_single_box_photo(
    box: Sequence[float] | None,
    *,
    mesh: Any,
    homography: np.ndarray,
    image_size: tuple[int, int] | None,
) -> list[float] | None:
    if box is None:
        return None
    after_mesh = transform_boxes_mesh([box], mesh, image_size=None)
    after_h = transform_boxes_homography(after_mesh, homography, image_size=image_size)
    return [round(float(v), 2) for v in after_h[0]]


def degrade_document(
    rendered: RenderedDocument,
    *,
    profile: str = "office_scan",
    extra_operators: Sequence[str | tuple[str, Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    seed: int = 0,
    params: Mapping[str, Mapping[str, Any]] | None = None,
    destructive_occlusion_threshold: float = DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD,
    reverse_raster: np.ndarray | None = None,
) -> DegradedDocument:
    """Apply scan perturbations or v2 photo physics & composable mutations, transform GT boxes, and track damage.

    * Decodes ``rendered.png_bytes`` to an RGB ``uint8`` numpy raster.
    * Supports both the 5 classic scan profiles (``clean``, ``office_scan``, ``phone_photo``,
      ``fax``, ``thermal_faded``) and the 7 v2 photographic physics profiles
      (``phone_desk_photo``, ``phone_flash_photo``, ``whatsapp_forward``, ``office_flatbed_scan``,
      ``fax_halftone``, ``screen_capture_moire``, ``thermal_worn``).
    * Drops ANY ``[data-gt]`` element that is destroyed or clipped >15% off-canvas after MESH +
      homography transforms (never guesses occluded/torn/redacted text!).
    * Updates authoritative GT AND bbox for ``handwritten_overwrite`` targets.
    * Records ``damage_records`` (``{op, target_field, target_bbox, damage_bbox, iou_with_target}``)
      and stamp ``annotations``.
    """
    resolved_profile = resolve_document_scan_profile(profile)
    is_v2_photo = resolved_profile in PHOTO_PROFILES

    with Image.open(io.BytesIO(rendered.png_bytes)) as img:
        raster = np.asarray(img.convert("RGB"), dtype=np.uint8).copy()

    gt_boxes = [list(el.bbox) for el in rendered.gt_elements]
    gt_keys = [el.key for el in rendered.gt_elements]
    gt_values = [el.inner_text for el in rendered.gt_elements]

    # Step A: Apply composable mutations (and classic scan profile if not a v2 photo profile).
    result = apply_document_scan_perturbations(
        raster,
        profile="clean" if is_v2_photo else resolved_profile,
        operators=extra_operators,
        boxes=gt_boxes,
        protected_rects=gt_boxes,
        field_keys=gt_keys,
        field_values=gt_values,
        destructive_occlusion_threshold=float(destructive_occlusion_threshold),
        seed=int(seed),
        params=params,
    )

    out_raster = result.raster
    h_total = result.homography.copy()
    cur_boxes_clamped = [list(b) for b in result.boxes]
    unclamped_boxes = (
        transform_boxes_homography(gt_boxes, result.homography, image_size=None)
        if gt_boxes
        else []
    )
    damage_records = [dict(r) for r in result.damage_records]
    annotations = [dict(a) for a in result.annotations]
    handwritten_overwrites = {k: dict(v) for k, v in result.handwritten_overwrites.items()}
    operators_applied = [dict(op) for op in result.operators_applied]
    unreadable = set(result.unreadable_rect_indices)
    page_quad: tuple[tuple[float, float], ...] | None = None
    is_photo_flag = False
    photo_visible_fractions: list[float] | None = None

    # Step B: If a v2 photographic physics profile was requested, run the 6-stage photo pipeline
    # and forward-map every box, damage record, annotation, and overwrite written_bbox through
    # both the MESH curl field and capture homography.
    if is_v2_photo:
        photo_res = apply_photo_pipeline(
            out_raster,
            profile=resolved_profile,
            boxes=unclamped_boxes,
            reverse_raster=reverse_raster,
            clip_occlusion_threshold=float(destructive_occlusion_threshold),
            seed=(int(seed) ^ 0x517CC1B7) & 0xFFFFFFFF,
        )
        out_raster = photo_res.raster
        h_total = photo_res.homography @ h_total
        if abs(h_total[2, 2]) > 1e-12:
            h_total = h_total / h_total[2, 2]
        cur_boxes_clamped = photo_res.boxes
        unclamped_boxes = photo_res.unclamped_boxes
        unreadable.update(photo_res.clipped_indices)
        photo_visible_fractions = list(photo_res.visible_fractions)
        is_photo_flag = photo_res.is_photo
        if photo_res.page_quad is not None:
            page_quad = tuple((round(float(p[0]), 2), round(float(p[1]), 2)) for p in photo_res.page_quad)
        ph_h, ph_w, _ = out_raster.shape
        for rec in damage_records:
            rec["damage_bbox"] = _transform_single_box_photo(
                rec.get("damage_bbox"),
                mesh=photo_res.mesh,
                homography=photo_res.homography,
                image_size=(ph_w, ph_h),
            )
            rec["target_bbox"] = _transform_single_box_photo(
                rec.get("target_bbox"),
                mesh=photo_res.mesh,
                homography=photo_res.homography,
                image_size=(ph_w, ph_h),
            )
            if rec.get("damage_bbox") is not None and rec.get("target_bbox") is not None:
                rec["iou_with_target"] = round(
                    _box_iou_xyxy(rec["damage_bbox"], rec["target_bbox"]), 4
                )
        for ann in annotations:
            ann["bbox"] = _transform_single_box_photo(
                ann.get("bbox"),
                mesh=photo_res.mesh,
                homography=photo_res.homography,
                image_size=(ph_w, ph_h),
            )
        for ov in handwritten_overwrites.values():
            if ov.get("written_bbox") is not None:
                ov["written_bbox"] = _transform_single_box_photo(
                    ov.get("written_bbox"),
                    mesh=photo_res.mesh,
                    homography=photo_res.homography,
                    image_size=(ph_w, ph_h),
                )
        operators_applied.append(
            {
                "operator": f"photo_pipeline:{resolved_profile}",
                "seed": int(seed),
                "background": photo_res.background_used,
                "stages": list(photo_res.stages_applied),
            }
        )

    out_png = _encode_stripped_rgb_png(out_raster)
    out_h, out_w, _ = out_raster.shape
    w_f = float(out_w)
    h_f = float(out_h)

    surviving: list[DomGtElement] = []
    dropped: list[str] = []
    dropped_field_entries: list[tuple[DomGtElement, str, list[float], list[float], float]] = []
    occluded_fields: list[str] = []
    field_metadata: dict[str, dict[str, Any]] = {}
    occlusion_fractions: dict[str, float] = {}
    unclamped_field_bboxes: dict[str, list[float]] = {}
    overwrites_applied: list[tuple[tuple[float, float, float, float], str, str]] = []

    for idx, el in enumerate(rendered.gt_elements):
        if idx in result.occlusion_fractions:
            occlusion_fractions[el.key] = float(result.occlusion_fractions[idx])
        if photo_visible_fractions is not None and idx < len(photo_visible_fractions):
            photo_clipped_frac = round(max(0.0, 1.0 - float(photo_visible_fractions[idx])), 4)
            if photo_clipped_frac > 0.0:
                occlusion_fractions[el.key] = round(
                    max(occlusion_fractions.get(el.key, 0.0), photo_clipped_frac), 4
                )
        if idx in unreadable:
            dropped.append(el.key)
            if el.role == "field":
                ubox_u = [round(float(v), 2) for v in unclamped_boxes[idx]]
                cbox_u = [
                    round(max(0.0, min(w_f, float(cur_boxes_clamped[idx][0]))), 2),
                    round(max(0.0, min(h_f, float(cur_boxes_clamped[idx][1]))), 2),
                    round(max(0.0, min(w_f, float(cur_boxes_clamped[idx][2]))), 2),
                    round(max(0.0, min(h_f, float(cur_boxes_clamped[idx][3]))), 2),
                ]
                dropped_field_entries.append(
                    (el, "destructive", ubox_u, cbox_u, occlusion_fractions.get(el.key, 1.0))
                )
            continue

        raw_box = cur_boxes_clamped[idx]
        x0 = round(max(0.0, min(w_f, float(raw_box[0]))), 2)
        y0 = round(max(0.0, min(h_f, float(raw_box[1]))), 2)
        x1 = round(max(0.0, min(w_f, float(raw_box[2]))), 2)
        y1 = round(max(0.0, min(h_f, float(raw_box[3]))), 2)

        ubox = unclamped_boxes[idx]
        u_area = max(0.0, float(ubox[2]) - float(ubox[0])) * max(0.0, float(ubox[3]) - float(ubox[1]))
        c_area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        clipped_frac = (1.0 - (c_area / u_area)) if u_area > 0.0 else 1.0
        if clipped_frac > 0.0:
            occlusion_fractions[el.key] = round(
                max(occlusion_fractions.get(el.key, 0.0), clipped_frac), 4
            )

        if (
            not (0.0 <= x0 < x1 <= w_f and 0.0 <= y0 < y1 <= h_f)
            or clipped_frac > float(destructive_occlusion_threshold)
        ):
            dropped.append(el.key)
            if el.role == "field":
                dropped_field_entries.append(
                    (
                        el,
                        "clipped",
                        [round(float(v), 2) for v in ubox],
                        [x0, y0, x1, y1],
                        clipped_frac,
                    )
                )
            continue

        updated_bbox = (x0, y0, x1, y1)
        updated_ubox = [round(float(v), 2) for v in ubox]
        updated_el = replace(el, bbox=updated_bbox)

        if idx in handwritten_overwrites:
            ov = handwritten_overwrites[idx]
            orig_val = ov.get("original_text")
            if orig_val is None:
                orig_val = el.inner_text
            orig_str = str(orig_val)
            corrected_val = str(ov.get("corrected_text", el.inner_text))
            # Move field bbox to the handwritten replacement box when valid & in bounds.
            wb = ov.get("written_bbox")
            if wb is not None and len(wb) == 4:
                wx0 = round(max(0.0, min(w_f, float(wb[0]))), 2)
                wy0 = round(max(0.0, min(h_f, float(wb[1]))), 2)
                wx1 = round(max(0.0, min(w_f, float(wb[2]))), 2)
                wy1 = round(max(0.0, min(h_f, float(wb[3]))), 2)
                if wx1 > wx0 and wy1 > wy0:
                    updated_bbox = (wx0, wy0, wx1, wy1)
                    updated_ubox = [wx0, wy0, wx1, wy1]
            updated_el = replace(
                updated_el,
                bbox=updated_bbox,
                inner_text=corrected_val,
                text_content=corrected_val,
            )
            field_metadata[el.key] = {
                "was_overwritten": True,
                "original_value": orig_str,
                "corrected_value": corrected_val,
            }
            if orig_str and orig_str != corrected_val:
                overwrites_applied.append(((x0, y0, x1, y1), orig_str, corrected_val))

        if el.role == "field":
            unclamped_field_bboxes[el.key] = updated_ubox
        surviving.append(updated_el)

    # Reconcile occlusion union across destructive ops vs off-canvas clipping (RC-12):
    # - Never mark same-page derivable fields (e.g. line_<i>_total when qty & unit_price survive)
    #   as occluded unless explicitly targeted by a destructive operator.
    # - Record a reconciled 'canvas_clip' damage record when off-canvas clipping adds an occluded field
    #   so damage_records and occluded_fields never contradict each other.
    surviving_field_keys = {el.key for el in surviving if el.role == "field"}
    explicit_targeted_occluded = {
        str(rec["target_field"])
        for rec in damage_records
        if rec.get("expect_occluded") and rec.get("target_field")
    }

    def _is_same_page_derivable(field_key: str) -> bool:
        m_line = re.fullmatch(r"(line|item)_(\d+)_total", field_key)
        if m_line:
            prefix, idx_s = m_line.groups()
            return (
                f"{prefix}_{idx_s}_qty" in surviving_field_keys
                and f"{prefix}_{idx_s}_unit_price" in surviving_field_keys
            )
        return False

    for d_el, drop_reason, d_ubox, d_cbox, d_frac in dropped_field_entries:
        if d_el.key in surviving_field_keys:
            continue
        if d_el.key not in explicit_targeted_occluded and _is_same_page_derivable(d_el.key):
            continue
        if d_el.key not in occluded_fields:
            occluded_fields.append(d_el.key)
            if drop_reason == "clipped" and d_el.key not in explicit_targeted_occluded:
                damage_records.append(
                    {
                        "op": "canvas_clip",
                        "target_field": d_el.key,
                        "target_bbox": d_ubox,
                        "damage_bbox": d_cbox,
                        "iou_with_target": round(max(0.0, 1.0 - float(d_frac)), 4),
                        "expect_occluded": True,
                    }
                )

    # Propagate handwritten overwrites into enclosing non-field layout blocks so
    # extract_page_text_from_gt(degraded.surviving_elements) replaces struck-through text cleanly.
    if overwrites_applied:
        def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
            return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])

        def _replace_text_once(text: str, old: str, new: str) -> tuple[str, bool]:
            if old in text:
                return text.replace(old, new, 1), True
            parts = old.split()
            if len(parts) > 1:
                pat = re.compile(r"\s+".join(re.escape(p) for p in parts))
                replaced, count = pat.subn(lambda _m: new, text, count=1)
                if count > 0:
                    return replaced, True
            return text, False

        for ov_box, orig_str, corrected_val in overwrites_applied:
            updated_any = False
            for pass_idx in (0, 1):
                for s_idx, s_el in enumerate(surviving):
                    if s_el.role == "field":
                        continue
                    if pass_idx == 0 and not _boxes_overlap(s_el.bbox, ov_box):
                        continue
                    new_inner, hit_in = _replace_text_once(s_el.inner_text, orig_str, corrected_val)
                    new_content, hit_ct = _replace_text_once(s_el.text_content, orig_str, corrected_val)
                    if hit_in or hit_ct:
                        surviving[s_idx] = replace(
                            s_el,
                            inner_text=new_inner,
                            text_content=new_content,
                        )
                        updated_any = True
                if updated_any:
                    break

    total_gt = len(rendered.gt_elements)
    destroyed_fraction = round(len(dropped) / float(total_gt), 4) if total_gt > 0 else 0.0

    h_tuple = tuple(
        (float(h_total[r, 0]), float(h_total[r, 1]), float(h_total[r, 2]))
        for r in range(3)
    )
    return DegradedDocument(
        png_bytes=out_png,
        image_width=out_w,
        image_height=out_h,
        profile=resolved_profile,
        homography=h_tuple,
        operators_applied=tuple(operators_applied),
        surviving_elements=tuple(surviving),
        dropped_keys=tuple(dropped),
        unreadable_rect_indices=tuple(sorted(unreadable)),
        seed=int(seed),
        occluded_fields=tuple(occluded_fields),
        field_metadata=field_metadata,
        destroyed_fraction=destroyed_fraction,
        occlusion_fractions=occlusion_fractions,
        damage_records=tuple(damage_records),
        annotations=tuple(annotations),
        page_quad=page_quad,
        unclamped_field_bboxes=unclamped_field_bboxes,
        is_photo_profile=is_photo_flag,
    )


def check_destructive_occlusion_budget(
    degraded: DegradedDocument,
    *,
    max_destroyed_fraction: float = DEFAULT_MAX_DESTROYED_GT_FRACTION,
) -> QualityGateResult:
    """Reject a degraded document when destructive mutations wipe >80% of all GT elements."""
    if degraded.destroyed_fraction > float(max_destroyed_fraction):
        return QualityGateResult.reject(
            "excessive_gt_destruction",
            destroyed_fraction=degraded.destroyed_fraction,
            max_destroyed_fraction=float(max_destroyed_fraction),
            dropped_keys=list(degraded.dropped_keys),
            occluded_fields=list(degraded.occluded_fields),
        )
    return QualityGateResult.ok(
        destroyed_fraction=degraded.destroyed_fraction,
        occluded_field_count=len(degraded.occluded_fields),
    )


__all__ = [
    "ALL_DEGRADATION_PROFILES",
    "DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD",
    "DEFAULT_MAX_DESTROYED_GT_FRACTION",
    "VALID_PHOTO_PROFILES",
    "VALID_SCAN_PROFILES",
    "DegradedDocument",
    "check_destructive_occlusion_budget",
    "degrade_document",
]
