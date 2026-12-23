"""Offline Chromium document rendering, strict DOM GT readback, and quality gates.

Ground truth text and bounding boxes are extracted STRICTLY from the rendered DOM
(``innerText`` and ``getBoundingClientRect`` via ``DOM_GT_READBACK_JS``) — never from
raw pre-CSS template strings.
"""

from __future__ import annotations

import importlib
import io
import os
import shutil
import struct
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from ...harness.corpora.layout import LAYOUT_LABELS
from ...harness.page_render import (
    DOM_GT_READBACK_JS,
    PageRenderError,
    extract_dom_gt_readback,
    render_page,
)
from ..quality import QualityGateResult, compose_gates

_LAYOUT_LABEL_SET: frozenset[str] = frozenset(LAYOUT_LABELS)
_SUPPORTED_FIELD_TYPES: frozenset[str] = frozenset(
    {"decimal", "currency", "date", "int", "bool", "string"}
)
_LINUX_CHROMIUM_PATHS: tuple[str, ...] = (
    "/usr/local/bin/alk-chromium",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
)
_MACOS_CHROMIUM_PATHS: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)

_DOCUMENT_DOM_READBACK_JS: str = (
    "() => {\n"
    f"  const payload = ({DOM_GT_READBACK_JS})();\n"
    "  payload.katexErrorCount = document.querySelectorAll('.katex-error').length;\n"
    "  return payload;\n"
    "}"
)


def ensure_chromium_env() -> str | None:
    """Ensure ``ALK_CHROMIUM`` resolves on macOS dev machines when Linux default paths are absent."""
    configured = os.environ.get("ALK_CHROMIUM", "").strip()
    if configured and Path(configured).is_file():
        return configured
    for cand in _LINUX_CHROMIUM_PATHS:
        if Path(cand).is_file():
            return cand
    for name in ("alk-chromium", "chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    for mac_cand in _MACOS_CHROMIUM_PATHS:
        if Path(mac_cand).is_file():
            os.environ.setdefault("ALK_CHROMIUM", mac_cand)
            return mac_cand
    return None


@dataclass(frozen=True)
class DomGtElement:
    """One ``[data-gt]`` element read directly back from rendered Chromium DOM."""

    key: str
    role: str
    field_type: str
    inner_text: str
    text_content: str
    bbox: tuple[float, float, float, float]
    overflow: bool
    visible: bool
    font_family: str


@dataclass(frozen=True)
class RenderedDocument:
    """Rendered offline document PNG and strictly DOM-derived ground truth."""

    png_bytes: bytes
    image_width: int
    image_height: int
    viewport: dict[str, Any]
    gt_elements: tuple[DomGtElement, ...]
    errors: tuple[str, ...] = ()
    template_family: str = ""
    template_variant: str = ""
    font_paths: tuple[str, ...] = ()


def render_document_html(
    html: str,
    *,
    width: int = 860,
    height: int = 1120,
    seed: int = 0,
    template_family: str = "",
    template_variant: str = "",
    font_paths: Sequence[str] = (),
    deadline_seconds: float = 60.0,
) -> RenderedDocument:
    """Render HTML offline via headless Chromium and extract strict DOM GT readback."""
    ensure_chromium_env()
    rendered = render_page(
        html,
        width=width,
        height=height,
        seed=seed,
        deadline_seconds=deadline_seconds,
        readback=_DOCUMENT_DOM_READBACK_JS,
    )
    if rendered.unavailable:
        err = "; ".join(rendered.errors) or "browser unavailable"
        raise PageRenderError(f"Chromium unavailable during document render: {err}")
    if not rendered.finished or not rendered.png:
        err = "; ".join(rendered.errors) or "render did not produce PNG output"
        raise PageRenderError(f"Document render failed: {err}")

    payload = extract_dom_gt_readback(rendered)
    viewport = dict(payload["viewport"])

    errors = list(rendered.errors)
    raw_rb = rendered.readback if isinstance(rendered.readback, dict) else {}
    katex_err_count = int(raw_rb.get("katexErrorCount") or 0)
    if katex_err_count > 0:
        errors.append(f"KaTeX rendered {katex_err_count} .katex-error element(s) in DOM")

    with Image.open(io.BytesIO(rendered.png)) as img:
        rgb = img.convert("RGB")
        img_w, img_h = rgb.size
        clean = Image.frombytes("RGB", (img_w, img_h), rgb.tobytes())
        buf = io.BytesIO()
        clean.save(buf, format="PNG", optimize=False)
        clean_png = buf.getvalue()

    vp_w = float(viewport.get("width") or img_w)
    vp_h = float(viewport.get("height") or img_h)
    scale_x = float(img_w) / vp_w if vp_w > 0.0 else 1.0
    scale_y = float(img_h) / vp_h if vp_h > 0.0 else 1.0

    elements: list[DomGtElement] = []
    for item in payload["elements"]:
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        rect = item["rect"]
        x0 = float(rect["x"]) * scale_x
        y0 = float(rect["y"]) * scale_y
        x1 = (float(rect["x"]) + float(rect["width"])) * scale_x
        y1 = (float(rect["y"]) + float(rect["height"])) * scale_y
        elements.append(
            DomGtElement(
                key=key,
                role=str(item.get("role") or "field").strip().lower(),
                field_type=str(item.get("field_type") or "string").strip().lower(),
                inner_text=str(item.get("innerText") or ""),
                text_content=str(item.get("textContent") or ""),
                bbox=(x0, y0, x1, y1),
                overflow=bool(item.get("overflow", False)),
                visible=bool(item.get("visible", False)),
                font_family=str(item.get("fontFamily") or ""),
            )
        )

    return RenderedDocument(
        png_bytes=clean_png,
        image_width=img_w,
        image_height=img_h,
        viewport=viewport,
        gt_elements=tuple(elements),
        errors=tuple(errors),
        template_family=template_family,
        template_variant=template_variant,
        font_paths=tuple(str(p) for p in font_paths),
    )


# ---------------------------------------------------------------------------
# Quality gates (integrated with fi.alk.synth.quality rejection sampling)
# ---------------------------------------------------------------------------


def check_non_blank_render(doc: RenderedDocument) -> QualityGateResult:
    """Reject empty, errored, or single-color blank renders."""
    if doc.errors:
        return QualityGateResult.reject("render_js_errors", errors=list(doc.errors))
    if not doc.png_bytes or doc.image_width <= 0 or doc.image_height <= 0:
        return QualityGateResult.reject("empty_render")
    with Image.open(io.BytesIO(doc.png_bytes)) as img:
        arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    std = float(arr.std())
    if std < 1.0:
        return QualityGateResult.reject("blank_render", pixel_std=std)
    return QualityGateResult.ok(pixel_std=round(std, 3), width=doc.image_width, height=doc.image_height)


def check_zero_overflow(doc: RenderedDocument) -> QualityGateResult:
    """Require zero overflow on every ``[data-gt]`` element and the document viewport."""
    overflowing = [el.key for el in doc.gt_elements if el.overflow]
    if overflowing:
        return QualityGateResult.reject("gt_element_overflow", overflowing_keys=overflowing)
    vp_w = float(doc.viewport.get("width") or 0)
    vp_h = float(doc.viewport.get("height") or 0)
    scroll_w = float(doc.viewport.get("scrollWidth") or 0)
    scroll_h = float(doc.viewport.get("scrollHeight") or 0)
    if vp_w > 0 and scroll_w > vp_w + 2.0:
        return QualityGateResult.reject(
            "viewport_horizontal_overflow", scroll_width=scroll_w, viewport_width=vp_w
        )
    if vp_h > 0 and scroll_h > vp_h + 2.0:
        return QualityGateResult.reject(
            "viewport_vertical_overflow", scroll_height=scroll_h, viewport_height=vp_h
        )
    return QualityGateResult.ok(gt_count=len(doc.gt_elements))


def check_gt_visibility_and_bounds(doc: RenderedDocument) -> QualityGateResult:
    """Require every ``[data-gt]`` element to be visible, positive-area, and inside the viewport."""
    if not doc.gt_elements:
        return QualityGateResult.reject("no_gt_elements")
    w = float(doc.image_width)
    h = float(doc.image_height)
    tol = 2.0
    invisible: list[str] = []
    out_of_bounds: list[str] = []
    for el in doc.gt_elements:
        x0, y0, x1, y1 = el.bbox
        if not el.visible or x1 <= x0 or y1 <= y0:
            invisible.append(el.key)
            continue
        if x0 < -tol or y0 < -tol or x1 > w + tol or y1 > h + tol:
            out_of_bounds.append(el.key)
    if invisible:
        return QualityGateResult.reject("gt_element_invisible", invisible_keys=invisible)
    if out_of_bounds:
        return QualityGateResult.reject("gt_element_out_of_bounds", out_of_bounds_keys=out_of_bounds)
    return QualityGateResult.ok(visible_gt_count=len(doc.gt_elements))


# ---------------------------------------------------------------------------
# TrueType / OpenType / TTC binary cmap glyph coverage reader (stdlib + fontTools)
# ---------------------------------------------------------------------------


def _parse_sfnt_cmap_at_offset(data: bytes, sfnt_offset: int) -> frozenset[int]:
    """Parse TrueType/OpenType ``cmap`` subtables (formats 4 and 12) at ``sfnt_offset``."""
    if sfnt_offset + 12 > len(data):
        raise ValueError("truncated SFNT header")
    num_tables = struct.unpack_from(">H", data, sfnt_offset + 4)[0]
    cmap_off: int | None = None
    for idx in range(num_tables):
        rec_off = sfnt_offset + 12 + idx * 16
        if rec_off + 16 > len(data):
            raise ValueError("truncated SFNT table directory")
        if data[rec_off : rec_off + 4] == b"cmap":
            cmap_off = struct.unpack_from(">I", data, rec_off + 8)[0]
            break
    if cmap_off is None or cmap_off + 4 > len(data):
        raise ValueError("SFNT font is missing a valid cmap table")

    num_subtables = struct.unpack_from(">H", data, cmap_off + 2)[0]
    codepoints: set[int] = set()
    for idx in range(num_subtables):
        rec_off = cmap_off + 4 + idx * 8
        if rec_off + 8 > len(data):
            break
        platform_id, encoding_id, rel_off = struct.unpack_from(">HHI", data, rec_off)
        if not ((platform_id == 3 and encoding_id in (1, 10)) or platform_id == 0):
            continue
        sub_off = cmap_off + rel_off
        if sub_off + 4 > len(data):
            continue
        fmt = struct.unpack_from(">H", data, sub_off)[0]
        if fmt == 4 and sub_off + 14 <= len(data):
            seg_count_x2 = struct.unpack_from(">H", data, sub_off + 6)[0]
            seg_count = seg_count_x2 // 2
            end_codes_off = sub_off + 14
            start_codes_off = end_codes_off + seg_count_x2 + 2
            id_delta_off = start_codes_off + seg_count_x2
            id_range_off = id_delta_off + seg_count_x2
            if id_range_off + seg_count_x2 > len(data):
                continue
            for seg in range(seg_count):
                end_c = struct.unpack_from(">H", data, end_codes_off + seg * 2)[0]
                start_c = struct.unpack_from(">H", data, start_codes_off + seg * 2)[0]
                if start_c == 0xFFFF and end_c == 0xFFFF:
                    continue
                delta = struct.unpack_from(">h", data, id_delta_off + seg * 2)[0]
                range_off = struct.unpack_from(">H", data, id_range_off + seg * 2)[0]
                if range_off == 0:
                    for cp in range(start_c, end_c + 1):
                        if (cp + delta) & 0xFFFF:
                            codepoints.add(cp)
                else:
                    slot_base = id_range_off + seg * 2 + range_off
                    for cp in range(start_c, end_c + 1):
                        addr = slot_base + (cp - start_c) * 2
                        if addr + 2 <= len(data):
                            gid = struct.unpack_from(">H", data, addr)[0]
                            if gid != 0 and ((gid + delta) & 0xFFFF) != 0:
                                codepoints.add(cp)
        elif fmt == 12 and sub_off + 16 <= len(data):
            num_groups = struct.unpack_from(">I", data, sub_off + 12)[0]
            grp_base = sub_off + 16
            for grp in range(num_groups):
                g_off = grp_base + grp * 12
                if g_off + 12 > len(data):
                    break
                start_c, end_c, _start_gid = struct.unpack_from(">III", data, g_off)
                codepoints.update(range(start_c, end_c + 1))
    return frozenset(codepoints)


@lru_cache(maxsize=64)
def _parse_single_font_cmap(resolved_path: str) -> frozenset[int]:
    """Read supported Unicode codepoints from one TTF/OTF/TTC font file."""
    path = Path(resolved_path)
    if not path.is_file():
        raise FileNotFoundError(f"pinned font file not found: {path}")

    try:
        ttlib = importlib.import_module("fontTools.ttLib")
    except ImportError:
        ttlib = None

    if ttlib is not None:
        kwargs: dict[str, Any] = {"lazy": True}
        if path.suffix.lower() == ".ttc":
            kwargs["fontNumber"] = 0
        with ttlib.TTFont(str(path), **kwargs) as font:
            best = font.getBestCmap()
            if not best:
                raise ValueError(f"pinned font has empty cmap: {path}")
            return frozenset(int(cp) for cp in best.keys())

    data = path.read_bytes()
    if len(data) < 12:
        raise ValueError(f"pinned font file is truncated: {path}")
    if data[:4] == b"ttcf":
        if len(data) < 16:
            raise ValueError(f"pinned TTC font header is truncated: {path}")
        num_fonts = struct.unpack_from(">I", data, 8)[0]
        if num_fonts < 1:
            raise ValueError(f"pinned TTC font contains zero faces: {path}")
        face0_offset = struct.unpack_from(">I", data, 12)[0]
        cps = _parse_sfnt_cmap_at_offset(data, face0_offset)
    else:
        cps = _parse_sfnt_cmap_at_offset(data, 0)
    if not cps:
        raise ValueError(f"pinned font yielded zero Unicode cmap codepoints: {path}")
    return cps


def _load_font_cmap_codepoints(font_paths: Sequence[str | Path]) -> set[int]:
    """Return the union of Unicode codepoints supported by ``font_paths``.

    Uses ``fontTools.ttLib.TTFont`` when installed and falls back to the built-in stdlib
    TrueType/OpenType/TTC ``cmap`` (format 4 & format 12) parser so real binary glyph
    coverage is ALWAYS enforced.
    """
    codepoints: set[int] = set()
    for raw_path in font_paths:
        path = Path(raw_path)
        if not path.is_file():
            raise FileNotFoundError(f"pinned font file not found: {path}")
        codepoints.update(_parse_single_font_cmap(str(path.resolve())))
    return codepoints


def check_font_cmap_coverage(
    doc: RenderedDocument,
    *,
    font_paths: Sequence[str | Path] | None = None,
) -> QualityGateResult:
    """Verify 100% real binary ``cmap`` glyph coverage against pinned on-disk font files.

    Fails closed when ``font_paths`` is empty, a pinned font file is missing, or any
    non-whitespace ground-truth character is absent from the pinned font ``cmap`` tables.
    """
    effective_paths = tuple(font_paths) if font_paths is not None else tuple(doc.font_paths)
    if not effective_paths:
        return QualityGateResult.reject(
            "missing_pinned_fonts",
            detail="pinned on-disk font_paths are required for 100% cmap glyph verification",
        )
    try:
        supported = _load_font_cmap_codepoints(effective_paths)
    except FileNotFoundError as exc:
        return QualityGateResult.reject("pinned_font_missing", detail=str(exc))
    except (ValueError, OSError, struct.error) as exc:
        return QualityGateResult.reject("invalid_pinned_font", detail=str(exc))

    missing: list[str] = []
    for el in doc.gt_elements:
        # Image regions and KaTeX-typeset formulas (rendered via /opt/katex/fonts/*.woff2
        # and verified separately via throwOnError:true + zero .katex-error DOM readback)
        # do not draw from body TTF fonts.
        if el.role in ("image", "formula"):
            continue
        for ch in el.inner_text:
            if ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf"):
                continue
            if ord(ch) not in supported:
                missing.append(f"U+{ord(ch):04X}")
    if missing:
        return QualityGateResult.reject(
            "missing_glyphs", missing_codepoints=sorted(set(missing))[:20]
        )
    return QualityGateResult.ok(cmap_checked=True, pinned_fonts=len(effective_paths))


def make_document_quality_gate(
    *,
    font_paths: Sequence[str | Path] | None = None,
) -> Callable[[RenderedDocument], QualityGateResult]:
    """Build the standard composed quality gate for rendered synthetic documents."""
    return compose_gates(
        check_non_blank_render,
        check_zero_overflow,
        check_gt_visibility_and_bounds,
        lambda doc: check_font_cmap_coverage(doc, font_paths=font_paths),
    )


# ---------------------------------------------------------------------------
# Strict DOM-derived GT extractors (fields, layout regions, page OCR text)
# ---------------------------------------------------------------------------


def extract_fields_from_gt(
    elements: Sequence[DomGtElement],
) -> tuple[dict[str, str], dict[str, str]]:
    """Extract ``(fields_dict, field_types_dict)`` strictly from rendered DOM ``innerText``."""
    fields: dict[str, str] = {}
    field_types: dict[str, str] = {}
    for el in elements:
        if el.role != "field":
            continue
        val = " ".join(unicodedata.normalize("NFC", el.inner_text).split())
        if not val:
            continue
        fields[el.key] = val
        ftype = el.field_type if el.field_type in _SUPPORTED_FIELD_TYPES else "string"
        field_types[el.key] = ftype
    return fields, field_types


def extract_layout_regions_from_gt(
    elements: Sequence[DomGtElement],
    *,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    """Extract valid ``[{"label": ..., "bbox": [x0, y0, x1, y1]}]`` regions from DOM GT."""
    w = float(width)
    h = float(height)
    regions: list[dict[str, Any]] = []
    for el in elements:
        if el.role not in _LAYOUT_LABEL_SET:
            continue
        x0 = round(max(0.0, min(w, float(el.bbox[0]))), 2)
        y0 = round(max(0.0, min(h, float(el.bbox[1]))), 2)
        x1 = round(max(0.0, min(w, float(el.bbox[2]))), 2)
        y1 = round(max(0.0, min(h, float(el.bbox[3]))), 2)
        if not (0.0 <= x0 < x1 <= w and 0.0 <= y0 < y1 <= h):
            continue
        regions.append({"label": el.role, "bbox": [x0, y0, x1, y1]})
    return regions


def extract_page_text_from_gt(elements: Sequence[DomGtElement]) -> str:
    """Assemble full-page OCR ground truth strictly from top-level rendered DOM ``innerText``."""
    blocks = [el for el in elements if el.role in _LAYOUT_LABEL_SET and el.role != "image"]
    source = blocks if blocks else list(elements)
    parts: list[str] = []
    for el in source:
        text = " ".join(unicodedata.normalize("NFC", el.inner_text).split())
        if text:
            parts.append(text)
    return "\n".join(parts)


__all__ = [
    "DomGtElement",
    "RenderedDocument",
    "check_font_cmap_coverage",
    "check_gt_visibility_and_bounds",
    "check_non_blank_render",
    "check_zero_overflow",
    "ensure_chromium_env",
    "extract_fields_from_gt",
    "extract_layout_regions_from_gt",
    "extract_page_text_from_gt",
    "make_document_quality_gate",
    "render_document_html",
]
