"""Native design-document capture and SVG parsing for CUA grading (`alk.design-document.v1`).

Extraction and rendering live here; scoring is owned by ``fi.alk.harness.run.document_verifier``
via the shared ``SurfaceArtifacts`` contract. Any extraction or size-cap failure populates
``SurfaceArtifacts.problem`` so the episode is marked ``UNMEASURED`` (``reward: null``),
never ``0.0`` and never a pass.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import defusedxml.ElementTree as DefusedET

DESIGN_DOCUMENT_SCHEMA = "alk.design-document.v1"
MAX_DOCUMENT_BYTES = 256 * 1024  # 256 KiB
MAX_PNG_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_PENDING_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class ArtifactFile:
    """One sealed file written into a trial's artifact directory."""

    role: Literal["document", "native", "render", "final_screen"]
    path: str  # relative to the artifact folder
    media_type: str
    sha256: str
    size: int


@dataclass(frozen=True)
class SurfaceArtifacts:
    """Captured terminal document and rendered/native files handed to ``verify_document``."""

    document: Mapping[str, Any] | None
    files: tuple[ArtifactFile, ...]
    root: Path
    problem: str = ""  # non-empty => our fault, trial is UNMEASURED


# --- 2D affine transform helpers for SVG parsing -------------------------------------------------

_Matrix = tuple[float, float, float, float, float, float]  # (a, b, c, d, e, f)
_IDENTITY: _Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_TRANSFORM_RE = re.compile(r"([a-zA-Z]+)\s*\(([^)]*)\)")
_NUMBER_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_STYLE_PAIR_RE = re.compile(r"([a-zA-Z0-9_-]+)\s*:\s*([^;]+)")


def _matmul(m1: _Matrix, m2: _Matrix) -> _Matrix:
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _apply_matrix(m: _Matrix, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _parse_transform(raw: str | None) -> _Matrix:
    if not raw or not raw.strip():
        return _IDENTITY
    mat = _IDENTITY
    for match in _TRANSFORM_RE.finditer(raw):
        fn = match.group(1).strip().lower()
        nums = [float(n) for n in _NUMBER_RE.findall(match.group(2))]
        step: _Matrix | None = None
        if fn == "matrix" and len(nums) >= 6:
            step = (nums[0], nums[1], nums[2], nums[3], nums[4], nums[5])
        elif fn == "translate" and len(nums) >= 1:
            tx = nums[0]
            ty = nums[1] if len(nums) >= 2 else 0.0
            step = (1.0, 0.0, 0.0, 1.0, tx, ty)
        elif fn == "scale" and len(nums) >= 1:
            sx = nums[0]
            sy = nums[1] if len(nums) >= 2 else sx
            step = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif fn == "rotate" and len(nums) >= 1:
            rad = math.radians(nums[0])
            cos_a = math.cos(rad)
            sin_a = math.sin(rad)
            rot: _Matrix = (cos_a, sin_a, -sin_a, cos_a, 0.0, 0.0)
            if len(nums) >= 3:
                cx, cy = nums[1], nums[2]
                step = _matmul(
                    _matmul((1.0, 0.0, 0.0, 1.0, cx, cy), rot),
                    (1.0, 0.0, 0.0, 1.0, -cx, -cy),
                )
            else:
                step = rot
        elif fn == "skewx" and len(nums) >= 1:
            step = (1.0, 0.0, math.tan(math.radians(nums[0])), 1.0, 0.0, 0.0)
        elif fn == "skewy" and len(nums) >= 1:
            step = (1.0, math.tan(math.radians(nums[0])), 0.0, 1.0, 0.0, 0.0)
        if step is not None:
            mat = _matmul(mat, step)
    return mat


def _matrix_angle_degrees(m: _Matrix) -> float:
    a, b, _c, _d, _e, _f = m
    angle = math.degrees(math.atan2(b, a))
    if abs(angle) < 1e-6:
        return 0.0
    return round(angle % 360.0, 3)


def _matrix_flipped(m: _Matrix) -> tuple[bool, bool]:
    a, b, c, d, _e, _f = m
    det = a * d - b * c
    flip_x = a < 0 and det < 0
    flip_y = d < 0 and det < 0
    return flip_x, flip_y


def _parse_length(raw: str | None, default: float = 0.0) -> float:
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    match = _NUMBER_RE.match(text)
    if not match:
        return default
    val = float(match.group(0))
    unit = text[match.end() :].strip().lower()
    if unit == "pt":
        return val * (96.0 / 72.0)
    if unit == "mm":
        return val * (96.0 / 25.4)
    if unit == "cm":
        return val * (96.0 / 2.54)
    if unit == "in":
        return val * 96.0
    return val


def _parse_style(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    return {
        k.strip().lower(): v.strip() for k, v in _STYLE_PAIR_RE.findall(str(raw))
    }


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _safe_asset_id(href: str, workspace_dir: Path | None) -> str | None:
    """Validate an SVG ``<image href>`` and reject external URLs or paths outside ``workspace_dir``."""
    cleaned = str(href or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("data:"):
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
        return f"inline:{digest}"
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https", "ftp", "javascript", "data"):
        return None
    if cleaned.startswith("//"):
        return None
    raw_path = parsed.path if scheme == "file" else cleaned
    if not raw_path:
        return None
    if workspace_dir is not None:
        ws_root = workspace_dir.resolve()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (ws_root / candidate).resolve()
        else:
            candidate = candidate.resolve()
        try:
            rel = candidate.relative_to(ws_root)
        except ValueError:
            return None
        return rel.name
    # No workspace_dir: accept only safe relative paths without parent traversal.
    if raw_path.startswith("/") or ".." in Path(raw_path).parts:
        return None
    return Path(raw_path).name


def _transformed_bbox(
    m: _Matrix, x: float, y: float, w: float, h: float
) -> tuple[float, float, float, float]:
    corners = (
        _apply_matrix(m, x, y),
        _apply_matrix(m, x + w, y),
        _apply_matrix(m, x, y + h),
        _apply_matrix(m, x + w, y + h),
    )
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    return (
        round(min_x, 3),
        round(min_y, 3),
        round(max(0.0, max_x - min_x), 3),
        round(max(0.0, max_y - min_y), 3),
    )


def parse_svg(
    svg_text: str,
    *,
    workspace_dir: Path | None = None,
    app: str = "inkscape",
    version: str = "",
) -> dict[str, Any]:
    """Safely parse SVG XML (XXE disabled via ``defusedxml``) into ``alk.design-document.v1``."""
    root = DefusedET.fromstring(svg_text.encode("utf-8"))
    if _local_tag(root.tag) != "svg":
        raise ValueError(f"expected <svg> root element, got <{_local_tag(root.tag)}>")

    view_box = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    vb_nums = [float(n) for n in _NUMBER_RE.findall(view_box)] if view_box else []
    width = _parse_length(root.attrib.get("width"), 0.0)
    height = _parse_length(root.attrib.get("height"), 0.0)
    if width <= 0 and len(vb_nums) == 4:
        width = vb_nums[2]
    if height <= 0 and len(vb_nums) == 4:
        height = vb_nums[3]
    width = width if width > 0 else 1080.0
    height = height if height > 0 else 1080.0

    root_style = _parse_style(root.attrib.get("style"))
    background = (
        root_style.get("background")
        or root_style.get("background-color")
        or "#ffffff"
    )

    elements: list[dict[str, Any]] = []
    skipped_counts: dict[str, int] = {}
    elem_counter = 0

    _META_TAGS = frozenset(
        {
            "defs",
            "metadata",
            "namedview",
            "title",
            "desc",
            "style",
            "lineargradient",
            "radialgradient",
            "clippath",
            "mask",
            "pattern",
        }
    )

    def _walk(node: Any, parent_mat: _Matrix, parent_opacity: float) -> None:
        nonlocal elem_counter, background
        for child in list(node):
            tag = _local_tag(child.tag)
            if tag in _META_TAGS:
                continue
            style = _parse_style(child.attrib.get("style"))
            if style.get("display") == "none" or style.get("visibility") == "hidden":
                continue
            local_mat = _parse_transform(child.attrib.get("transform"))
            cur_mat = _matmul(parent_mat, local_mat)
            try:
                own_op = float(
                    style.get("opacity") or child.attrib.get("opacity") or 1.0
                )
            except ValueError:
                own_op = 1.0
            cur_opacity = round(max(0.0, min(1.0, parent_opacity * own_op)), 4)

            if tag in ("g", "svg", "a"):
                _walk(child, cur_mat, cur_opacity)
                continue

            elem_counter += 1
            elem_id = str(child.attrib.get("id") or f"e{elem_counter}")
            fill = style.get("fill") or child.attrib.get("fill") or ""
            stroke = style.get("stroke") or child.attrib.get("stroke") or ""
            angle = _matrix_angle_degrees(cur_mat)
            flip_x, flip_y = _matrix_flipped(cur_mat)

            if tag == "rect":
                rx = _parse_length(child.attrib.get("x"), 0.0)
                ry = _parse_length(child.attrib.get("y"), 0.0)
                rw = _parse_length(child.attrib.get("width"), 0.0)
                rh = _parse_length(child.attrib.get("height"), 0.0)
                bx, by, bw, bh = _transformed_bbox(cur_mat, rx, ry, rw, rh)
                if (
                    not elements
                    and abs(bx) < 1e-3
                    and abs(by) < 1e-3
                    and abs(bw - width) < 1.0
                    and abs(bh - height) < 1.0
                    and child.attrib.get("id") in ("background", "bg", "canvas-bg")
                    and fill
                ):
                    background = fill
                    continue
                elements.append(
                    {
                        "id": elem_id,
                        "kind": "shape",
                        "shape": "rect",
                        "x": bx,
                        "y": by,
                        "width": bw,
                        "height": bh,
                        "angle": angle,
                        "flip_x": flip_x,
                        "flip_y": flip_y,
                        "opacity": cur_opacity,
                        "fill": fill,
                        "stroke": stroke,
                        "asset_id": "",
                        "text": "",
                        "font_family": "",
                        "font_size": 0,
                    }
                )
            elif tag in ("circle", "ellipse"):
                cx = _parse_length(child.attrib.get("cx"), 0.0)
                cy = _parse_length(child.attrib.get("cy"), 0.0)
                if tag == "circle":
                    rad = _parse_length(child.attrib.get("r"), 0.0)
                    rx_r, ry_r = rad, rad
                else:
                    rx_r = _parse_length(child.attrib.get("rx"), 0.0)
                    ry_r = _parse_length(child.attrib.get("ry"), 0.0)
                bx, by, bw, bh = _transformed_bbox(
                    cur_mat, cx - rx_r, cy - ry_r, rx_r * 2.0, ry_r * 2.0
                )
                elements.append(
                    {
                        "id": elem_id,
                        "kind": "shape",
                        "shape": tag,
                        "x": bx,
                        "y": by,
                        "width": bw,
                        "height": bh,
                        "angle": angle,
                        "flip_x": flip_x,
                        "flip_y": flip_y,
                        "opacity": cur_opacity,
                        "fill": fill,
                        "stroke": stroke,
                        "asset_id": "",
                        "text": "",
                        "font_family": "",
                        "font_size": 0,
                    }
                )
            elif tag in ("polygon", "polyline", "line"):
                if tag == "line":
                    pts = [
                        (
                            _parse_length(child.attrib.get("x1"), 0.0),
                            _parse_length(child.attrib.get("y1"), 0.0),
                        ),
                        (
                            _parse_length(child.attrib.get("x2"), 0.0),
                            _parse_length(child.attrib.get("y2"), 0.0),
                        ),
                    ]
                else:
                    nums = [
                        float(n)
                        for n in _NUMBER_RE.findall(child.attrib.get("points") or "")
                    ]
                    pts = [
                        (nums[i], nums[i + 1])
                        for i in range(0, len(nums) - 1, 2)
                    ]
                if pts:
                    tpts = [_apply_matrix(cur_mat, px, py) for px, py in pts]
                    xs = [p[0] for p in tpts]
                    ys = [p[1] for p in tpts]
                    bx, by = round(min(xs), 3), round(min(ys), 3)
                    bw = round(max(0.0, max(xs) - min(xs)), 3)
                    bh = round(max(0.0, max(ys) - min(ys)), 3)
                else:
                    bx = by = bw = bh = 0.0
                elements.append(
                    {
                        "id": elem_id,
                        "kind": "shape",
                        "shape": tag,
                        "x": bx,
                        "y": by,
                        "width": bw,
                        "height": bh,
                        "angle": angle,
                        "flip_x": flip_x,
                        "flip_y": flip_y,
                        "opacity": cur_opacity,
                        "fill": fill,
                        "stroke": stroke,
                        "asset_id": "",
                        "text": "",
                        "font_family": "",
                        "font_size": 0,
                    }
                )
            elif tag == "text":
                tx = _parse_length(child.attrib.get("x"), 0.0)
                ty = _parse_length(child.attrib.get("y"), 0.0)
                font_size = _parse_length(
                    style.get("font-size") or child.attrib.get("font-size"), 24.0
                )
                font_family = (
                    style.get("font-family") or child.attrib.get("font-family") or ""
                ).strip(" '\"")
                lines: list[str] = []
                if child.text and child.text.strip():
                    lines.append(child.text.strip())
                for sub in child:
                    if _local_tag(sub.tag) == "tspan":
                        piece = "".join(sub.itertext()).strip()
                        if piece:
                            lines.append(piece)
                text_val = "\n".join(lines)
                est_w = max(
                    1.0,
                    max((len(line) for line in lines), default=0) * font_size * 0.6,
                )
                est_h = max(1.0, max(1, len(lines)) * font_size * 1.2)
                bx, by, bw, bh = _transformed_bbox(cur_mat, tx, ty, est_w, est_h)
                elements.append(
                    {
                        "id": elem_id,
                        "kind": "text",
                        "x": bx,
                        "y": by,
                        "width": bw,
                        "height": bh,
                        "angle": angle,
                        "flip_x": flip_x,
                        "flip_y": flip_y,
                        "opacity": cur_opacity,
                        "fill": fill,
                        "asset_id": "",
                        "text": text_val,
                        "font_family": font_family,
                        "font_size": round(font_size, 3),
                    }
                )
            elif tag == "image":
                href = (
                    child.attrib.get("href")
                    or child.attrib.get("{http://www.w3.org/1999/xlink}href")
                    or ""
                )
                asset_id = _safe_asset_id(href, workspace_dir)
                if asset_id is None:
                    skipped_counts["external_image"] = (
                        skipped_counts.get("external_image", 0) + 1
                    )
                    continue
                ix = _parse_length(child.attrib.get("x"), 0.0)
                iy = _parse_length(child.attrib.get("y"), 0.0)
                iw = _parse_length(child.attrib.get("width"), 0.0)
                ih = _parse_length(child.attrib.get("height"), 0.0)
                bx, by, bw, bh = _transformed_bbox(cur_mat, ix, iy, iw, ih)
                elements.append(
                    {
                        "id": elem_id,
                        "kind": "image",
                        "x": bx,
                        "y": by,
                        "width": bw,
                        "height": bh,
                        "angle": angle,
                        "flip_x": flip_x,
                        "flip_y": flip_y,
                        "opacity": cur_opacity,
                        "asset_id": asset_id,
                        "text": "",
                        "font_family": "",
                        "font_size": 0,
                    }
                )
            else:
                skipped_counts[tag] = skipped_counts.get(tag, 0) + 1

    _walk(root, _IDENTITY, 1.0)
    skipped = [
        {"tag": tag_name, "count": count}
        for tag_name, count in sorted(skipped_counts.items())
    ]
    return {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "source": {"kind": "svg_file", "app": app, "version": version},
        "width": round(width, 3),
        "height": round(height, 3),
        "background": background,
        "elements": elements,
        "skipped": skipped,
    }


def _empty_document(
    *,
    kind: str,
    app: str,
    version: str = "",
    width: float = 1080,
    height: float = 1080,
    background: str = "#ffffff",
) -> dict[str, Any]:
    return {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "source": {"kind": kind, "app": app, "version": version},
        "width": width,
        "height": height,
        "background": background,
        "elements": [],
        "skipped": [],
    }


def _normalize_document(
    raw: Mapping[str, Any],
    *,
    kind: str,
    app: str,
    version: str = "",
    default_width: float = 1080,
    default_height: float = 1080,
) -> dict[str, Any]:
    src = raw.get("source")
    source = (
        dict(src)
        if isinstance(src, Mapping)
        else {"kind": kind, "app": app, "version": version}
    )
    source.setdefault("kind", kind)
    source.setdefault("app", app)
    source.setdefault("version", version)
    elements = [
        dict(el) for el in (raw.get("elements") or ()) if isinstance(el, Mapping)
    ]
    skipped = [
        dict(sk) for sk in (raw.get("skipped") or ()) if isinstance(sk, Mapping)
    ]
    return {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "source": source,
        "width": raw.get("width", default_width),
        "height": raw.get("height", default_height),
        "background": str(raw.get("background") or "#ffffff"),
        "elements": elements,
        "skipped": skipped,
    }


def render_document_html(document: Mapping[str, Any]) -> str:
    """Build a self-contained offline HTML document visualizing ``alk.design-document.v1``."""
    width = int(float(document.get("width") or 1080))
    height = int(float(document.get("height") or 1080))
    bg = html_lib.escape(str(document.get("background") or "#ffffff"), quote=True)
    parts: list[str] = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        "<style>",
        f"html,body{{margin:0;padding:0;width:{width}px;height:{height}px;overflow:hidden;background:{bg};}}",
        f"#canvas{{position:relative;width:{width}px;height:{height}px;background:{bg};overflow:hidden;}}",
        ".el{position:absolute;box-sizing:border-box;transform-origin:center center;}",
        "</style></head><body><div id='canvas'>",
    ]
    for idx, el in enumerate(document.get("elements") or ()):
        if not isinstance(el, Mapping):
            continue
        kind = str(el.get("kind") or "shape")
        x = float(el.get("x") or 0)
        y = float(el.get("y") or 0)
        w = max(1.0, float(el.get("width") or 10))
        h = max(1.0, float(el.get("height") or 10))
        angle = float(el.get("angle") or 0)
        opacity = max(0.0, min(1.0, float(el.get("opacity", 1.0))))
        fill = html_lib.escape(str(el.get("fill") or "#64748b"), quote=True)
        eid = html_lib.escape(str(el.get("id") or f"e{idx}"), quote=True)
        transform = f"rotate({angle}deg)" if angle else "none"
        if kind == "text":
            font_size = max(6.0, float(el.get("font_size") or 24))
            font_family = html_lib.escape(
                str(el.get("font_family") or "sans-serif"), quote=True
            )
            text = html_lib.escape(str(el.get("text") or ""))
            parts.append(
                f"<div class='el' data-id='{eid}' style='left:{x}px;top:{y}px;width:{w}px;"
                f"height:{h}px;opacity:{opacity};transform:{transform};color:{fill};"
                f"font-size:{font_size}px;font-family:{font_family};white-space:pre-wrap;'>"
                f"{text}</div>"
            )
        elif kind == "image":
            asset = html_lib.escape(str(el.get("asset_id") or ""), quote=True)
            parts.append(
                f"<div class='el' data-id='{eid}' data-asset='{asset}' style='left:{x}px;top:{y}px;"
                f"width:{w}px;height:{h}px;opacity:{opacity};transform:{transform};"
                f"background:#cbd5e1;border:1px solid #94a3b8;'></div>"
            )
        else:
            radius = "50%" if str(el.get("shape") or "") in ("circle", "ellipse") else "0"
            parts.append(
                f"<div class='el' data-id='{eid}' style='left:{x}px;top:{y}px;width:{w}px;"
                f"height:{h}px;opacity:{opacity};transform:{transform};background:{fill};"
                f"border-radius:{radius};'></div>"
            )
    parts.append("</div></body></html>")
    return "".join(parts)


def _write_artifact(
    output: Path,
    rel_path: str,
    data: bytes,
    *,
    role: Literal["document", "native", "render", "final_screen"],
    media_type: str,
) -> ArtifactFile:
    target = output / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return ArtifactFile(
        role=role,
        path=rel_path,
        media_type=media_type,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
    )


def _wait_pending_zero(browser: Any, timeout_seconds: float) -> bool:
    """Poll ``document.documentElement.getAttribute('data-pending')`` until ``"0"`` (or absent).

    Returns ``False`` (unsettled/problem) if evaluating the browser attribute raises an error.
    """
    eval_fn = getattr(browser, "evaluate_isolated", None)
    if not callable(eval_fn):
        return True
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    expr = "document.documentElement ? document.documentElement.getAttribute('data-pending') : null"
    while True:
        try:
            val = eval_fn(expr)
        except Exception:  # noqa: BLE001
            return False
        if val is None or str(val).strip() in ("", "0", "false"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def capture_document(
    spec: Mapping[str, Any],
    *,
    world: Any,
    browser: Any,
    desktop: Any,
    output: Path,
    render_fn: Callable[..., Any] | None = None,
) -> SurfaceArtifacts:
    """Capture the terminal design document and artifacts for grading.

    Supports ``kind="world_table"`` (polls ``data-pending="0"`` up to 2s, then reads
    the row from ``world.state()``) and ``kind="svg_file"`` (checks desktop app crash vs
    clean exit, saves if running, parses SVG with ``defusedxml``). Enforces 256 KiB
    document and 5 MiB PNG size caps; any infrastructure/parse/cap violation sets
    ``SurfaceArtifacts.problem`` so the trial becomes ``UNMEASURED``.
    """
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    files: list[ArtifactFile] = []

    # 1. Capture final_screen.png when a surface is attached.
    final_png = b""
    try:
        if desktop is not None and callable(getattr(desktop, "screenshot", None)):
            final_png = bytes(desktop.screenshot() or b"")
        elif browser is not None and callable(getattr(browser, "screenshot", None)):
            final_png = bytes(browser.screenshot() or b"")
    except Exception:  # noqa: BLE001
        final_png = b""
    if final_png:
        if len(final_png) > MAX_PNG_BYTES:
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"final screenshot exceeds {MAX_PNG_BYTES} byte cap ({len(final_png)} bytes)",
            )
        files.append(
            _write_artifact(
                output,
                "final_screen.png",
                final_png,
                role="final_screen",
                media_type="image/png",
            )
        )

    kind = str(spec.get("kind") or spec.get("source") or "world_table").strip().lower()
    app = str(spec.get("app") or ("inkscape" if kind == "svg_file" else "designworld"))
    version = str(spec.get("version") or "")
    default_width = spec.get("width", 1080)
    default_height = spec.get("height", 1080)
    document: dict[str, Any] | None = None

    if kind == "world_table":
        timeout_s = float(
            spec.get("pending_timeout_seconds", DEFAULT_PENDING_TIMEOUT_SECONDS)
        )
        if browser is not None and not _wait_pending_zero(browser, timeout_s):
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"design save still pending after {timeout_s:g}s",
            )
        if world is None or not callable(getattr(world, "state", None)):
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem="world state unavailable for document capture",
            )
        try:
            state = world.state()
        except Exception as exc:  # noqa: BLE001
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"world state read failed: {type(exc).__name__}: {exc}",
            )
        if not isinstance(state, Mapping):
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem="world state is not a mapping",
            )
        table_name = str(spec.get("table") or "design_documents")
        raw_rows = state.get(table_name)
        rows = [r for r in (raw_rows or ()) if isinstance(r, Mapping)]
        where = spec.get("where")
        if isinstance(where, Mapping) and where:
            matched = [
                r
                for r in rows
                if all(str(r.get(k)) == str(v) for k, v in where.items())
            ]
        elif spec.get("task_id") is not None:
            tid = str(spec["task_id"])
            matched = [r for r in rows if str(r.get("task_id")) == tid]
        else:
            matched = rows

        if not matched:
            document = _empty_document(
                kind="world_table",
                app=app,
                version=version,
                width=default_width,
                height=default_height,
            )
        else:
            row = matched[-1]
            col = str(spec.get("column") or "document_json")
            raw_val = row.get(col) if col in row else row.get("document")
            if raw_val is None or raw_val == "":
                document = _empty_document(
                    kind="world_table",
                    app=app,
                    version=version,
                    width=default_width,
                    height=default_height,
                )
            else:
                if isinstance(raw_val, (bytes, bytearray)):
                    raw_bytes = bytes(raw_val)
                    if len(raw_bytes) > MAX_DOCUMENT_BYTES:
                        return SurfaceArtifacts(
                            document=None,
                            files=tuple(files),
                            root=output,
                            problem=f"stored document exceeds {MAX_DOCUMENT_BYTES} byte cap",
                        )
                    try:
                        parsed = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        return SurfaceArtifacts(
                            document=None,
                            files=tuple(files),
                            root=output,
                            problem=f"stored document JSON invalid: {exc}",
                        )
                elif isinstance(raw_val, str):
                    if len(raw_val.encode("utf-8")) > MAX_DOCUMENT_BYTES:
                        return SurfaceArtifacts(
                            document=None,
                            files=tuple(files),
                            root=output,
                            problem=f"stored document exceeds {MAX_DOCUMENT_BYTES} byte cap",
                        )
                    try:
                        parsed = json.loads(raw_val)
                    except ValueError as exc:
                        return SurfaceArtifacts(
                            document=None,
                            files=tuple(files),
                            root=output,
                            problem=f"stored document JSON invalid: {exc}",
                        )
                elif isinstance(raw_val, Mapping):
                    parsed = dict(raw_val)
                else:
                    return SurfaceArtifacts(
                        document=None,
                        files=tuple(files),
                        root=output,
                        problem=f"unsupported document column type {type(raw_val).__name__}",
                    )
                if not isinstance(parsed, Mapping):
                    return SurfaceArtifacts(
                        document=None,
                        files=tuple(files),
                        root=output,
                        problem="stored document JSON must be an object",
                    )
                document = _normalize_document(
                    parsed,
                    kind="world_table",
                    app=app,
                    version=version,
                    default_width=default_width,
                    default_height=default_height,
                )

    elif kind == "svg_file":
        # Check whether the desktop application crashed by signal (our fault -> unmeasured)
        # vs exited cleanly (agent quit -> still measured on last saved or empty doc).
        exit_status = None
        if desktop is not None and callable(getattr(desktop, "app_exit_status", None)):
            try:
                exit_status = desktop.app_exit_status()
            except Exception:  # noqa: BLE001
                exit_status = None
        if isinstance(exit_status, int) and exit_status < 0:
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"desktop application {app!r} crashed with signal {-exit_status}",
            )
        if isinstance(exit_status, int) and exit_status > 0:
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"desktop application {app!r} exited unexpectedly with code {exit_status}",
            )
        if isinstance(exit_status, int) and exit_status == 0 and bool(
            getattr(desktop, "app_exited_early", False)
        ):
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"desktop application {app!r} exited early with code 0",
            )

        workspace_dir = getattr(desktop, "workspace_dir", None)
        if workspace_dir is None and spec.get("workspace_dir"):
            workspace_dir = Path(str(spec["workspace_dir"]))
        if workspace_dir is None:
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem="workspace directory unavailable for svg_file capture",
            )
        ws_root = Path(workspace_dir).resolve()
        rel_svg = str(spec.get("path") or "design.svg").strip()
        svg_path = (ws_root / rel_svg).resolve()
        try:
            svg_path.relative_to(ws_root)
        except ValueError:
            return SurfaceArtifacts(
                document=None,
                files=tuple(files),
                root=output,
                problem=f"svg_file path {rel_svg!r} escapes workspace",
            )

        # If the desktop app is still running, trigger Escape + Ctrl+S and wait up to 2.0s for save.
        if (
            exit_status is None
            and desktop is not None
            and callable(getattr(desktop, "execute_action", None))
            and spec.get("trigger_save", True)
        ):
            before_stat = svg_path.stat() if svg_path.is_file() else None
            before_mtime_ns = before_stat.st_mtime_ns if before_stat is not None else None
            before_size = before_stat.st_size if before_stat is not None else None
            try:
                desktop.execute_action({"action": "key", "key": "Escape"})
                desktop.execute_action({"action": "key", "key": "Ctrl+s"})
            except Exception as exc:  # noqa: BLE001
                return SurfaceArtifacts(
                    document=None,
                    files=tuple(files),
                    root=output,
                    problem=f"svg save trigger failed: {type(exc).__name__}: {exc}",
                )
            wait_s = float(spec.get("save_wait_seconds", DEFAULT_PENDING_TIMEOUT_SECONDS))
            deadline = time.monotonic() + max(0.0, wait_s)
            settled = False
            while True:
                if svg_path.is_file():
                    cur_stat = svg_path.stat()
                    if (
                        before_mtime_ns is None
                        or cur_stat.st_mtime_ns != before_mtime_ns
                        or cur_stat.st_size != before_size
                    ):
                        settled = True
                        break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            if not settled:
                return SurfaceArtifacts(
                    document=None,
                    files=tuple(files),
                    root=output,
                    problem=f"svg save did not settle after {wait_s:g}s",
                )

        if not svg_path.is_file():
            # Agent deleted the file or never saved -> measured as empty document.
            document = _empty_document(
                kind="svg_file",
                app=app,
                version=version,
                width=default_width,
                height=default_height,
            )
        else:
            raw_svg_bytes = svg_path.read_bytes()
            if len(raw_svg_bytes) > MAX_DOCUMENT_BYTES:
                return SurfaceArtifacts(
                    document=None,
                    files=tuple(files),
                    root=output,
                    problem=f"native SVG exceeds {MAX_DOCUMENT_BYTES} byte cap ({len(raw_svg_bytes)} bytes)",
                )
            files.append(
                _write_artifact(
                    output,
                    svg_path.name,
                    raw_svg_bytes,
                    role="native",
                    media_type="image/svg+xml",
                )
            )
            try:
                svg_text = raw_svg_bytes.decode("utf-8")
                document = parse_svg(
                    svg_text, workspace_dir=ws_root, app=app, version=version
                )
            except Exception as exc:  # noqa: BLE001
                return SurfaceArtifacts(
                    document=None,
                    files=tuple(files),
                    root=output,
                    problem=f"SVG parse failed: {type(exc).__name__}: {exc}",
                )
            # R2-P2-D1: if desktop app exited with code 0 leaving only an untouched blank
            # canvas (0 elements, no skipped primitives), treat as early-exit ungraded
            # rather than grading a blank design.svg as 0.0.
            if (
                isinstance(exit_status, int)
                and exit_status == 0
                and not document.get("elements")
                and not document.get("skipped")
            ):
                return SurfaceArtifacts(
                    document=None,
                    files=tuple(files),
                    root=output,
                    problem=(
                        f"desktop application {app!r} exited with code 0 leaving blank document"
                    ),
                )
    else:
        return SurfaceArtifacts(
            document=None,
            files=tuple(files),
            root=output,
            problem=f"unsupported document capture kind {kind!r}",
        )

    assert document is not None
    doc_bytes = json.dumps(document, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(doc_bytes) > MAX_DOCUMENT_BYTES:
        return SurfaceArtifacts(
            document=None,
            files=tuple(files),
            root=output,
            problem=f"document JSON exceeds {MAX_DOCUMENT_BYTES} byte cap ({len(doc_bytes)} bytes)",
        )
    files.append(
        _write_artifact(
            output,
            "document.json",
            doc_bytes,
            role="document",
            media_type="application/json",
        )
    )

    should_render = render_fn is not None or bool(spec.get("render", False))
    if should_render:
        renderer = render_fn
        if renderer is None:
            from .page_render import render_page

            renderer = render_page
        try:
            rendered = renderer(
                render_document_html(document),
                width=int(float(document.get("width") or 1080)),
                height=int(float(document.get("height") or 1080)),
            )
        except Exception as exc:  # noqa: BLE001
            return SurfaceArtifacts(
                document=document,
                files=tuple(files),
                root=output,
                problem=f"page render raised: {type(exc).__name__}: {exc}",
            )
        if getattr(rendered, "unavailable", False):
            return SurfaceArtifacts(
                document=document,
                files=tuple(files),
                root=output,
                problem="page renderer unavailable",
            )
        render_png = bytes(getattr(rendered, "png", b"") or b"")
        if render_png:
            if len(render_png) > MAX_PNG_BYTES:
                return SurfaceArtifacts(
                    document=document,
                    files=tuple(files),
                    root=output,
                    problem=f"render PNG exceeds {MAX_PNG_BYTES} byte cap ({len(render_png)} bytes)",
                )
            files.append(
                _write_artifact(
                    output,
                    "render.png",
                    render_png,
                    role="render",
                    media_type="image/png",
                )
            )

    return SurfaceArtifacts(
        document=document,
        files=tuple(files),
        root=output,
        problem="",
    )
