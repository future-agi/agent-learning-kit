"""Multi-page A4 document pagination, carried-forward subtotal tracking, and Chromium clip/PDF capture.

Templates emit ``<section class="page" style="width:210mm;height:297mm">`` blocks.
Long tables (12–25 invoice lines, 30–90 bank transactions, 25–60 lab analytes) are split
across pages with explicit ``Carried forward`` / ``Brought forward`` subtotal rows whose
DOM ``data-gt`` values become cross-page ground-truth fields.
"""

from __future__ import annotations

import base64
import io
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, TypeVar

from PIL import Image

from .render import (
    ChromiumPagePool,
    DomGtElement,
    RenderedDocument,
    extract_fields_from_gt,
)

T = TypeVar("T")
_CENT = Decimal("0.01")

# ISO A4 physical dimensions and CSS 96-DPI pixel equivalents.
A4_WIDTH_MM: float = 210.0
A4_HEIGHT_MM: float = 297.0
A4_CSS_WIDTH: int = 794
A4_CSS_HEIGHT: int = 1123


@dataclass(frozen=True)
class PaginatedPageChunk:
    """One page slice of a paginated table with exact carried/brought-forward totals."""

    page_index: int
    total_pages: int
    rows: tuple[Any, ...]
    brought_forward: Decimal | None
    carried_forward: Decimal | None
    is_first: bool
    is_last: bool


def paginate_rows_with_subtotals(
    rows: Sequence[T],
    *,
    value_fn: Callable[[T], Decimal] | None = None,
    first_page_rows: int = 12,
    cont_page_rows: int = 18,
    final_page_max_rows: int | None = None,
    initial_total: Decimal = Decimal("0.00"),
) -> list[PaginatedPageChunk]:
    """Split ``rows`` across A4 pages with exact Decimal carried/brought-forward running totals.

    * Page 0 holds up to ``first_page_rows`` rows.
    * Continuation pages hold up to ``cont_page_rows`` rows.
    * If ``final_page_max_rows`` is set and the last slice exceeds it (e.g. to leave room for
      invoice tax summary + signature blocks), trailing rows spill cleanly to an extra final page.
    * Every non-final page records ``carried_forward``; every page after page 0 records
      ``brought_forward == prev_page.carried_forward``.
    """
    items = list(rows)
    if not items:
        return [
            PaginatedPageChunk(
                page_index=0,
                total_pages=1,
                rows=(),
                brought_forward=None,
                carried_forward=None,
                is_first=True,
                is_last=True,
            )
        ]

    fp = max(1, int(first_page_rows))
    cp = max(1, int(cont_page_rows))
    raw_chunks: list[list[T]] = []

    idx = 0
    raw_chunks.append(items[idx : idx + fp])
    idx += fp
    while idx < len(items):
        raw_chunks.append(items[idx : idx + cp])
        idx += cp

    if final_page_max_rows is not None and final_page_max_rows > 0:
        fmax = int(final_page_max_rows)
        if len(raw_chunks[-1]) > fmax:
            last = raw_chunks.pop()
            # Keep at least 1 row on the penultimate page and move remainder to the final page.
            split_at = max(1, len(last) - fmax)
            raw_chunks.append(last[:split_at])
            raw_chunks.append(last[split_at:])

    total_pages = len(raw_chunks)
    running = Decimal(str(initial_total)).quantize(_CENT, rounding=ROUND_HALF_UP)
    result: list[PaginatedPageChunk] = []

    for p_idx, chunk in enumerate(raw_chunks):
        is_first = p_idx == 0
        is_last = p_idx == total_pages - 1
        bf: Decimal | None = running if (not is_first and value_fn is not None) else None
        if value_fn is not None:
            for item in chunk:
                running = (running + Decimal(str(value_fn(item)))).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )
        cf: Decimal | None = running if (not is_last and value_fn is not None) else None
        result.append(
            PaginatedPageChunk(
                page_index=p_idx,
                total_pages=total_pages,
                rows=tuple(chunk),
                brought_forward=bf,
                carried_forward=cf,
                is_first=is_first,
                is_last=is_last,
            )
        )
    return result


def paginate_rows_by_heights(
    rows: Sequence[T],
    row_heights_px: Sequence[float],
    *,
    first_page_budget_px: float = 520.0,
    cont_page_budget_px: float = 820.0,
    carry_row_height_px: float = 26.0,
    value_fn: Callable[[T], Decimal] | None = None,
    initial_total: Decimal = Decimal("0.00"),
) -> list[PaginatedPageChunk]:
    """Split ``rows`` using DOM-measured ``row_heights_px`` so zero rows overflow a page."""
    if len(rows) != len(row_heights_px):
        raise ValueError("rows and row_heights_px must have identical length")
    if not rows:
        return paginate_rows_with_subtotals(rows, value_fn=value_fn, initial_total=initial_total)

    raw_chunks: list[list[T]] = []
    cur: list[T] = []
    used = 0.0
    page_idx = 0

    for item, rh in zip(rows, row_heights_px, strict=True):
        budget = first_page_budget_px if page_idx == 0 else cont_page_budget_px
        # Reserve space for brought/carried forward rows when splitting.
        eff_budget = max(40.0, budget - carry_row_height_px * (2.0 if page_idx > 0 else 1.0))
        if cur and used + float(rh) > eff_budget:
            raw_chunks.append(cur)
            cur = [item]
            used = float(rh)
            page_idx += 1
        else:
            cur.append(item)
            used += float(rh)
    if cur:
        raw_chunks.append(cur)

    total_pages = len(raw_chunks)
    running = Decimal(str(initial_total)).quantize(_CENT, rounding=ROUND_HALF_UP)
    out: list[PaginatedPageChunk] = []
    for p_idx, chunk in enumerate(raw_chunks):
        is_first = p_idx == 0
        is_last = p_idx == total_pages - 1
        bf = running if (not is_first and value_fn is not None) else None
        if value_fn is not None:
            for item in chunk:
                running = (running + Decimal(str(value_fn(item)))).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )
        cf = running if (not is_last and value_fn is not None) else None
        out.append(
            PaginatedPageChunk(
                page_index=p_idx,
                total_pages=total_pages,
                rows=tuple(chunk),
                brought_forward=bf,
                carried_forward=cf,
                is_first=is_first,
                is_last=is_last,
            )
        )
    return out


def build_multipage_html(
    page_inner_htmls: Sequence[str],
    *,
    title: str,
    css: str,
    lang: str = "en",
) -> str:
    """Wrap page contents into strict A4 ``<section class="page" style="width:210mm;height:297mm">`` blocks."""
    base_page_css = """
@page { size: 210mm 297mm; margin: 0; }
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: #ffffff; color: #111827; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
section.page {
  width: 210mm;
  height: 297mm;
  position: relative;
  overflow: hidden;
  background: #ffffff;
  page-break-after: always;
  break-after: page;
}
section.page:last-child {
  page-break-after: auto;
  break-after: auto;
}
"""
    sections = "".join(
        f'<section class="page" data-page-index="{idx}" style="width:210mm;height:297mm">{inner}</section>'
        for idx, inner in enumerate(page_inner_htmls)
    )
    safe_title = title.replace("<", "&lt;").replace(">", "&gt;")
    return (
        f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8">'
        f"<title>{safe_title}</title>"
        f"<style>{base_page_css}\n{css}</style>"
        f"</head><body>{sections}</body></html>"
    )


def count_pdf_pages(pdf_bytes: bytes) -> int:
    """Count pages in a PDF byte stream without external PDF libraries."""
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return 0
    # Match individual page dictionary objects (/Type /Page not followed by 's').
    matches = re.findall(rb"/Type\s*/Page(?![A-Za-z])", pdf_bytes)
    return len(matches)


@dataclass(frozen=True)
class RenderedDocumentPacket:
    """Multi-page rendered document packet with per-page PNGs, page-indexed GT, and optional PDF."""

    pages: tuple[RenderedDocument, ...]
    device_scale_factor: float
    fields: dict[str, str]
    field_types: dict[str, str]
    field_pages: dict[str, int]
    carried_forward_fields: dict[str, str] = field(default_factory=dict)
    pdf_bytes: bytes | None = None
    pdf_page_count: int | None = None
    template_family: str = ""
    template_variant: str = ""
    font_paths: tuple[str, ...] = ()

    @property
    def page_count(self) -> int:
        return len(self.pages)


_MULTIPAGE_READBACK_JS: str = """
() => {
  const sections = Array.from(document.querySelectorAll('section.page'));
  const pageRects = sections.map((sec, idx) => {
    const r = sec.getBoundingClientRect();
    return {
      pageIndex: idx,
      x: r.left + window.scrollX,
      y: r.top + window.scrollY,
      width: r.width,
      height: r.height,
      scrollWidth: sec.scrollWidth,
      scrollHeight: sec.scrollHeight,
    };
  });
  const nodes = Array.from(document.querySelectorAll('[data-gt]'));
  const elements = nodes.map((el) => {
    const r = el.getBoundingClientRect();
    const absX = r.left + window.scrollX;
    const absY = r.top + window.scrollY;
    const cs = window.getComputedStyle(el);
    const parentPage = el.closest('section.page');
    let pageIndex = 0;
    if (parentPage) {
      const found = sections.indexOf(parentPage);
      if (found >= 0) pageIndex = found;
    } else if (pageRects.length > 0) {
      const cy = absY + r.height * 0.5;
      for (let i = 0; i < pageRects.length; i++) {
        if (cy >= pageRects[i].y && cy <= pageRects[i].y + pageRects[i].height) {
          pageIndex = i;
          break;
        }
      }
    }
    const visible = cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0 && r.width > 0 && r.height > 0;
    const overflow = (el.scrollWidth > el.clientWidth + 2) || (el.scrollHeight > el.clientHeight + 2);
    return {
      key: el.getAttribute('data-gt') || '',
      role: el.getAttribute('data-gt-role') || 'field',
      field_type: el.getAttribute('data-gt-type') || 'string',
      innerText: (el.innerText || '').trim(),
      textContent: (el.textContent || '').trim(),
      rect: { x: absX, y: absY, width: r.width, height: r.height },
      pageIndex,
      overflow,
      visible,
      fontFamily: cs.fontFamily || '',
    };
  });
  return {
    viewport: {
      width: window.innerWidth,
      height: window.innerHeight,
      scrollWidth: document.documentElement.scrollWidth,
      scrollHeight: document.documentElement.scrollHeight,
      devicePixelRatio: window.devicePixelRatio || 1,
    },
    pages: pageRects,
    elements,
  };
}
"""


def render_multipage_document(
    html: str,
    *,
    device_scale_factor: float = 2.0,
    include_pdf: bool = False,
    seed: int = 0,
    template_family: str = "",
    template_variant: str = "",
    font_paths: Sequence[str] = (),
    deadline_seconds: float = 60.0,
    renderer: ChromiumPagePool | None = None,
) -> RenderedDocumentPacket:
    """Render a multi-page ``<section class="page">`` HTML document at 2.0–2.5× scale + optional PDF.

    Captures each A4 ``<section class="page">`` via CDP ``Page.captureScreenshot`` with exact
    ``clip`` coordinates, scales DOM GT boxes into page-local pixels, assigns ``page_index`` to
    every ``DomGtElement``, and optionally generates a matching PDF via ``Page.printToPDF``.
    """
    dsf = float(max(1.0, min(3.0, device_scale_factor)))
    owns_pool = renderer is None
    pool = renderer if renderer is not None else ChromiumPagePool()
    try:
        raw_pages, rb_payload, pdf_bytes, errors = pool.render_multipage(
            html,
            viewport_width=A4_CSS_WIDTH,
            viewport_height=A4_CSS_HEIGHT,
            device_scale_factor=dsf,
            readback_js=_MULTIPAGE_READBACK_JS,
            include_pdf=include_pdf,
            seed=seed,
            deadline_seconds=deadline_seconds,
        )
    finally:
        if owns_pool:
            pool.close()

    page_rects: list[dict[str, Any]] = list(rb_payload.get("pages") or [])
    raw_elements: list[dict[str, Any]] = list(rb_payload.get("elements") or [])
    rendered_pages: list[RenderedDocument] = []

    all_fields: dict[str, str] = {}
    all_field_types: dict[str, str] = {}
    field_pages: dict[str, int] = {}
    carried_fields: dict[str, str] = {}

    for p_idx, png_bytes in enumerate(raw_pages):
        with Image.open(io.BytesIO(png_bytes)) as img:
            rgb = img.convert("RGB")
            img_w, img_h = rgb.size
            clean = Image.frombytes("RGB", (img_w, img_h), rgb.tobytes())
            buf = io.BytesIO()
            clean.save(buf, format="PNG", optimize=False)
            clean_png = buf.getvalue()

        pr = page_rects[p_idx] if p_idx < len(page_rects) else {
            "x": 0.0,
            "y": 0.0,
            "width": float(A4_CSS_WIDTH),
            "height": float(A4_CSS_HEIGHT),
            "scrollWidth": float(A4_CSS_WIDTH),
            "scrollHeight": float(A4_CSS_HEIGHT),
        }
        pr_x = float(pr["x"])
        pr_y = float(pr["y"])
        pr_w = max(1.0, float(pr["width"]))
        pr_h = max(1.0, float(pr["height"]))
        sx = float(img_w) / pr_w
        sy = float(img_h) / pr_h

        page_els: list[DomGtElement] = []
        for item in raw_elements:
            if int(item.get("pageIndex", 0)) != p_idx:
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            rect = item["rect"]
            x0 = (float(rect["x"]) - pr_x) * sx
            y0 = (float(rect["y"]) - pr_y) * sy
            x1 = (float(rect["x"]) + float(rect["width"]) - pr_x) * sx
            y1 = (float(rect["y"]) + float(rect["height"]) - pr_y) * sy
            page_els.append(
                DomGtElement(
                    key=key,
                    role=str(item.get("role") or "field").strip().lower(),
                    field_type=str(item.get("field_type") or "string").strip().lower(),
                    inner_text=str(item.get("innerText") or ""),
                    text_content=str(item.get("textContent") or ""),
                    bbox=(round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)),
                    overflow=bool(item.get("overflow", False)),
                    visible=bool(item.get("visible", False)),
                    font_family=str(item.get("fontFamily") or ""),
                    page_index=p_idx,
                )
            )

        p_fields, p_ftypes = extract_fields_from_gt(page_els)
        for fk, fv in p_fields.items():
            all_fields[fk] = fv
            all_field_types[fk] = p_ftypes[fk]
            field_pages[fk] = p_idx
            if "carried_forward" in fk or "brought_forward" in fk:
                carried_fields[fk] = fv

        rendered_pages.append(
            RenderedDocument(
                png_bytes=clean_png,
                image_width=img_w,
                image_height=img_h,
                viewport={
                    "width": pr_w,
                    "height": pr_h,
                    "scrollWidth": float(pr.get("scrollWidth") or pr_w),
                    "scrollHeight": float(pr.get("scrollHeight") or pr_h),
                    "devicePixelRatio": dsf,
                    "page_index": p_idx,
                },
                gt_elements=tuple(page_els),
                errors=tuple(errors),
                template_family=template_family,
                template_variant=template_variant,
                font_paths=tuple(str(p) for p in font_paths),
            )
        )

    pdf_pages = count_pdf_pages(pdf_bytes) if pdf_bytes else None
    return RenderedDocumentPacket(
        pages=tuple(rendered_pages),
        device_scale_factor=dsf,
        fields=all_fields,
        field_types=all_field_types,
        field_pages=field_pages,
        carried_forward_fields=carried_fields,
        pdf_bytes=pdf_bytes,
        pdf_page_count=pdf_pages,
        template_family=template_family,
        template_variant=template_variant,
        font_paths=tuple(str(p) for p in font_paths),
    )


def _decode_cdp_b64(payload: str) -> bytes:
    return base64.b64decode(payload) if payload else b""


__all__ = [
    "A4_CSS_HEIGHT",
    "A4_CSS_WIDTH",
    "A4_HEIGHT_MM",
    "A4_WIDTH_MM",
    "PaginatedPageChunk",
    "RenderedDocumentPacket",
    "build_multipage_html",
    "count_pdf_pages",
    "paginate_rows_by_heights",
    "paginate_rows_with_subtotals",
    "render_multipage_document",
]
