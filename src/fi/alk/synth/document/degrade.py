"""Document scan degradation, homography box transformation, and occlusion-safe GT pruning."""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from PIL import Image

from ...image_perturb import (
    DOCUMENT_SCAN_PROFILES,
    apply_document_scan_perturbations,
)
from .render import DomGtElement, RenderedDocument

VALID_SCAN_PROFILES: tuple[str, ...] = tuple(DOCUMENT_SCAN_PROFILES.keys())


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
) -> DegradedDocument:
    """Apply scan perturbations to a rendered document, transform GT boxes, and drop occluded GT.

    * Decodes ``rendered.png_bytes`` to an RGB ``uint8`` numpy raster.
    * Invokes :func:`apply_document_scan_perturbations` with ``boxes=gt_boxes`` and
      ``protected_rects=gt_boxes`` under deterministic ``seed``.
    * Drops ANY ``[data-gt]`` element whose index appears in ``unreadable_rect_indices``
      (never guesses occluded text!).
    * Replaces every surviving element's ``bbox`` with its exact 3x3 homography-transformed,
      clamped, strictly valid bounding box.
    * Re-encodes clean, metadata-stripped PNG bytes.
    """
    with Image.open(io.BytesIO(rendered.png_bytes)) as img:
        raster = np.asarray(img.convert("RGB"), dtype=np.uint8).copy()

    img_h, img_w, _ = raster.shape
    gt_boxes = [list(el.bbox) for el in rendered.gt_elements]

    result = apply_document_scan_perturbations(
        raster,
        profile=profile,
        operators=extra_operators,
        boxes=gt_boxes,
        protected_rects=gt_boxes,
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

    for idx, el in enumerate(rendered.gt_elements):
        if idx in unreadable:
            dropped.append(el.key)
            continue
        raw_box = result.boxes[idx]
        x0 = round(max(0.0, min(w_f, float(raw_box[0]))), 2)
        y0 = round(max(0.0, min(h_f, float(raw_box[1]))), 2)
        x1 = round(max(0.0, min(w_f, float(raw_box[2]))), 2)
        y1 = round(max(0.0, min(h_f, float(raw_box[3]))), 2)
        if not (0.0 <= x0 < x1 <= w_f and 0.0 <= y0 < y1 <= h_f):
            dropped.append(el.key)
            continue
        surviving.append(replace(el, bbox=(x0, y0, x1, y1)))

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
    )


__all__ = [
    "VALID_SCAN_PROFILES",
    "DegradedDocument",
    "degrade_document",
]
