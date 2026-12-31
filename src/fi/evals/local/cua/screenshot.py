"""PIL-based screenshot parsing and bounding-box extraction helpers."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

from .bbox import BBoxInput, _coerce_bbox


def _require_pil_image() -> Any:
    try:
        from PIL import Image
    except ImportError as exc:
        raise ImportError(
            "Pillow is required for fi.evals.local.cua.screenshot helpers"
        ) from exc
    return Image


def load_screenshot(source: Any) -> Any:
    """Load a screenshot from a PIL Image, raw bytes, base64 string, or file path."""
    Image = _require_pil_image()
    if isinstance(source, Image.Image):
        return source
    if isinstance(source, (bytes, bytearray)):
        return Image.open(BytesIO(source))
    if isinstance(source, Path):
        return Image.open(source)
    if isinstance(source, str):
        if source.startswith("data:image/"):
            _, _, encoded = source.partition(",")
            return Image.open(BytesIO(base64.b64decode(encoded)))
        try:
            candidate = Path(source)
            if candidate.exists():
                return Image.open(candidate)
        except (OSError, ValueError):
            pass
        return Image.open(BytesIO(base64.b64decode(source)))
    raise TypeError(f"Unsupported screenshot source type: {type(source).__name__}")


def screenshot_dimensions(source: Any) -> tuple[int, int]:
    """Return ``(width, height)`` of a screenshot."""
    image = load_screenshot(source)
    return (int(image.width), int(image.height))


def _to_pixel_box(
    bbox: BBoxInput,
    width: int,
    height: int,
    *,
    normalized: bool = False,
) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = _coerce_bbox(bbox)
    if normalized:
        x1, x2 = x1 * width, x2 * width
        y1, y2 = y1 * height, y2 * height
    px1 = max(0, min(width, int(round(x1))))
    py1 = max(0, min(height, int(round(y1))))
    px2 = max(px1, min(width, int(round(x2))))
    py2 = max(py1, min(height, int(round(y2))))
    return (px1, py1, px2, py2)


def crop_bbox(
    source: Any,
    bbox: BBoxInput,
    *,
    normalized: bool = False,
) -> Any:
    """Crop ``bbox`` from ``source`` screenshot and return a PIL Image."""
    image = load_screenshot(source)
    pixel_box = _to_pixel_box(
        bbox, image.width, image.height, normalized=normalized
    )
    return image.crop(pixel_box)


def extract_bbox_regions(
    source: Any,
    bboxes: Sequence[BBoxInput],
    *,
    normalized: bool = False,
) -> list[dict[str, Any]]:
    """Extract cropped PIL regions and pixel bounds for a sequence of bboxes."""
    image = load_screenshot(source)
    regions: list[dict[str, Any]] = []
    for raw in bboxes:
        coerced = _coerce_bbox(raw)
        px1, py1, px2, py2 = _to_pixel_box(
            coerced, image.width, image.height, normalized=normalized
        )
        regions.append(
            {
                "bbox": coerced,
                "pixel_bbox": (px1, py1, px2, py2),
                "width": px2 - px1,
                "height": py2 - py1,
                "image": image.crop((px1, py1, px2, py2)),
            }
        )
    return regions
