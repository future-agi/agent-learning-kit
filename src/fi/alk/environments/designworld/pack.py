"""DesignWorld document model, 12-operation reducer, step budget, and pack/fixture reader."""

from __future__ import annotations

import copy
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

DESIGN_DOCUMENT_SCHEMA = "alk.design-document.v1"
SKINS: tuple[str, ...] = (
    "figma",
    "canva",
    "photoshop",
    "powerpoint",
    "slides",
    "inkscape",
)
SKIN_LABELS: dict[str, str] = {
    "figma": "Studio layout",
    "canva": "Template layout",
    "photoshop": "Pixel layout",
    "powerpoint": "Deck layout",
    "slides": "Web deck layout",
    "inkscape": "Vector layout",
}
SKIN_BEHAVIOR_FLAGS: dict[str, dict[str, Any]] = {
    "figma": {
        "frameLabel": "Frame 1",
        "fitPadding": 56,
        "rotateHandle": False,
        "alwaysShowSize": True,
        "floatingToolbar": False,
        "fill": "#d9d9d9",
    },
    "canva": {
        "frameLabel": "",
        "fitPadding": 48,
        "rotateHandle": True,
        "alwaysShowSize": False,
        "floatingToolbar": True,
        "fill": "#c1c1c1",
    },
    "photoshop": {
        "frameLabel": "",
        "fitPadding": 36,
        "rotateHandle": False,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#5b8def",
    },
    "slides": {
        "frameLabel": "",
        "fitPadding": 32,
        "rotateHandle": True,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#9aa0a6",
    },
    "powerpoint": {
        "frameLabel": "",
        "fitPadding": 32,
        "rotateHandle": True,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#4472c4",
    },
    "inkscape": {
        "frameLabel": "",
        "fitPadding": 40,
        "rotateHandle": False,
        "alwaysShowSize": False,
        "floatingToolbar": False,
        "fill": "#c3c3c3",
    },
}
THEMES: tuple[str, ...] = ("light", "dark")
LAYOUT_MODES: tuple[str, ...] = ("default", "swap")
FILE_DIALOG_OS: tuple[str, ...] = ("mac", "windows", "linux")
OFL_FONT_FAMILIES: tuple[str, ...] = (
    "Inter",
    "Source Serif 4",
    "JetBrains Mono",
    "Noto Sans",
)
OFL_FONTS_RUNTIME_DIR = "/opt/designworld-fonts"
DEFAULT_LINE_HEIGHT = 1.2
_FIXTURES_DIR = Path(__file__).parent / "fixtures"
_FONTS_MANIFEST_PATH = Path(__file__).parent / "fonts.json"
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")


def load_font_manifest() -> dict[str, Any]:
    """Load the OFL-1.1 runtime font manifest (zero bundled font binaries)."""
    raw = json.loads(_FONTS_MANIFEST_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError("DesignWorld fonts.json must be a JSON object")
    return raw


@dataclass(frozen=True)
class DesignTaskSpec:
    """One design task parsed from either built-in synthetic fixtures or an external pack."""

    task_id: str
    title: str
    split: str
    assets: tuple[dict[str, Any], ...]
    document: dict[str, Any]
    target_png_path: Path | None = None
    estimated_bytes: int = 0


def _next_element_id(elements: Sequence[Mapping[str, Any]], explicit_id: str | None) -> str:
    if explicit_id and isinstance(explicit_id, str):
        return explicit_id
    max_num = 0
    for el in elements:
        m = re.fullmatch(r"e(\d+)", str(el.get("id") or ""))
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"e{max_num + 1}"


def _find_index(elements: Sequence[Mapping[str, Any]], elem_id: Any) -> int:
    for idx, el in enumerate(elements):
        if el.get("id") == elem_id:
            return idx
    return -1


def estimate_text_box(
    text: str,
    font_size: float,
    *,
    line_height: float = DEFAULT_LINE_HEIGHT,
) -> tuple[float, float]:
    """Deterministic text bounding box matching ``store.js`` fallback."""
    lh = line_height if line_height > 0 else DEFAULT_LINE_HEIGHT
    size = max(6.0, float(font_size or 24.0))
    lines = str(text or "").split("\n")
    max_w = max((len(line) * size * 0.6 for line in lines), default=0.0)
    return (
        max(1.0, round(max_w, 2)),
        max(1.0, round(len(lines) * size * lh, 2)),
    )


def _finite_num(value: Any, fallback: float, field: str) -> float:
    if value is None:
        return float(fallback)
    if isinstance(value, bool):
        raise ValueError(f"Invalid non-finite number for {field}")
    if isinstance(value, str) and not value.strip():
        raise ValueError(f"Invalid non-finite number for {field}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid non-finite number for {field}") from exc
    if not math.isfinite(num):
        raise ValueError(f"Invalid non-finite number for {field}")
    return num


def apply_op(doc: Mapping[str, Any], op: Mapping[str, Any]) -> dict[str, Any]:
    """Pure Python 12-operation reducer matching ``site/store.js``."""
    nxt: dict[str, Any] = copy.deepcopy(dict(doc))
    elements: list[dict[str, Any]] = list(nxt.get("elements") or [])
    nxt["elements"] = elements
    kind = str(op.get("op") or "")

    if kind == "add_shape":
        eid = _next_element_id(elements, op.get("id"))
        elements.append(
            {
                "id": eid,
                "kind": "shape",
                "shape": str(op.get("shape") or "rect"),
                "x": _finite_num(op.get("x"), 0.0, "x"),
                "y": _finite_num(op.get("y"), 0.0, "y"),
                "width": max(1.0, _finite_num(op.get("width"), 120.0, "width")),
                "height": max(1.0, _finite_num(op.get("height"), 80.0, "height")),
                "angle": _finite_num(op.get("angle"), 0.0, "angle"),
                "opacity": max(0.0, min(1.0, _finite_num(op.get("opacity"), 1.0, "opacity"))),
                "fill": str(op.get("fill") or "#3b82f6"),
                "asset_id": "",
                "text": "",
                "font_family": "",
                "font_size": 0,
            }
        )
        return nxt

    if kind == "add_text":
        eid = _next_element_id(elements, op.get("id"))
        text_val = str(op.get("text") or "")
        font_size = max(6.0, _finite_num(op.get("font_size"), 32.0, "font_size"))
        font_family = str(op.get("font_family") or "sans-serif")
        lh = _finite_num(op.get("line_height"), DEFAULT_LINE_HEIGHT, "line_height")
        est_w, est_h = estimate_text_box(
            text_val,
            font_size,
            line_height=lh if lh > 0 else DEFAULT_LINE_HEIGHT,
        )
        elements.append(
            {
                "id": eid,
                "kind": "text",
                "x": _finite_num(op.get("x"), 0.0, "x"),
                "y": _finite_num(op.get("y"), 0.0, "y"),
                "width": max(1.0, _finite_num(op.get("width"), est_w, "width"))
                if op.get("width") is not None
                else est_w,
                "height": max(1.0, _finite_num(op.get("height"), est_h, "height"))
                if op.get("height") is not None
                else est_h,
                "angle": _finite_num(op.get("angle"), 0.0, "angle"),
                "opacity": max(0.0, min(1.0, _finite_num(op.get("opacity"), 1.0, "opacity"))),
                "fill": str(op.get("fill") or "#0f172a"),
                "asset_id": "",
                "text": text_val,
                "font_family": font_family,
                "font_size": font_size,
            }
        )
        return nxt

    if kind == "add_image":
        eid = _next_element_id(elements, op.get("id"))
        elements.append(
            {
                "id": eid,
                "kind": "image",
                "x": _finite_num(op.get("x"), 0.0, "x"),
                "y": _finite_num(op.get("y"), 0.0, "y"),
                "width": max(1.0, _finite_num(op.get("width"), 200.0, "width")),
                "height": max(1.0, _finite_num(op.get("height"), 200.0, "height")),
                "angle": _finite_num(op.get("angle"), 0.0, "angle"),
                "opacity": max(0.0, min(1.0, _finite_num(op.get("opacity"), 1.0, "opacity"))),
                "fill": "",
                "asset_id": str(op.get("asset_id") or ""),
                "text": "",
                "font_family": "",
                "font_size": 0,
            }
        )
        return nxt

    if kind == "move":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            if op.get("dx") is not None or op.get("dy") is not None:
                elements[idx]["x"] = _finite_num(elements[idx].get("x"), 0.0, "x") + _finite_num(
                    op.get("dx"), 0.0, "dx"
                )
                elements[idx]["y"] = _finite_num(elements[idx].get("y"), 0.0, "y") + _finite_num(
                    op.get("dy"), 0.0, "dy"
                )
            else:
                if op.get("x") is not None:
                    elements[idx]["x"] = _finite_num(op.get("x"), 0.0, "x")
                if op.get("y") is not None:
                    elements[idx]["y"] = _finite_num(op.get("y"), 0.0, "y")
        return nxt

    if kind == "resize":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            if op.get("width") is not None:
                elements[idx]["width"] = max(1.0, _finite_num(op.get("width"), 1.0, "width"))
            if op.get("height") is not None:
                elements[idx]["height"] = max(1.0, _finite_num(op.get("height"), 1.0, "height"))
        return nxt

    if kind == "rotate":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            elements[idx]["angle"] = _finite_num(op.get("angle"), 0.0, "angle")
        return nxt

    if kind == "set_opacity":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            elements[idx]["opacity"] = max(
                0.0, min(1.0, _finite_num(op.get("opacity"), 1.0, "opacity"))
            )
        return nxt

    if kind == "set_fill":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            elements[idx]["fill"] = str(op.get("fill") or "")
        return nxt

    if kind == "set_text":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            el = elements[idx]
            if op.get("text") is not None:
                el["text"] = str(op["text"])
            if op.get("font_size") is not None:
                el["font_size"] = max(6.0, _finite_num(op.get("font_size"), 24.0, "font_size"))
            if op.get("font_family") is not None:
                el["font_family"] = str(op["font_family"])
            if op.get("auto_box", True) is not False and el.get("kind") == "text":
                lh = _finite_num(op.get("line_height"), DEFAULT_LINE_HEIGHT, "line_height")
                est_w, est_h = estimate_text_box(
                    str(el.get("text") or ""),
                    _finite_num(el.get("font_size"), 24.0, "font_size"),
                    line_height=lh if lh > 0 else DEFAULT_LINE_HEIGHT,
                )
                el["width"] = est_w
                el["height"] = est_h
        return nxt

    if kind == "reorder":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            raw_idx = int(math.trunc(_finite_num(op.get("index"), float(idx), "index")))
            target = max(0, min(len(elements) - 1, raw_idx))
            item = elements.pop(idx)
            elements.insert(target, item)
        return nxt

    if kind == "delete":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            elements.pop(idx)
        return nxt

    if kind == "set_background":
        nxt["background"] = str(op.get("background") or "#ffffff")
        return nxt

    return nxt


def compute_step_budget(
    document: Mapping[str, Any],
    *,
    buffer: float = 1.5,
    minimum: int = 72,
    maximum: int = 1000,
) -> int:
    """Compute per-task CUA step budget from document complexity with the upstream 1.5x buffer.

    Every element contributes placement + styling actions (text adds typing/font steps,
    non-zero rotation/opacity adds adjustment steps), scaled by ``buffer`` and bounded
    within ``[minimum, maximum]`` (matching DesignWorld's 72-action floor).
    """
    elements = [
        el for el in (document.get("elements") or ()) if isinstance(el, Mapping)
    ]
    base_actions = 6  # canvas setup + background + save verification
    for el in elements:
        kind = str(el.get("kind") or "shape")
        if kind == "text":
            base_actions += 14
        elif kind == "image":
            base_actions += 10
        else:
            base_actions += 9
        if float(el.get("angle") or 0) != 0.0:
            base_actions += 3
        if float(el.get("opacity", 1.0)) < 0.999:
            base_actions += 2
    buffered = math.ceil(base_actions * float(buffer))
    return max(int(minimum), min(int(maximum), buffered))


def _hex_to_rgb(color: str, default: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int]:
    cleaned = str(color or "").strip()
    match = _HEX_COLOR_RE.fullmatch(cleaned)
    if not match:
        return default
    hex_str = match.group(1)
    if len(hex_str) == 3:
        hex_str = "".join(ch * 2 for ch in hex_str)
    return (int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16))


def render_synthetic_target_png(
    document: Mapping[str, Any], *, max_dim: int = 640
) -> bytes:
    """Render a deterministic synthetic preview PNG of a fixture document using Pillow."""
    doc_w = max(1, int(float(document.get("width") or 1080)))
    doc_h = max(1, int(float(document.get("height") or 1080)))
    scale = min(1.0, float(max_dim) / float(max(doc_w, doc_h)))
    img_w = max(1, round(doc_w * scale))
    img_h = max(1, round(doc_h * scale))
    bg = _hex_to_rgb(str(document.get("background") or "#ffffff"))
    img = Image.new("RGB", (img_w, img_h), bg)
    draw = ImageDraw.Draw(img)

    for el in document.get("elements") or ():
        if not isinstance(el, Mapping):
            continue
        x0 = round(float(el.get("x") or 0) * scale)
        y0 = round(float(el.get("y") or 0) * scale)
        x1 = x0 + max(1, round(float(el.get("width") or 10) * scale))
        y1 = y0 + max(1, round(float(el.get("height") or 10) * scale))
        kind = str(el.get("kind") or "shape")
        if kind == "shape":
            fill = _hex_to_rgb(str(el.get("fill") or "#3b82f6"), (59, 130, 246))
            if str(el.get("shape") or "") in ("circle", "ellipse"):
                draw.ellipse([x0, y0, x1, y1], fill=fill)
            else:
                draw.rectangle([x0, y0, x1, y1], fill=fill)
        elif kind == "image":
            draw.rectangle([x0, y0, x1, y1], fill=(203, 213, 225), outline=(100, 116, 139))
        elif kind == "text":
            fill = _hex_to_rgb(str(el.get("fill") or "#0f172a"), (15, 23, 42))
            draw.text((x0, y0), str(el.get("text") or ""), fill=fill)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _parse_task_json(path: Path) -> DesignTaskSpec:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"{path}: expected JSON object")
    task_id = str(raw.get("task_id") or path.stem).strip()
    title = str(raw.get("title") or task_id).strip()
    split = str(raw.get("split") or "train").strip().lower()
    if split == "rl":
        split = "train"
    doc = raw.get("document")
    if not isinstance(doc, Mapping):
        raise TypeError(f"{path}: missing document object")
    assets = tuple(
        dict(a) if isinstance(a, Mapping) else {"id": str(a)}
        for a in (raw.get("assets") or ())
    )
    target_path: Path | None = None
    if isinstance(raw.get("target_png"), str) and raw["target_png"].strip():
        cand = (path.parent / raw["target_png"].strip()).resolve()
        if cand.is_file():
            target_path = cand
    est_bytes = path.stat().st_size + (target_path.stat().st_size if target_path else 0)
    return DesignTaskSpec(
        task_id=task_id,
        title=title,
        split=split,
        assets=assets,
        document=dict(doc),
        target_png_path=target_path,
        estimated_bytes=est_bytes,
    )


def load_builtin_fixtures() -> list[DesignTaskSpec]:
    """Load the 12 original Apache-2.0 DesignWorld templates shipped with ALK (9 train / 3 test)."""
    if not _FIXTURES_DIR.is_dir():
        return []
    return [_parse_task_json(p) for p in sorted(_FIXTURES_DIR.glob("*.json"))]


def load_design_pack(
    pack_dir: str | Path, *, split: str | None = None
) -> list[DesignTaskSpec]:
    """Read a privately pulled DesignWorld pack and validate split disjointness."""
    root = Path(pack_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"DesignWorld pack directory not found: {root}")
    tasks = [_parse_task_json(p) for p in sorted(root.rglob("*.json")) if p.name != "manifest.json"]
    train_ids = {t.task_id for t in tasks if t.split == "train"}
    test_ids = {t.task_id for t in tasks if t.split == "test"}
    overlap = sorted(train_ids & test_ids)
    if overlap:
        raise ValueError(
            f"DesignWorld pack split leak: tasks present in both train and test: {overlap[:5]}"
        )
    if split is not None:
        norm = "train" if split.strip().lower() == "rl" else split.strip().lower()
        tasks = [t for t in tasks if t.split == norm]
    return tasks
