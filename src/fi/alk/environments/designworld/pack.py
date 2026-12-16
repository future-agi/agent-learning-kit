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
    "slides",
    "powerpoint",
    "sketch",
    "illustrator",
)
THEMES: tuple[str, ...] = ("light", "dark")
DEFAULT_LINE_HEIGHT = 1.2
_FIXTURES_DIR = Path(__file__).parent / "fixtures"
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")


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
                "x": float(op.get("x", 0)),
                "y": float(op.get("y", 0)),
                "width": max(1.0, float(op.get("width", 120))),
                "height": max(1.0, float(op.get("height", 80))),
                "angle": float(op.get("angle", 0)),
                "opacity": 1.0
                if op.get("opacity") is None
                else max(0.0, min(1.0, float(op["opacity"]))),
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
        font_size = max(6.0, float(op.get("font_size", 32)))
        font_family = str(op.get("font_family") or "sans-serif")
        est_w, est_h = estimate_text_box(
            text_val,
            font_size,
            line_height=float(op.get("line_height", DEFAULT_LINE_HEIGHT)),
        )
        elements.append(
            {
                "id": eid,
                "kind": "text",
                "x": float(op.get("x", 0)),
                "y": float(op.get("y", 0)),
                "width": max(1.0, float(op["width"]))
                if op.get("width") is not None
                else est_w,
                "height": max(1.0, float(op["height"]))
                if op.get("height") is not None
                else est_h,
                "angle": float(op.get("angle", 0)),
                "opacity": 1.0
                if op.get("opacity") is None
                else max(0.0, min(1.0, float(op["opacity"]))),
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
                "x": float(op.get("x", 0)),
                "y": float(op.get("y", 0)),
                "width": max(1.0, float(op.get("width", 200))),
                "height": max(1.0, float(op.get("height", 200))),
                "angle": float(op.get("angle", 0)),
                "opacity": 1.0
                if op.get("opacity") is None
                else max(0.0, min(1.0, float(op["opacity"]))),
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
                elements[idx]["x"] = float(elements[idx].get("x", 0)) + float(
                    op.get("dx", 0)
                )
                elements[idx]["y"] = float(elements[idx].get("y", 0)) + float(
                    op.get("dy", 0)
                )
            else:
                if op.get("x") is not None:
                    elements[idx]["x"] = float(op["x"])
                if op.get("y") is not None:
                    elements[idx]["y"] = float(op["y"])
        return nxt

    if kind == "resize":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            if op.get("width") is not None:
                elements[idx]["width"] = max(1.0, float(op["width"]))
            if op.get("height") is not None:
                elements[idx]["height"] = max(1.0, float(op["height"]))
        return nxt

    if kind == "rotate":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            elements[idx]["angle"] = float(op.get("angle", 0))
        return nxt

    if kind == "set_opacity":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            elements[idx]["opacity"] = max(0.0, min(1.0, float(op.get("opacity", 1.0))))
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
                el["font_size"] = max(6.0, float(op["font_size"]))
            if op.get("font_family") is not None:
                el["font_family"] = str(op["font_family"])
            if op.get("auto_box", True) is not False and el.get("kind") == "text":
                est_w, est_h = estimate_text_box(
                    str(el.get("text") or ""),
                    float(el.get("font_size") or 24),
                    line_height=float(op.get("line_height", DEFAULT_LINE_HEIGHT)),
                )
                el["width"] = est_w
                el["height"] = est_h
        return nxt

    if kind == "reorder":
        idx = _find_index(elements, op.get("id"))
        if idx >= 0:
            target = max(0, min(len(elements) - 1, int(op.get("index", idx))))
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
    """Load the 3 original Apache-2.0 synthetic fixtures shipped with ALK."""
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
