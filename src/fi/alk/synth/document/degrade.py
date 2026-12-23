"""Document scan degradation, homography box transformation, and occlusion-safe GT pruning."""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
from PIL import Image

from ...image_perturb import (
    DOCUMENT_SCAN_PROFILES,
    apply_document_scan_perturbations,
    resolve_document_scan_profile,
)
from ..quality import QualityGateResult
from .render import DomGtElement, RenderedDocument

VALID_SCAN_PROFILES: tuple[str, ...] = tuple(DOCUMENT_SCAN_PROFILES.keys())
DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD: float = 0.45
DEFAULT_MAX_DESTROYED_GT_FRACTION: float = 0.80


@dataclass(frozen=True)
class DegradedDocument:
    """Degraded document PNG paired with homography-transformed, occlusion-pruned GT elements."""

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


def _encode_stripped_rgb_png(raster: np.ndarray) -> bytes:
    """Encode an RGB uint8 numpy raster as a deterministic metadata-stripped PNG."""
    h, w, _c = raster.shape
    clean = Image.frombytes("RGB", (w, h), np.ascontiguousarray(raster, dtype=np.uint8).tobytes())
    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def degrade_document(
    rendered: RenderedDocument,
    *,
    profile: str = "office_scan",
    extra_operators: Sequence[str | tuple[str, Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    seed: int = 0,
    params: Mapping[str, Mapping[str, Any]] | None = None,
    destructive_occlusion_threshold: float = DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD,
) -> DegradedDocument:
    """Apply scan perturbations & composable mutations, transform GT boxes, and track damage.

    * Decodes ``rendered.png_bytes`` to an RGB ``uint8`` numpy raster.
    * Invokes :func:`apply_document_scan_perturbations` with ``boxes=gt_boxes``,
      ``protected_rects=gt_boxes``, and ``field_keys=gt_keys`` under deterministic ``seed``.
    * Drops ANY ``[data-gt]`` element whose index appears in ``unreadable_rect_indices``
      (never guesses occluded/torn/redacted text!) and records its key in ``occluded_fields``.
    * Updates authoritative GT for any ``handwritten_overwrite`` target element and records
      ``field_metadata[key] = {"was_overwritten": True, "original_value": ...}``.
    * Replaces every surviving element's ``bbox`` with its exact 3x3 homography-transformed,
      clamped, strictly valid bounding box.
    * Re-encodes clean, metadata-stripped PNG bytes.
    """
    profile = resolve_document_scan_profile(profile)
    with Image.open(io.BytesIO(rendered.png_bytes)) as img:
        raster = np.asarray(img.convert("RGB"), dtype=np.uint8).copy()

    gt_boxes = [list(el.bbox) for el in rendered.gt_elements]
    gt_keys = [el.key for el in rendered.gt_elements]
    gt_values = [el.inner_text for el in rendered.gt_elements]

    result = apply_document_scan_perturbations(
        raster,
        profile=profile,
        operators=extra_operators,
        boxes=gt_boxes,
        protected_rects=gt_boxes,
        field_keys=gt_keys,
        field_values=gt_values,
        destructive_occlusion_threshold=float(destructive_occlusion_threshold),
        seed=int(seed),
        params=params,
    )

    out_png = _encode_stripped_rgb_png(result.raster)
    out_h, out_w, _ = result.raster.shape
    w_f = float(out_w)
    h_f = float(out_h)

    unreadable = set(result.unreadable_rect_indices)
    surviving: list[DomGtElement] = []
    dropped: list[str] = []
    occluded_fields: list[str] = []
    field_metadata: dict[str, dict[str, Any]] = {}
    occlusion_fractions: dict[str, float] = {}

    for idx, el in enumerate(rendered.gt_elements):
        if idx in result.occlusion_fractions:
            occlusion_fractions[el.key] = float(result.occlusion_fractions[idx])
        if idx in unreadable:
            dropped.append(el.key)
            if el.role == "field" and el.key not in occluded_fields:
                occluded_fields.append(el.key)
            continue
        raw_box = result.boxes[idx]
        x0 = round(max(0.0, min(w_f, float(raw_box[0]))), 2)
        y0 = round(max(0.0, min(h_f, float(raw_box[1]))), 2)
        x1 = round(max(0.0, min(w_f, float(raw_box[2]))), 2)
        y1 = round(max(0.0, min(h_f, float(raw_box[3]))), 2)
        if not (0.0 <= x0 < x1 <= w_f and 0.0 <= y0 < y1 <= h_f):
            dropped.append(el.key)
            if el.role == "field" and el.key not in occluded_fields:
                occluded_fields.append(el.key)
            continue

        updated_el = replace(el, bbox=(x0, y0, x1, y1))
        if idx in result.handwritten_overwrites:
            ov = result.handwritten_overwrites[idx]
            orig_val = ov.get("original_text")
            if orig_val is None:
                orig_val = el.inner_text
            corrected_val = str(ov.get("corrected_text", el.inner_text))
            updated_el = replace(
                updated_el,
                inner_text=corrected_val,
                text_content=corrected_val,
            )
            field_metadata[el.key] = {
                "was_overwritten": True,
                "original_value": str(orig_val),
                "corrected_value": corrected_val,
            }
        surviving.append(updated_el)

    total_gt = len(rendered.gt_elements)
    destroyed_fraction = round(len(dropped) / float(total_gt), 4) if total_gt > 0 else 0.0

    h_tuple = tuple(
        (float(result.homography[r, 0]), float(result.homography[r, 1]), float(result.homography[r, 2]))
        for r in range(3)
    )
    return DegradedDocument(
        png_bytes=out_png,
        image_width=out_w,
        image_height=out_h,
        profile=profile,
        homography=h_tuple,
        operators_applied=tuple(dict(op) for op in result.operators_applied),
        surviving_elements=tuple(surviving),
        dropped_keys=tuple(dropped),
        unreadable_rect_indices=tuple(result.unreadable_rect_indices),
        seed=int(seed),
        occluded_fields=tuple(occluded_fields),
        field_metadata=field_metadata,
        destroyed_fraction=destroyed_fraction,
        occlusion_fractions=occlusion_fractions,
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
    "DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD",
    "DEFAULT_MAX_DESTROYED_GT_FRACTION",
    "VALID_SCAN_PROFILES",
    "DegradedDocument",
    "check_destructive_occlusion_budget",
    "degrade_document",
]
