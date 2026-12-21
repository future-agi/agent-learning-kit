"""DesignWorld document verifier (`alk.design-document.v1`) with exact matching and visual SSIM.

Ported from FineEnvs ``10-design-world/envs/designgym/core/score.py``, ``colors.py``,
and ``doc.py`` (Apache-2.0) with three deliberate engineering adaptations:

1. **No scipy dependency.** Upstream uses ``scipy.optimize.linear_sum_assignment`` and
   ``scipy.ndimage.gaussian_filter``. This module implements an exact shortest-augmenting-path
   Kuhn-Munkres maximum-weight bipartite matcher (``_match``) in pure Python and separable 1D
   Gaussian convolution in pure NumPy (symmetric boundary padding, matching SciPy's ``reflect``
   mode to floating-point precision).
2. **Pillow + NumPy only for renders.** No Skia or headless browser is required at grading time;
   when sealed PNG renders are present in ``SurfaceArtifacts`` they are digest-verified and
   decoded via Pillow, and when absent (unless ``require_render=True``) both attempt and
   reference are rendered through the same deterministic 256 px Pillow renderer so the visual
   term remains calibrated.
3. **Fail-closed on integrity/reference errors; measure agent faults as 0.0.** Missing/corrupt
   sealed artifacts, SHA-256 or size mismatch, tampered in-memory vs sealed JSON, path traversal,
   unreadable required renders, or invalid reference/spec configuration return
   ``DocumentVerdict(measured=False, passed=False, score=None, ...)``. Schema/value faults inside
   the agent's own sealed document (bad color string, unknown ``kind``, non-finite or out-of-range
   coordinates, invalid element structure, or exceeding ``max_elements``) return
   ``DocumentVerdict(measured=True, passed=False, score=0.0, reason="agent_document_invalid", ...)``
   so an agent cannot turn its own failures into unmeasured/dropped samples.
   Additionally, native vector shape-to-shape pairs (used by ALK's Apache-2.0 fixtures) score on
   shape family + Lab fill similarity while cross-kind shape/image pairs preserve upstream's
   ``0.2`` penalty.

Locked reward-version default (OQ-P2-7): ``reward_version`` defaults to ``"v1"`` for Phase 1
episode comparability; ``"v3"`` (coarse-to-fine geometry, 3x text weight, multiplicative
typography, and ``structure / 0.3`` gate) is selectable per release via
``spec["reward_version"]`` or ``reference["reward_version"]``.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from ..surface_artifacts import MAX_DOCUMENT_BYTES, MAX_PNG_BYTES

# ------------------------------------------------------------------ constants

DEFAULT_REWARD_VERSION = "v1"
SUPPORTED_REWARD_VERSIONS = frozenset({"v1", "v2", "v3"})
DEFAULT_PASS_THRESHOLD = 0.80
MAX_ELEMENTS = 2000
MAX_CANVAS_DIM = 10000.0
MAX_ELEMENT_COORD = 1_000_000.0
MAX_LINE_HEIGHT = 1000.0


@dataclass(frozen=True)
class ScoreConfig:
    mode: str
    pos_sigma: float
    size_sigma: float
    pixel_size: int
    w_structure: float
    w_visual: float
    w_coverage: float
    w_order: float
    w_background: float
    # (pyramid level, term, weight); level 0 is the 256 px render, each level
    # halves it by area averaging, so level 3 is 32 px.
    visual_terms: tuple[tuple[int, str, float], ...] = ()


REFERENCE = ScoreConfig(
    "reference",
    0.025,
    0.12,
    256,
    0.60,
    0.30,
    0.00,
    0.05,
    0.05,
    ((1, "ssim", 0.15), (2, "ssim", 0.30), (3, "ssim", 0.25), (3, "color", 0.30)),
)
DESCRIPTION = ScoreConfig(
    "description",
    0.12,
    0.45,
    256,
    0.50,
    0.15,
    0.25,
    0.05,
    0.05,
    ((3, "ssim", 0.30), (4, "ssim", 0.30), (4, "color", 0.40)),
)
CONFIGS: dict[str, ScoreConfig] = {"reference": REFERENCE, "description": DESCRIPTION}
IOU_PAD = 0.004  # fraction of the canvas diagonal

# Version 3 (reference mode) constants from upstream score.py:68-72
V3_COARSE_MIX = 0.5
V3_COARSE_POS = 0.15
V3_COARSE_SIZE = 0.6
V3_TEXT_WEIGHT = 3.0
V3_GATE = 0.3


# --------------------------------------------------------------------- colors

NAMED_COLORS: dict[str, str] = {
    "aliceblue": "#f0f8ff", "antiquewhite": "#faebd7", "aqua": "#00ffff", "aquamarine": "#7fffd4",
    "azure": "#f0ffff", "beige": "#f5f5dc", "bisque": "#ffe4c4", "black": "#000000",
    "blanchedalmond": "#ffebcd", "blue": "#0000ff", "blueviolet": "#8a2be2", "brown": "#a52a2a",
    "burlywood": "#deb887", "cadetblue": "#5f9ea0", "chartreuse": "#7fff00", "chocolate": "#d2691e",
    "coral": "#ff7f50", "cornflowerblue": "#6495ed", "cornsilk": "#fff8dc", "crimson": "#dc143c",
    "cyan": "#00ffff", "darkblue": "#00008b", "darkcyan": "#008b8b", "darkgoldenrod": "#b8860b",
    "darkgray": "#a9a9a9", "darkgreen": "#006400", "darkgrey": "#a9a9a9", "darkkhaki": "#bdb76b",
    "darkmagenta": "#8b008b", "darkolivegreen": "#556b2f", "darkorange": "#ff8c00",
    "darkorchid": "#9932cc", "darkred": "#8b0000", "darksalmon": "#e9967a",
    "darkseagreen": "#8fbc8f", "darkslateblue": "#483d8b", "darkslategray": "#2f4f4f",
    "darkslategrey": "#2f4f4f", "darkturquoise": "#00ced1", "darkviolet": "#9400d3",
    "deeppink": "#ff1493", "deepskyblue": "#00bfff", "dimgray": "#696969", "dimgrey": "#696969",
    "dodgerblue": "#1e90ff", "firebrick": "#b22222", "floralwhite": "#fffaf0",
    "forestgreen": "#228b22", "fuchsia": "#ff00ff", "gainsboro": "#dcdcdc", "ghostwhite": "#f8f8ff",
    "gold": "#ffd700", "goldenrod": "#daa520", "gray": "#808080", "green": "#008000",
    "greenyellow": "#adff2f", "grey": "#808080", "honeydew": "#f0fff0", "hotpink": "#ff69b4",
    "indianred": "#cd5c5c", "indigo": "#4b0082", "ivory": "#fffff0", "khaki": "#f0e68c",
    "lavender": "#e6e6fa", "lavenderblush": "#fff0f5", "lawngreen": "#7cfc00",
    "lemonchiffon": "#fffacd", "lightblue": "#add8e6", "lightcoral": "#f08080",
    "lightcyan": "#e0ffff", "lightgoldenrodyellow": "#fafad2", "lightgray": "#d3d3d3",
    "lightgreen": "#90ee90", "lightgrey": "#d3d3d3", "lightpink": "#ffb6c1",
    "lightsalmon": "#ffa07a", "lightseagreen": "#20b2aa", "lightskyblue": "#87cefa",
    "lightslategray": "#778899", "lightslategrey": "#778899", "lightsteelblue": "#b0c4de",
    "lightyellow": "#ffffe0", "lime": "#00ff00", "limegreen": "#32cd32", "linen": "#faf0e6",
    "magenta": "#ff00ff", "maroon": "#800000", "mediumaquamarine": "#66cdaa",
    "mediumblue": "#0000cd", "mediumorchid": "#ba55d3", "mediumpurple": "#9370db",
    "mediumseagreen": "#3cb371", "mediumslateblue": "#7b68ee", "mediumspringgreen": "#00fa9a",
    "mediumturquoise": "#48d1cc", "mediumvioletred": "#c71585", "midnightblue": "#191970",
    "mintcream": "#f5fffa", "mistyrose": "#ffe4e1", "moccasin": "#ffe4b5", "navajowhite": "#ffdead",
    "navy": "#000080", "oldlace": "#fdf5e6", "olive": "#808000", "olivedrab": "#6b8e23",
    "orange": "#ffa500", "orangered": "#ff4500", "orchid": "#da70d6", "palegoldenrod": "#eee8aa",
    "palegreen": "#98fb98", "paleturquoise": "#afeeee", "palevioletred": "#db7093",
    "papayawhip": "#ffefd5", "peachpuff": "#ffdab9", "peru": "#cd853f", "pink": "#ffc0cb",
    "plum": "#dda0dd", "powderblue": "#b0e0e6", "purple": "#800080", "rebeccapurple": "#663399",
    "red": "#ff0000", "rosybrown": "#bc8f8f", "royalblue": "#4169e1", "saddlebrown": "#8b4513",
    "salmon": "#fa8072", "sandybrown": "#f4a460", "seagreen": "#2e8b57", "seashell": "#fff5ee",
    "sienna": "#a0522d", "silver": "#c0c0c0", "skyblue": "#87ceeb", "slateblue": "#6a5acd",
    "slategray": "#708090", "slategrey": "#708090", "snow": "#fffafa", "springgreen": "#00ff7f",
    "steelblue": "#4682b4", "tan": "#d2b48c", "teal": "#008080", "thistle": "#d8bfd8",
    "tomato": "#ff6347", "turquoise": "#40e0d0", "violet": "#ee82ee", "wheat": "#f5deb3",
    "white": "#ffffff", "whitesmoke": "#f5f5f5", "yellow": "#ffff00", "yellowgreen": "#9acd32",
    "transparent": "#00000000",
}

_RGB_RE = re.compile(r"rgba?\(\s*([^)]+)\)", re.IGNORECASE)
_HSL_RE = re.compile(r"hsla?\(\s*([^)]+)\)", re.IGNORECASE)


def parse_color(value: str | None, default: str = "#000000") -> str:
    """Normalize any supported CSS/hex/rgb/hsl color to ``#rrggbb`` or ``#rrggbbaa``."""
    if value is None or value == "":
        return default
    if not isinstance(value, str):
        raise ValueError(f"unsupported color type: {type(value).__name__}")
    text = value.strip().lower()
    if not text:
        return default
    if text in NAMED_COLORS:
        return NAMED_COLORS[text]
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) in (3, 4):
            digits = "".join(c * 2 for c in digits)
        if len(digits) in (6, 8) and all(c in "0123456789abcdef" for c in digits):
            if len(digits) == 8 and digits.endswith("ff"):
                digits = digits[:6]
            return "#" + digits
        raise ValueError(f"not a hex color: {value!r}")
    hsl = _HSL_RE.fullmatch(text)
    if hsl:
        parts = [q.strip() for q in hsl.group(1).replace("/", ",").split(",")]
        if len(parts) not in (3, 4):
            raise ValueError(f"not an hsl() color: {value!r}")
        h = float(parts[0].replace("deg", "")) % 360.0
        sat = float(parts[1].rstrip("%")) / 100.0
        light = float(parts[2].rstrip("%")) / 100.0
        if not (math.isfinite(h) and math.isfinite(sat) and math.isfinite(light)):
            raise ValueError(f"non-finite hsl() color: {value!r}")
        c = (1.0 - abs(2.0 * light - 1.0)) * sat
        x = c * (1.0 - abs((h / 60.0) % 2.0 - 1.0))
        m = light - c / 2.0
        r, g, b = [
            (c, x, 0.0),
            (x, c, 0.0),
            (0.0, c, x),
            (0.0, x, c),
            (x, 0.0, c),
            (c, 0.0, x),
        ][int(h // 60) % 6]
        rgb = ", ".join(str(round((v + m) * 255.0)) for v in (r, g, b))
        alpha = f", {parts[3]}" if len(parts) == 4 else ""
        return parse_color(f"rgba({rgb}{alpha})" if alpha else f"rgb({rgb})")
    match = _RGB_RE.fullmatch(text)
    if match:
        parts = [p.strip() for p in match.group(1).replace("/", ",").split(",")]
        if len(parts) not in (3, 4):
            raise ValueError(f"not an rgb() color: {value!r}")
        channels: list[int] = []
        for part in parts[:3]:
            raw = float(part[:-1]) * 2.55 if part.endswith("%") else float(part)
            if not math.isfinite(raw):
                raise ValueError(f"non-finite rgb() channel: {value!r}")
            channels.append(min(255, max(0, round(raw))))
        alpha = 1.0
        if len(parts) == 4:
            a = parts[3]
            alpha = float(a[:-1]) / 100.0 if a.endswith("%") else float(a)
            if not math.isfinite(alpha):
                raise ValueError(f"non-finite rgb() alpha: {value!r}")
        alpha = min(1.0, max(0.0, alpha))
        out = "#" + "".join(f"{ch:02x}" for ch in channels)
        if alpha < 1.0:
            out += f"{round(alpha * 255):02x}"
        return out
    raise ValueError(f"unsupported color: {value!r}")


def to_rgba(color: str) -> tuple[int, int, int, float]:
    """``#rrggbb[aa]`` -> ``(r, g, b, alpha in 0..1)``."""
    c = parse_color(color)
    r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    a = int(c[7:9], 16) / 255.0 if len(c) == 9 else 1.0
    return r, g, b, a


def _srgb_to_linear(channel: float) -> float:
    c = channel / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def to_lab(color: str) -> tuple[float, float, float]:
    """Convert a CSS/hex color to CIE Lab (D65)."""
    r, g, b, _ = to_rgba(color)
    rl, gl, bl = (_srgb_to_linear(v) for v in (r, g, b))
    x = (0.4124 * rl + 0.3576 * gl + 0.1805 * bl) / 0.95047
    y = 0.2126 * rl + 0.7152 * gl + 0.0722 * bl
    z = (0.0193 * rl + 0.1192 * gl + 0.9505 * bl) / 1.08883

    def _f(t: float) -> float:
        return t ** (1.0 / 3.0) if t > 216.0 / 24389.0 else (24389.0 / 27.0 * t + 16.0) / 116.0

    fx, fy, fz = _f(x), _f(y), _f(z)
    return 116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)


def delta_e(a: str, b: str) -> float:
    """CIE76 Lab distance matching upstream ``colors.delta_e``."""
    return math.dist(to_lab(a), to_lab(b))


# --------------------------------------------------------------- data models


@dataclass(frozen=True)
class TextRun:
    text: str
    color: str | None = None
    bold: bool | None = None
    italic: bool | None = None


@dataclass(frozen=True)
class Element:
    id: str
    kind: str  # "text" | "image" | "shape"
    x: float = 0.0
    y: float = 0.0
    width: float = 100.0
    height: float = 100.0
    angle: float = 0.0
    opacity: float = 1.0
    visible: bool = True
    flip_x: bool = False
    flip_y: bool = False
    # image
    asset_id: str = ""
    crop: tuple[float, float, float, float] | None = None
    # shape
    shape: str = "rect"
    fill: str = ""
    stroke: str = ""
    # text
    text: str = ""
    font_family: str = ""
    font_size: float = 48.0
    color: str = "#000000"
    bold: bool = False
    italic: bool = False
    align: str = "left"
    line_height: float = 1.0
    letter_spacing: float = 0.0
    uppercase: bool = False
    runs: tuple[TextRun, ...] = ()

    @property
    def lines(self) -> list[str]:
        return self.text.split("\n")

    def display_text(self) -> str:
        return self.text.upper() if self.uppercase else self.text

    def styled_runs(self) -> list[TextRun]:
        base_color = self.color or "#000000"
        if not self.runs:
            return [
                TextRun(
                    text=self.text,
                    color=base_color,
                    bold=self.bold,
                    italic=self.italic,
                )
            ]
        return [
            TextRun(
                text=r.text,
                color=r.color or base_color,
                bold=self.bold if r.bold is None else r.bold,
                italic=self.italic if r.italic is None else r.italic,
            )
            for r in self.runs
        ]

    def uncropped(self) -> Element:
        """Expand a cropped image back to the full picture box it was cut from."""
        if self.kind != "image" or not self.crop:
            return self
        left, top, right, bottom = self.crop
        w = self.width / (1.0 - left - right)
        h = self.height / (1.0 - top - bottom)
        dx = w * (right - left) / 2.0
        dy = h * (bottom - top) / 2.0
        if self.flip_x:
            dx = -dx
        if self.flip_y:
            dy = -dy
        rad = math.radians(self.angle)
        cx = self.x + self.width / 2.0 + dx * math.cos(rad) - dy * math.sin(rad)
        cy = self.y + self.height / 2.0 + dx * math.sin(rad) + dy * math.cos(rad)
        return replace(
            self,
            x=cx - w / 2.0,
            y=cy - h / 2.0,
            width=w,
            height=h,
            crop=None,
        )


@dataclass(frozen=True)
class DesignDoc:
    width: float
    height: float
    background: str = "#ffffff"
    elements: tuple[Element, ...] = ()
    editor: str = ""


@dataclass
class PairScore:
    gt_id: str
    matched_id: str | None
    score: float
    content: float = 0.0
    geometry: float = 0.0
    style: float | None = None
    note: str = ""


@dataclass
class Grade:
    total: float
    structure: float
    visual: float
    coverage: float
    order: float
    background: float
    mode: str
    n_gt: int
    n_submitted: int
    n_matched: int
    elements: list[PairScore] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    gate: float = 1.0
    reward_version: str = DEFAULT_REWARD_VERSION
    effective_version: str = DEFAULT_REWARD_VERSION
    editor: str = ""
    render_source: str = "none"

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for key in ("total", "structure", "visual", "coverage", "order", "background", "gate"):
            d[key] = round(float(d[key]), 4)
        for e in d["elements"]:
            for k in ("score", "content", "geometry"):
                e[k] = round(float(e[k]), 4)
            if e["style"] is not None:
                e["style"] = round(float(e["style"]), 4)
        d["terms"] = {
            "structure": d["structure"],
            "visual": d["visual"],
            "coverage": d["coverage"],
            "order": d["order"],
            "background": d["background"],
        }
        d["skin"] = d["editor"]
        return d

    def summary_reason(self) -> str:
        """Privacy-safe aggregate summary (never leaks target IDs, copy, coords, or colors)."""
        head = (
            f"reward {self.total:.3f} ({self.reward_version}/{self.mode}): "
            f"structure {self.structure:.3f}, visual {self.visual:.3f}"
            + (f", coverage {self.coverage:.3f}" if self.mode == "description" else "")
            + f", order {self.order:.3f}, background {self.background:.3f}"
        )
        return (
            f"{head}; matched {self.n_matched}/{self.n_gt} target elements, "
            f"{self.n_submitted} submitted"
        )


@dataclass(frozen=True)
class DocumentVerdict:
    """Contract returned by ``verify_document`` and consumed by ``grade.py``."""

    measured: bool
    passed: bool
    score: float | None
    reason: str
    breakdown: Mapping[str, Any] = field(default_factory=dict)
    operator_detail: str = ""


class _ArtifactIntegrityError(ValueError):
    """Internal error for artifact sealing, digest, size, or path-containment violations."""


# --------------------------------------------------------------- validation


def _strict_bool(
    value: Any,
    *,
    field_name: str,
    default: bool | None = None,
) -> bool | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError(f"non-boolean value for {field_name!r}")


def _finite_float(
    value: Any,
    *,
    field_name: str,
    default: float | None = None,
) -> float:
    if value is None:
        if default is not None:
            return float(default)
        raise ValueError(f"missing required numeric field {field_name!r}")
    if isinstance(value, bool):
        raise ValueError(f"boolean not allowed for numeric field {field_name!r}")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"non-numeric value for {field_name!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"non-finite value for {field_name!r}")
    return num


def _normalize_angle(angle: float) -> float:
    a = float(angle) % 360.0
    return a - 360.0 if a > 180.0 else a


def _parse_optional_color(raw: Any, *, default: str = "") -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"invalid color value type {type(raw).__name__}")
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "none":
        return default
    return parse_color(cleaned)


def _parse_crop(raw: Any) -> tuple[float, float, float, float] | None:
    if raw is None:
        return None
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) != 4:
        raise ValueError("crop must be a 4-element sequence")
    vals = tuple(
        _finite_float(v, field_name=f"crop[{idx}]") for idx, v in enumerate(raw)
    )
    left, top, right, bottom = vals
    if min(vals) < 0.0 or (left + right) >= 0.999 or (top + bottom) >= 0.999:
        raise ValueError("invalid crop fractions")
    if max(vals) < 1e-6:
        return None
    return (left, top, right, bottom)


def _parse_element(raw: Any, index: int, *, is_reference: bool) -> Element:
    if not isinstance(raw, Mapping):
        raise ValueError(f"element[{index}] must be an object")
    raw_kind = raw.get("kind")
    if not isinstance(raw_kind, str):
        raise ValueError(f"element[{index}] kind must be a string")
    kind = raw_kind.strip().lower()
    if kind not in ("text", "image", "shape"):
        raise ValueError(f"element[{index}] has unsupported kind {kind!r}")

    elem_id = str(raw.get("id") or f"e{index + 1}")
    x = _finite_float(raw.get("x"), field_name="x", default=0.0)
    y = _finite_float(raw.get("y"), field_name="y", default=0.0)
    width = _finite_float(raw.get("width"), field_name="width")
    height = _finite_float(raw.get("height"), field_name="height")
    if (
        abs(x) > MAX_ELEMENT_COORD
        or abs(y) > MAX_ELEMENT_COORD
        or width > MAX_ELEMENT_COORD
        or height > MAX_ELEMENT_COORD
    ):
        raise ValueError(f"element[{index}] coordinates or dimensions exceed limit")
    shape_type = str(raw.get("shape") or "rect").strip().lower() if kind == "shape" else ""

    if width < 0.0 or height < 0.0:
        raise ValueError(f"element[{index}] has negative dimensions")
    if kind == "shape" and shape_type == "line":
        if width == 0.0 and height == 0.0:
            raise ValueError(f"element[{index}] line has zero extent")
    elif width <= 0.0 or height <= 0.0:
        raise ValueError(f"element[{index}] must have positive width and height")

    angle = _normalize_angle(_finite_float(raw.get("angle"), field_name="angle", default=0.0))
    opacity = _finite_float(raw.get("opacity"), field_name="opacity", default=1.0)
    if opacity < 0.0 or opacity > 1.0:
        raise ValueError(f"element[{index}] opacity out of range [0, 1]")

    visible = bool(_strict_bool(raw.get("visible"), field_name="visible", default=True))
    flip_x = bool(_strict_bool(raw.get("flip_x"), field_name="flip_x", default=False))
    flip_y = bool(_strict_bool(raw.get("flip_y"), field_name="flip_y", default=False))

    crop = _parse_crop(raw.get("crop"))
    if kind != "image" and crop is not None:
        raise ValueError(f"element[{index}] non-image cannot specify crop")

    asset_id = str(raw.get("asset_id") or "")
    if kind == "image" and is_reference and not asset_id:
        raise ValueError(f"reference image element[{index}] missing asset_id")

    fill = ""
    stroke = ""
    text = ""
    font_family = ""
    font_size = 48.0
    color = "#000000"
    bold = False
    italic = False
    align = "left"
    line_height = 1.0
    letter_spacing = 0.0
    uppercase = False
    runs: tuple[TextRun, ...] = ()

    if kind == "shape":
        fill = _parse_optional_color(raw.get("fill"), default="")
        stroke = _parse_optional_color(raw.get("stroke"), default="")
    elif kind == "text":
        raw_text = raw.get("text")
        text = "" if raw_text is None else str(raw_text)
        font_family = str(raw.get("font_family") or "")
        raw_fs = raw.get("font_size")
        font_size = _finite_float(raw_fs, field_name="font_size", default=48.0)
        if font_size <= 0.0 or font_size > MAX_ELEMENT_COORD:
            raise ValueError(f"element[{index}] text font_size out of range")
        # Support both upstream `color` and ALK `alk.design-document.v1` `fill` on text elements.
        raw_color = raw.get("color")
        if raw_color is None or raw_color == "":
            raw_color = raw.get("fill")
        color = _parse_optional_color(raw_color, default="#000000")
        bold = bool(_strict_bool(raw.get("bold"), field_name="bold", default=False))
        italic = bool(_strict_bool(raw.get("italic"), field_name="italic", default=False))
        align = str(raw.get("align") or "left").strip().lower()
        line_height = _finite_float(raw.get("line_height"), field_name="line_height", default=1.0)
        if line_height <= 0.0 or line_height > MAX_LINE_HEIGHT:
            raise ValueError(f"element[{index}] line_height out of range")
        letter_spacing = _finite_float(
            raw.get("letter_spacing"), field_name="letter_spacing", default=0.0
        )
        if abs(letter_spacing) > MAX_ELEMENT_COORD:
            raise ValueError(f"element[{index}] letter_spacing out of range")
        uppercase = bool(_strict_bool(raw.get("uppercase"), field_name="uppercase", default=False))
        raw_runs = raw.get("runs")
        if raw_runs is not None:
            if not isinstance(raw_runs, Sequence) or isinstance(raw_runs, (str, bytes)):
                raise ValueError(f"element[{index}] runs must be a sequence")
            parsed_runs: list[TextRun] = []
            for r_idx, r in enumerate(raw_runs):
                if not isinstance(r, Mapping):
                    raise ValueError(f"element[{index}].runs[{r_idx}] must be an object")
                r_text = str(r.get("text") or "")
                r_color = _parse_optional_color(r.get("color"), default="") or None
                r_bold = _strict_bool(r.get("bold"), field_name="runs.bold", default=None)
                r_italic = _strict_bool(r.get("italic"), field_name="runs.italic", default=None)
                parsed_runs.append(
                    TextRun(text=r_text, color=r_color, bold=r_bold, italic=r_italic)
                )
            runs = tuple(parsed_runs)
            if runs:
                joined = "".join(r.text for r in runs)
                if joined != text:
                    text = joined

    return Element(
        id=elem_id,
        kind=kind,
        x=x,
        y=y,
        width=width,
        height=height,
        angle=angle,
        opacity=opacity,
        visible=visible,
        flip_x=flip_x,
        flip_y=flip_y,
        asset_id=asset_id,
        crop=crop,
        shape=shape_type,
        fill=fill,
        stroke=stroke,
        text=text,
        font_family=font_family,
        font_size=font_size,
        color=color,
        bold=bold,
        italic=italic,
        align=align,
        line_height=line_height,
        letter_spacing=letter_spacing,
        uppercase=uppercase,
        runs=runs,
    )


def parse_document(
    raw: Mapping[str, Any],
    *,
    is_reference: bool = False,
    max_elements: int = MAX_ELEMENTS,
    allow_empty_reference: bool = False,
) -> DesignDoc:
    """Validate and parse an ``alk.design-document.v1`` (or upstream DesignDoc) mapping."""
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError("document must be a non-empty object")
    width = _finite_float(raw.get("width"), field_name="width")
    height = _finite_float(raw.get("height"), field_name="height")
    if width <= 0.0 or width > MAX_CANVAS_DIM or height <= 0.0 or height > MAX_CANVAS_DIM:
        raise ValueError(f"canvas dimensions out of range: {width}x{height}")

    raw_bg = raw.get("background")
    background = parse_color(
        "#ffffff" if (raw_bg is None or raw_bg == "") else raw_bg, "#ffffff"
    )

    if "elements" not in raw:
        raise ValueError("document missing 'elements' list")
    raw_elements = raw.get("elements")
    if not isinstance(raw_elements, Sequence) or isinstance(raw_elements, (str, bytes)):
        raise ValueError("document 'elements' must be a list")
    if len(raw_elements) > max_elements:
        raise ValueError(f"element count {len(raw_elements)} exceeds limit {max_elements}")
    if is_reference and not allow_empty_reference and len(raw_elements) == 0:
        raise ValueError("reference document has no elements")

    elements = tuple(
        _parse_element(el, idx, is_reference=is_reference)
        for idx, el in enumerate(raw_elements)
    )
    src = raw.get("source")
    editor = str(src.get("app") or "") if isinstance(src, Mapping) else ""
    return DesignDoc(
        width=width,
        height=height,
        background=background,
        elements=elements,
        editor=editor,
    )


# --------------------------------------------------------------- pair scoring


def levenshtein(a: str, b: str) -> int:
    """Pure-Python two-row Levenshtein edit distance."""
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def text_similarity(a: str, b: str) -> float:
    na = " ".join(a.split()).casefold()
    nb = " ".join(b.split()).casefold()
    if not na and not nb:
        return 1.0
    return max(0.0, 1.0 - levenshtein(na, nb) / max(len(na), len(nb)))


def _box(el: Element) -> tuple[float, float, float, float]:
    return el.x, el.y, el.x + el.width, el.y + el.height


def _angle_gap(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


def _iou_box(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    iw = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = iw * ih
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0.0 else 0.0


def geometry(
    a: Element,
    g: Element,
    diag: float,
    cfg: ScoreConfig,
    boxes: Mapping[tuple[str, str], tuple[float, float, float, float]] | None = None,
) -> float:
    """Position, size, padded IoU, and rotation match (upstream ``score.py:181-202``)."""
    ba = (boxes or {}).get(("a", a.id)) or _box(a)
    bg = (boxes or {}).get(("g", g.id)) or _box(g)
    wa, ha = max(1e-3, ba[2] - ba[0]), max(1e-3, ba[3] - ba[1])
    wg, hg = max(1e-3, bg[2] - bg[0]), max(1e-3, bg[3] - bg[1])
    dist = math.dist(
        ((ba[0] + ba[2]) / 2.0, (ba[1] + ba[3]) / 2.0),
        ((bg[0] + bg[2]) / 2.0, (bg[1] + bg[3]) / 2.0),
    )
    pos = math.exp(-dist / (cfg.pos_sigma * diag))
    size = math.exp(
        -(abs(math.log(wa / wg)) + abs(math.log(ha / hg))) / (2.0 * cfg.size_sigma)
    )
    rot = math.exp(-_angle_gap(a.angle, g.angle) / 10.0)
    pad = IOU_PAD * diag
    pa = (ba[0] - pad, ba[1] - pad, ba[2] + pad, ba[3] + pad)
    pg = (bg[0] - pad, bg[1] - pad, bg[2] + pad, bg[3] + pad)
    base = (_iou_box(pa, pg) + pos + size) / 3.0
    return base * (0.85 + 0.15 * rot)


def geometry_v3(
    a: Element,
    g: Element,
    diag: float,
    cfg: ScoreConfig,
    boxes: Mapping[tuple[str, str], tuple[float, float, float, float]] | None = None,
) -> float:
    """Coarse-to-fine geometry scaled by ``sqrt(pos)`` (upstream ``score.py:205-215``)."""
    m = V3_COARSE_MIX
    coarse = replace(cfg, pos_sigma=V3_COARSE_POS, size_sigma=V3_COARSE_SIZE)
    base = (1.0 - m) * geometry(a, g, diag, cfg, boxes) + m * geometry(
        a, g, diag, coarse, boxes
    )
    ba = (boxes or {}).get(("a", a.id)) or _box(a)
    bg = (boxes or {}).get(("g", g.id)) or _box(g)
    dist = math.dist(
        ((ba[0] + ba[2]) / 2.0, (ba[1] + ba[3]) / 2.0),
        ((bg[0] + bg[2]) / 2.0, (bg[1] + bg[3]) / 2.0),
    )
    pos = (1.0 - m) * math.exp(-dist / (cfg.pos_sigma * diag)) + m * math.exp(
        -dist / (V3_COARSE_POS * diag)
    )
    return base * math.sqrt(pos)


def _dominant_color(el: Element) -> str:
    runs = el.styled_runs()
    weights: dict[str, int] = {}
    for r in runs:
        col = r.color or el.color or "#000000"
        weights[col] = weights.get(col, 0) + len(r.text.strip())
    return max(weights.items(), key=lambda kv: kv[1])[0] if weights else (el.color or "#000000")


def typography(a: Element, g: Element, salient: bool = False) -> tuple[float, list[str]]:
    """Typography similarity matching upstream ``score.py:235-257``."""
    notes: list[str] = []
    font = 1.0 if (a.font_family or "").lower() == (g.font_family or "").lower() else 0.0
    if font < 1.0:
        notes.append(f"font {a.font_family} vs {g.font_family}")
    size = math.exp(-abs(math.log(a.font_size / g.font_size)) / 0.1)
    if size < 0.7:
        notes.append(f"size {a.font_size:.0f} vs {g.font_size:.0f}")
    col_a = _dominant_color(a)
    col_g = _dominant_color(g)
    de = delta_e(col_a, col_g)
    color = math.exp(-de / 25.0)
    if color < 0.7:
        notes.append(f"color {col_a} vs {col_g}")
    align = 1.0 if a.align == g.align else 0.0
    weight = 1.0 - 0.5 * (int(a.bold != g.bold) + int(a.italic != g.italic))
    case = 1.0 if a.uppercase == g.uppercase or a.display_text() == g.display_text() else 0.5
    spacing = math.exp(
        -abs(a.letter_spacing - g.letter_spacing) / max(1.0, 0.05 * g.font_size)
    )
    lines = 1.0
    if len(g.lines) > 1:
        lines = math.exp(-abs(a.line_height - g.line_height) / 0.15)
    rest = (
        0.22 * size
        + 0.08 * align
        + 0.06 * weight
        + 0.04 * case
        + 0.05 * spacing
        + 0.05 * lines
    ) / 0.50
    if salient:
        return (0.5 + 0.5 * font) * (0.4 + 0.6 * color) * (0.5 + 0.5 * rest), notes
    return 0.28 * font + 0.22 * color + 0.50 * rest, notes


def _norm_shape_family(shape: str) -> str:
    s = (shape or "rect").strip().lower()
    if s in ("circle", "ellipse"):
        return "ellipse"
    return s


def pair_score(
    a: Element,
    g: Element,
    diag: float,
    cfg: ScoreConfig,
    boxes: Mapping[tuple[str, str], tuple[float, float, float, float]] | None = None,
    asset_sim: Callable[[str, str], float] | None = None,
    style_weight: float = 0.38,
    version: int = 1,
) -> PairScore:
    """Score one (submitted, ground-truth) element pair."""
    geometry_fn = geometry_v3 if version >= 3 else geometry
    if a.kind == "text" and g.kind == "text":
        content = text_similarity(a.display_text(), g.display_text())
        if content < 0.25:
            return PairScore(g.id, a.id, 0.0, content, 0.0, None, "text differs")
        geo = geometry_fn(a, g, diag, cfg, boxes)
        style, notes = typography(a, g, salient=version >= 3)
        opacity = math.exp(-abs(a.opacity - g.opacity) / 0.2)
        if version >= 3:
            score = (
                content
                * geo
                * ((1.0 - style_weight) + style_weight * style)
                * (0.9 + 0.1 * opacity)
            )
        else:
            score = (
                content
                * ((1.0 - style_weight) * geo + style_weight * style)
                * (0.9 + 0.1 * opacity)
            )
        if content < 0.95:
            notes.insert(0, f'text "{a.text[:20]}" vs "{g.text[:20]}"')
        return PairScore(g.id, a.id, score, content, geo, style, "; ".join(notes))

    if a.kind == "text" or g.kind == "text":
        return PairScore(g.id, a.id, 0.0, 0.0, 0.0, None, "kind mismatch")

    note = ""
    if a.kind == "image" and g.kind == "image":
        if a.asset_id and a.asset_id == g.asset_id:
            content = 1.0
        else:
            sim = float(asset_sim(a.asset_id, g.asset_id)) if asset_sim else 0.0
            sim = max(0.0, min(1.0, sim))
            content = 0.15 + 0.6 * sim
            note = f"asset {a.asset_id or 'none'} vs {g.asset_id}"
    elif a.kind == "shape" and g.kind == "shape":
        shape_match = (
            1.0 if _norm_shape_family(a.shape) == _norm_shape_family(g.shape) else 0.5
        )
        if a.fill and g.fill:
            color_sim = math.exp(-delta_e(a.fill, g.fill) / 25.0)
        elif not a.fill and not g.fill:
            color_sim = 1.0
        else:
            color_sim = 0.3
        content = shape_match * (0.3 + 0.7 * color_sim)
        parts: list[str] = []
        if shape_match < 1.0:
            parts.append(f"shape {a.shape} vs {g.shape}")
        if color_sim < 0.7:
            parts.append(f"fill {a.fill or 'none'} vs {g.fill or 'none'}")
        note = "; ".join(parts)
    else:
        # Cross-kind: drawn shape standing in for an image, or pasted image standing in for a shape.
        content = 0.2
        note = f"asset {a.asset_id or a.shape} vs {g.asset_id or g.shape}"

    geo = geometry_fn(a, g, diag, cfg, boxes)
    opacity = math.exp(-abs(a.opacity - g.opacity) / 0.2)
    return PairScore(
        g.id,
        a.id,
        content * geo * (0.9 + 0.1 * opacity),
        content,
        geo,
        None,
        note,
    )


# ------------------------------------------- exact bipartite matching (no scipy)


def _match(weights: Sequence[Sequence[float]]) -> list[tuple[int, int]]:
    """Exact maximum-weight bipartite matching via shortest-augmenting-path Kuhn-Munkres.

    Returns ``(row_index, col_index)`` pairs with strictly positive weight, achieving the
    exact same global maximum total weight as ``scipy.optimize.linear_sum_assignment(-W)``
    filtered to ``W[i, j] > 0``. Runs in ``O(min(R, C)^2 * max(R, C))`` pure Python.
    """
    n_rows = len(weights)
    if n_rows == 0:
        return []
    n_cols = len(weights[0])
    if n_cols == 0:
        return []

    transposed = n_rows > n_cols
    if transposed:
        n, m = n_cols, n_rows
        cost = [[-float(weights[r][c]) for r in range(n_rows)] for c in range(n_cols)]
    else:
        n, m = n_rows, n_cols
        cost = [[-float(weights[r][c]) for c in range(n_cols)] for r in range(n_rows)]

    # 1-indexed Kuhn-Munkres (Jonker-Volgenant shortest augmenting path) on n <= m.
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [math.inf] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = math.inf
            j1 = 0
            row_cost = cost[i0 - 1]
            u_i0 = u[i0]
            for j in range(1, m + 1):
                if not used[j]:
                    cur = row_cost[j - 1] - u_i0 - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta or j1 == 0:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    matched: list[tuple[int, int]] = []
    for j in range(1, m + 1):
        if p[j] != 0:
            r, c = (j - 1, p[j] - 1) if transposed else (p[j] - 1, j - 1)
            if weights[r][c] > 0.0:
                matched.append((r, c))
    matched.sort()
    return matched


# ----------------------------------------------------- pixels & visual scoring


def _gaussian_kernel_1d(sigma: float, truncate: float = 4.0) -> np.ndarray:
    radius = max(1, int(truncate * sigma + 0.5))
    xs = np.arange(-radius, radius + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (xs / sigma) ** 2)
    kernel /= kernel.sum()
    return kernel


def _gaussian_filter_2d(arr: np.ndarray, sigma: float = 1.5) -> np.ndarray:
    """Separable 2D Gaussian filter matching ``scipy.ndimage.gaussian_filter(arr, sigma)``."""
    x = np.asarray(arr, dtype=np.float64)
    if x.ndim != 2 or x.shape[0] == 0 or x.shape[1] == 0:
        return x.copy()
    kernel = _gaussian_kernel_1d(sigma)
    radius = len(kernel) // 2
    h, w = x.shape

    # Axis 0 (vertical) with symmetric padding (matches SciPy's default mode='reflect').
    pad_v = np.pad(x, ((radius, radius), (0, 0)), mode="symmetric")
    tmp = np.zeros_like(x)
    for k_idx, weight in enumerate(kernel):
        tmp += weight * pad_v[k_idx : k_idx + h, :]

    # Axis 1 (horizontal) with symmetric padding.
    pad_h = np.pad(tmp, ((0, 0), (radius, radius)), mode="symmetric")
    out = np.zeros_like(x)
    for k_idx, weight in enumerate(kernel):
        out += weight * pad_h[:, k_idx : k_idx + w]
    return out


def _gray(rgb: np.ndarray) -> np.ndarray:
    return rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114


def ssim(a: np.ndarray, b: np.ndarray, sigma: float = 1.5) -> float:
    """Single-scale luminance SSIM using NumPy Gaussian filter (zero SciPy)."""
    x = _gray(np.asarray(a, dtype=np.float64))
    y = _gray(np.asarray(b, dtype=np.float64))
    c1, c2 = (0.01 * 255.0) ** 2, (0.03 * 255.0) ** 2
    mx, my = _gaussian_filter_2d(x, sigma), _gaussian_filter_2d(y, sigma)
    sxx = _gaussian_filter_2d(x * x, sigma) - mx * mx
    syy = _gaussian_filter_2d(y * y, sigma) - my * my
    sxy = _gaussian_filter_2d(x * y, sigma) - mx * my
    num = (2.0 * mx * my + c1) * (2.0 * sxy + c2)
    den = (mx * mx + my * my + c1) * (sxx + syy + c2)
    return float(np.clip((num / den).mean(), 0.0, 1.0))


def pyramid(img: np.ndarray, levels: int) -> list[np.ndarray]:
    """Area-averaged 2x downsampling pyramid (upstream ``score.py:314-326``)."""
    out = [np.asarray(img, dtype=np.float64)]
    for _ in range(levels):
        x = out[-1]
        h, w = (x.shape[0] // 2) * 2, (x.shape[1] // 2) * 2
        if h < 4 or w < 4:
            break
        x = x[:h, :w]
        out.append((x[0::2, 0::2] + x[1::2, 0::2] + x[0::2, 1::2] + x[1::2, 1::2]) / 4.0)
    return out


def _visual_term(kind: str, a: np.ndarray, b: np.ndarray) -> float:
    if kind == "ssim":
        return ssim(a, b)
    mae = float(np.abs(a - b).mean() / 255.0)
    return math.exp(-mae / 0.12)


def visual_score(
    attempt: np.ndarray,
    target: np.ndarray,
    blank: np.ndarray,
    terms: Sequence[tuple[int, str, float]] = REFERENCE.visual_terms,
) -> float:
    """Multi-scale visual similarity normalized so a blank canvas scores 0."""
    if attempt.shape != target.shape or blank.shape != target.shape:
        raise ValueError("renders differ in size")
    if not terms:
        return 0.0
    depth = max(level for level, _, _ in terms)
    pa, pt, pb = pyramid(attempt, depth), pyramid(target, depth), pyramid(blank, depth)
    total = 0.0
    weight = 0.0
    for level, kind, w in terms:
        lvl = min(level, len(pt) - 1)
        v = _visual_term(kind, pa[lvl], pt[lvl])
        v0 = _visual_term(kind, pb[lvl], pt[lvl])
        score = (1.0 if v >= 0.999 else 0.0) if v0 >= 0.999 else (v - v0) / (1.0 - v0)
        total += w * float(np.clip(score, 0.0, 1.0))
        weight += w
    return total / weight if weight > 0.0 else 0.0


def _target_render_size(width: float, height: float, pixel_size: int = 256) -> tuple[int, int]:
    scale = float(pixel_size) / float(max(width, height, 1.0))
    w = max(8, round(width * scale))
    h = max(8, round(height * scale))
    return w, h


def _asset_swatch_rgb(asset_id: str) -> tuple[int, int, int]:
    digest = hashlib.sha256(asset_id.encode("utf-8")).digest()
    return (48 + digest[0] % 160, 48 + digest[1] % 160, 48 + digest[2] % 160)


def _render_doc_rgb(
    doc: DesignDoc,
    *,
    size: tuple[int, int] | None = None,
    pixel_size: int = 256,
) -> np.ndarray:
    """Deterministic Pillow RGB render of a ``DesignDoc`` for same-renderer visual scoring."""
    img_w, img_h = size or _target_render_size(doc.width, doc.height, pixel_size)
    sx = float(img_w) / float(max(doc.width, 1.0))
    sy = float(img_h) / float(max(doc.height, 1.0))
    bg_r, bg_g, bg_b, _ = to_rgba(doc.background)
    canvas = Image.new("RGBA", (img_w, img_h), (bg_r, bg_g, bg_b, 255))

    for el in doc.elements:
        if not el.visible or el.opacity <= 0.01:
            continue
        layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        x0 = round(el.x * sx)
        y0 = round(el.y * sy)
        ew = max(1, round(el.width * sx))
        eh = max(1, round(el.height * sy))
        x1 = x0 + ew
        y1 = y0 + eh
        alpha_mul = max(0.0, min(1.0, el.opacity))

        if el.kind == "shape":
            fill_rgba: tuple[int, int, int, int] | None = None
            if el.fill:
                fr, fg, fb, fa = to_rgba(el.fill)
                fill_rgba = (fr, fg, fb, round(fa * alpha_mul * 255))
            stroke_rgba: tuple[int, int, int, int] | None = None
            if el.stroke:
                sr, sg, sb, sa = to_rgba(el.stroke)
                stroke_rgba = (sr, sg, sb, round(sa * alpha_mul * 255))
            if fill_rgba is None and stroke_rgba is None:
                fill_rgba = (100, 116, 139, round(alpha_mul * 255))
            if _norm_shape_family(el.shape) == "ellipse":
                draw.ellipse([x0, y0, x1, y1], fill=fill_rgba, outline=stroke_rgba)
            elif el.shape == "line":
                draw.line([x0, y0, x1, y1], fill=stroke_rgba or fill_rgba, width=2)
            else:
                draw.rectangle([x0, y0, x1, y1], fill=fill_rgba, outline=stroke_rgba)
        elif el.kind == "image":
            ar, ag, ab = _asset_swatch_rgb(el.asset_id or el.id)
            a_byte = round(alpha_mul * 255)
            draw.rectangle(
                [x0, y0, x1, y1],
                fill=(ar, ag, ab, a_byte),
                outline=(max(0, ar - 32), max(0, ag - 32), max(0, ab - 32), a_byte),
            )
            # Subtle inner diagonal band keyed by asset_id so distinct assets separate visually.
            draw.line([x0, y0, x1, y1], fill=(255, 255, 255, round(a_byte * 0.45)), width=1)
        elif el.kind == "text":
            tr, tg, tb, ta = to_rgba(_dominant_color(el))
            t_rgba = (tr, tg, tb, round(ta * alpha_mul * 255))
            text_val = el.display_text()
            if text_val.strip():
                draw.text((x0, y0), text_val, fill=t_rgba)
                # Draw a soft underline/block proxy scaled to font_size so 256px SSIM responds
                # to text placement and color even when default bitmap glyph size is small.
                # Clamp to canvas bounds and skip fully off-canvas text bars (same as shapes).
                bar_h = max(1, round(el.font_size * sy * 0.35))
                bar_x0 = max(0, min(img_w, x0))
                bar_y0 = max(0, min(img_h, y0))
                bar_x1 = max(0, min(img_w, x1))
                bar_y1 = max(0, min(img_h, y0 + bar_h))
                if bar_x0 < bar_x1 and bar_y0 < bar_y1:
                    draw.rectangle(
                        [bar_x0, bar_y0, bar_x1, bar_y1],
                        fill=(tr, tg, tb, round(ta * alpha_mul * 180)),
                    )

        if abs(el.angle) > 0.01:
            cx = (x0 + x1) / 2.0
            cy = (y0 + y1) / 2.0
            layer = layer.rotate(
                -el.angle,
                resample=Image.Resampling.BILINEAR,
                center=(cx, cy),
            )
        canvas = Image.alpha_composite(canvas, layer)

    return np.asarray(canvas.convert("RGB"), dtype=np.uint8)


def _decode_png_rgb(raw_bytes: bytes, *, size: tuple[int, int]) -> np.ndarray:
    """Decode a PNG/image buffer via Pillow and resize to ``size`` (fails loudly if corrupt)."""
    if not raw_bytes:
        raise ValueError("empty image buffer")
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        rgb = img.convert("RGB")
        if rgb.size != size:
            rgb = rgb.resize(size, resample=Image.Resampling.BILINEAR)
        return np.asarray(rgb, dtype=np.uint8)


def _blank_rgb(background: str, *, size: tuple[int, int]) -> np.ndarray:
    r, g, b, _ = to_rgba(background)
    w, h = size
    arr = np.empty((h, w, 3), dtype=np.uint8)
    arr[..., 0] = r
    arr[..., 1] = g
    arr[..., 2] = b
    return arr


# -------------------------------------------------------------------- grading


def _overlap(a: Element, b: Element) -> bool:
    ax0, ay0, ax1, ay1 = _box(a)
    bx0, by0, bx1, by1 = _box(b)
    return min(ax1, bx1) > max(ax0, bx0) and min(ay1, by1) > max(ay0, by0)


def _resolve_reward_version(raw: Any) -> tuple[str, int]:
    if raw is None or raw == "":
        return DEFAULT_REWARD_VERSION, 1
    if isinstance(raw, bool):
        raise ValueError(f"unsupported reward_version: {raw!r}")
    if isinstance(raw, int):
        label = f"v{raw}"
    elif isinstance(raw, str):
        cleaned = raw.strip().lower()
        label = cleaned if cleaned.startswith("v") else f"v{cleaned}"
    else:
        raise ValueError(f"unsupported reward_version: {raw!r}")
    if label not in SUPPORTED_REWARD_VERSIONS:
        raise ValueError(f"unsupported reward_version: {raw!r}")
    return label, int(label[1:])


def grade_documents(
    attempt: DesignDoc,
    target: DesignDoc,
    *,
    mode: str = "reference",
    attempt_pixels: np.ndarray | None = None,
    target_pixels: np.ndarray | None = None,
    blank_pixels: np.ndarray | None = None,
    asset_sim: Callable[[str, str], float] | None = None,
    reward_version: str | int = DEFAULT_REWARD_VERSION,
    editor: str = "",
    render_source: str = "none",
) -> Grade:
    """Score ``attempt`` against ``target`` using exact matching and upstream reward formulas."""
    if mode not in CONFIGS:
        raise ValueError(f"unsupported scoring mode: {mode!r}")
    cfg = CONFIGS[mode]
    version_label, version_num = _resolve_reward_version(reward_version)
    effective_num = 1 if (version_num >= 3 and mode != "reference") else version_num
    effective_label = f"v{effective_num}"

    sub = [e.uncropped() for e in attempt.elements if e.visible and e.opacity > 0.01]
    gts = [e.uncropped() for e in target.elements if e.visible and e.opacity > 0.01]
    diag = math.hypot(target.width, target.height)
    resolved_editor = editor or attempt.editor or target.editor or "designworld"

    if not sub:
        return Grade(
            total=0.0,
            structure=0.0,
            visual=0.0,
            coverage=0.0,
            order=0.0,
            background=0.0,
            mode=mode,
            n_gt=len(gts),
            n_submitted=0,
            n_matched=0,
            elements=[PairScore(g.id, None, 0.0, note="missing") for g in gts],
            unmatched=[],
            gate=0.0 if effective_num >= 3 else 1.0,
            reward_version=version_label,
            effective_version=effective_label,
            editor=resolved_editor,
            render_source=render_source,
        )

    style_w = 0.5 if effective_num == 2 else 0.38
    matrix: list[list[float]] = []
    pairs: dict[tuple[int, int], PairScore] = {}
    for i, a in enumerate(sub):
        row: list[float] = []
        for j, g in enumerate(gts):
            ps = pair_score(
                a,
                g,
                diag,
                cfg,
                boxes=None,
                asset_sim=asset_sim,
                style_weight=style_w,
                version=effective_num,
            )
            row.append(ps.score)
            pairs[(i, j)] = ps
        matrix.append(row)

    matched_pairs_idx = _match(matrix) if gts else []
    matched: dict[int, int] = {j: i for i, j in matched_pairs_idx}

    elements: list[PairScore] = []
    for j, g in enumerate(gts):
        if j in matched:
            elements.append(pairs[(matched[j], j)])
        else:
            elements.append(PairScore(g.id, None, 0.0, note="missing"))
    used = set(matched.values())
    unmatched = [a.id for i, a in enumerate(sub) if i not in used]

    if effective_num >= 3:
        weights = [V3_TEXT_WEIGHT if g.kind == "text" else 1.0 for g in gts]
        mean_w = sum(weights) / len(weights) if weights else 1.0
        denom = sum(weights) + len(unmatched) * mean_w
        structure = (
            sum(w * p.score for w, p in zip(weights, elements, strict=True)) / denom
            if denom > 0.0
            else 1.0
        )
    else:
        denom = max(len(gts), len(sub))
        structure = sum(p.score for p in elements) / denom if denom > 0 else 1.0

    # Stacking order over overlapping matched GT pairs (index-based to survive duplicate IDs).
    agree = 0
    total_pairs = 0
    matched_list = [(j, i) for j, i in matched.items()]
    for p_idx in range(len(matched_list)):
        j1, i1 = matched_list[p_idx]
        g1 = gts[j1]
        for q_idx in range(p_idx + 1, len(matched_list)):
            j2, i2 = matched_list[q_idx]
            g2 = gts[j2]
            if not _overlap(g1, g2):
                continue
            total_pairs += 1
            if (j1 < j2) == (i1 < i2):
                agree += 1
    order = (agree / total_pairs if total_pairs else 1.0) if matched else 0.0

    background = math.exp(-delta_e(attempt.background, target.background) / 20.0)

    visual = 0.0
    if (
        attempt_pixels is not None
        and target_pixels is not None
        and blank_pixels is not None
    ):
        visual = visual_score(attempt_pixels, target_pixels, blank_pixels, cfg.visual_terms)

    coverage = 0.0
    if mode == "description":
        gt_assets = {g.asset_id for g in gts if g.kind == "image"}
        sub_assets = {a.asset_id for a in sub if a.kind == "image"}
        asset_cov = len(gt_assets & sub_assets) / len(gt_assets) if gt_assets else 1.0
        gt_texts = [g.display_text() for g in gts if g.kind == "text"]
        sub_texts = [a.display_text() for a in sub if a.kind == "text"]
        hits = sum(
            1 for t in gt_texts if any(text_similarity(t, s) >= 0.8 for s in sub_texts)
        )
        text_cov = hits / len(gt_texts) if gt_texts else 1.0
        coverage = 0.5 * asset_cov + 0.5 * text_cov

    gate = min(1.0, structure / V3_GATE) if effective_num >= 3 else 1.0
    total_score = (
        cfg.w_structure * structure
        + gate * (cfg.w_visual * visual + cfg.w_order * order + cfg.w_background * background)
        + cfg.w_coverage * coverage
    )
    return Grade(
        total=float(min(1.0, max(0.0, total_score))),
        structure=float(structure),
        visual=float(visual),
        coverage=float(coverage),
        order=float(order),
        background=float(background),
        mode=mode,
        n_gt=len(gts),
        n_submitted=len(sub),
        n_matched=len(matched),
        elements=elements,
        unmatched=unmatched,
        gate=float(gate),
        reward_version=version_label,
        effective_version=effective_label,
        editor=resolved_editor,
        render_source=render_source,
    )


# --------------------------------------------------------- artifact verification


def _unmeasured(reason: str, *, operator_detail: str = "") -> DocumentVerdict:
    return DocumentVerdict(
        measured=False,
        passed=False,
        score=None,
        reason=reason,
        breakdown={},
        operator_detail=operator_detail,
    )


def _agent_invalid(*, operator_detail: str = "") -> DocumentVerdict:
    return DocumentVerdict(
        measured=True,
        passed=False,
        score=0.0,
        reason="agent_document_invalid",
        breakdown={"error": "agent_document_invalid"},
        operator_detail=operator_detail,
    )


def _read_verified_artifact(
    root: Path,
    art_file: Any,
    *,
    max_bytes: int,
) -> bytes:
    """Resolve, size-check, and SHA-256 verify a single sealed ``ArtifactFile``."""
    raw_role = str(getattr(art_file, "role", "") or "unknown").strip().lower()
    role = raw_role if raw_role in ("document", "render", "final_screen", "native_svg") else "artifact"
    rel_path = str(getattr(art_file, "path", "") or "").strip()
    expected_sha = str(getattr(art_file, "sha256", "") or "").strip().lower()
    expected_size = getattr(art_file, "size", None)
    if not rel_path:
        raise _ArtifactIntegrityError(f"artifact path missing for role={role}")
    if not expected_sha or len(expected_sha) != 64:
        raise _ArtifactIntegrityError(f"artifact digest missing for role={role}")

    root_resolved = root.resolve()
    target = (root_resolved / rel_path).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise _ArtifactIntegrityError(f"artifact path escapes root for role={role}") from exc
    if not target.is_file():
        raise _ArtifactIntegrityError(f"artifact file missing for role={role}")

    data = target.read_bytes()
    if len(data) > max_bytes:
        raise _ArtifactIntegrityError(f"artifact exceeds byte cap for role={role}")
    if expected_size is not None and int(expected_size) != len(data):
        raise _ArtifactIntegrityError(f"artifact size mismatch for role={role}")
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != expected_sha:
        raise _ArtifactIntegrityError(f"artifact digest mismatch for role={role}")
    return data


def _load_target_png_bytes(
    spec: Mapping[str, Any], reference: Mapping[str, Any]
) -> bytes | None:
    raw = spec.get("target_png")
    if raw is None:
        raw = reference.get("target_png")
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_PNG_BYTES:
            raise ValueError("target render exceeds byte cap")
        return bytes(raw)
    raw_path = spec.get("target_png_path") or reference.get("target_png_path")
    if isinstance(raw_path, (str, Path)) and str(raw_path).strip():
        p = Path(str(raw_path))
        if not p.is_file():
            raise ValueError("target render file missing")
        data = p.read_bytes()
        if len(data) > MAX_PNG_BYTES:
            raise ValueError("target render exceeds byte cap")
        return data
    return None


def verify_document(
    spec: Mapping[str, Any],
    artifacts: Any,
    reference: Mapping[str, Any],
) -> DocumentVerdict:
    """Verify captured design artifacts against ``reference`` (fail-closed on all errors)."""
    try:
        if spec is None:
            spec_map: Mapping[str, Any] = {}
        elif isinstance(spec, Mapping):
            spec_map = spec
        else:
            return _unmeasured("invalid document verifier spec")

        if artifacts is None:
            return _unmeasured("document artifacts not captured")

        problem = str(getattr(artifacts, "problem", "") or "").strip()
        if problem:
            return _unmeasured(problem)

        if not isinstance(reference, Mapping) or not reference:
            return _unmeasured("reference document missing")

        # Validate config fields early (fail-closed on unknown mode/version/threshold).
        mode = str(
            spec_map.get("mode") or reference.get("mode") or "reference"
        ).strip().lower()
        if mode not in CONFIGS:
            return _unmeasured("unsupported scoring mode", operator_detail=f"mode={mode!r}")

        raw_version = spec_map.get("reward_version")
        if raw_version is None:
            raw_version = reference.get("reward_version", DEFAULT_REWARD_VERSION)
        try:
            reward_version_label, _ = _resolve_reward_version(raw_version)
        except ValueError as exc:
            return _unmeasured("unsupported reward_version", operator_detail=str(exc))

        raw_threshold = spec_map.get("pass_threshold", DEFAULT_PASS_THRESHOLD)
        try:
            pass_threshold = _finite_float(raw_threshold, field_name="pass_threshold")
        except ValueError as exc:
            return _unmeasured("invalid pass_threshold", operator_detail=str(exc))
        if pass_threshold <= 0.0 or pass_threshold > 1.0:
            return _unmeasured("pass_threshold must be in (0, 1]")

        raw_max_elements = spec_map.get("max_elements", MAX_ELEMENTS)
        if isinstance(raw_max_elements, bool) or not isinstance(raw_max_elements, int) or raw_max_elements < 1:
            return _unmeasured("invalid max_elements")

        try:
            allow_empty_ref = bool(
                _strict_bool(
                    spec_map.get("allow_empty_reference"),
                    field_name="allow_empty_reference",
                    default=False,
                )
            )
            require_render = bool(
                _strict_bool(
                    spec_map.get("require_render"),
                    field_name="require_render",
                    default=False,
                )
            )
        except ValueError as exc:
            return _unmeasured(
                f"invalid document verifier spec: {type(exc).__name__}",
                operator_detail=str(exc),
            )

        try:
            target_doc = parse_document(
                reference,
                is_reference=True,
                max_elements=raw_max_elements,
                allow_empty_reference=allow_empty_ref,
            )
        except (TypeError, ValueError) as exc:
            return _unmeasured(
                f"invalid reference document: {type(exc).__name__}",
                operator_detail=str(exc),
            )

        # Inspect sealed artifact files (verify SHA-256 + size + path containment).
        files = tuple(getattr(artifacts, "files", ()) or ())
        root_attr = getattr(artifacts, "root", None)
        root_path = Path(root_attr) if root_attr is not None else None

        doc_file = next((f for f in files if getattr(f, "role", None) == "document"), None)
        render_file = next((f for f in files if getattr(f, "role", None) == "render"), None)

        in_memory_doc = getattr(artifacts, "document", None)
        if doc_file is None:
            return _unmeasured("sealed document artifact missing")
        if root_path is None:
            return _unmeasured("artifact root missing for sealed document")
        try:
            doc_bytes = _read_verified_artifact(
                root_path, doc_file, max_bytes=MAX_DOCUMENT_BYTES
            )
        except _ArtifactIntegrityError as exc:
            return _unmeasured(str(exc))

        try:
            parsed_disk = json.loads(doc_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return _unmeasured(
                f"malformed document JSON: {type(exc).__name__}",
                operator_detail=str(exc),
            )
        if not isinstance(parsed_disk, Mapping):
            return _agent_invalid(operator_detail="sealed document JSON must be an object")
        if in_memory_doc is not None:
            if not isinstance(in_memory_doc, Mapping):
                return _unmeasured("in-memory document payload malformed")
            try:
                disk_canon = json.dumps(parsed_disk, sort_keys=True, separators=(",", ":"))
                mem_canon = json.dumps(in_memory_doc, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                return _unmeasured(
                    f"in-memory document serialization failed: {type(exc).__name__}",
                    operator_detail=str(exc),
                )
            if disk_canon != mem_canon:
                return _unmeasured("document payload does not match sealed document digest")
        raw_attempt_doc = parsed_disk

        # Faults in the agent's own sealed document are measured failures (score=0.0),
        # NEVER unmeasured/dropped infrastructure errors (P1-1 / INV-1).
        try:
            attempt_doc = parse_document(
                raw_attempt_doc,
                is_reference=False,
                max_elements=raw_max_elements,
            )
        except (TypeError, ValueError) as exc:
            return _agent_invalid(operator_detail=f"{type(exc).__name__}: {exc}")

        # Visual render preparation (always verify render file if present!).
        cfg = CONFIGS[mode]
        render_size = _target_render_size(
            target_doc.width, target_doc.height, cfg.pixel_size
        )
        attempt_pixels: np.ndarray | None = None
        target_pixels: np.ndarray | None = None
        blank_pixels: np.ndarray | None = None
        render_source = "none"

        render_bytes: bytes | None = None
        if render_file is not None:
            if root_path is None:
                return _unmeasured("artifact root missing for sealed render")
            try:
                render_bytes = _read_verified_artifact(
                    root_path, render_file, max_bytes=MAX_PNG_BYTES
                )
            except _ArtifactIntegrityError as exc:
                return _unmeasured(str(exc))
            try:
                attempt_pixels = _decode_png_rgb(render_bytes, size=render_size)
            except Exception as exc:  # noqa: BLE001
                return _unmeasured(
                    f"unreadable render artifact: {type(exc).__name__}",
                    operator_detail=str(exc),
                )
        elif require_render:
            return _unmeasured("required render artifact missing")

        try:
            target_png_bytes = _load_target_png_bytes(spec_map, reference)
        except ValueError as exc:
            return _unmeasured(
                f"invalid target render: {type(exc).__name__}",
                operator_detail=str(exc),
            )
        if target_png_bytes is not None:
            try:
                target_pixels = _decode_png_rgb(target_png_bytes, size=render_size)
            except Exception as exc:  # noqa: BLE001
                return _unmeasured(
                    f"unreadable target render: {type(exc).__name__}",
                    operator_detail=str(exc),
                )

        if attempt_pixels is not None and target_pixels is not None:
            blank_pixels = _blank_rgb(target_doc.background, size=render_size)
            render_source = "artifact_and_target"
        elif attempt_pixels is not None:
            target_pixels = _render_doc_rgb(target_doc, size=render_size)
            blank_pixels = _blank_rgb(target_doc.background, size=render_size)
            render_source = "artifact_and_synthetic_target"
        elif target_pixels is not None:
            attempt_pixels = _render_doc_rgb(attempt_doc, size=render_size)
            blank_pixels = _blank_rgb(target_doc.background, size=render_size)
            render_source = "synthetic_attempt_and_target"
        else:
            attempt_pixels = _render_doc_rgb(attempt_doc, size=render_size)
            target_pixels = _render_doc_rgb(target_doc, size=render_size)
            blank_pixels = _blank_rgb(target_doc.background, size=render_size)
            render_source = "synthetic_pillow"

        editor = str(
            spec_map.get("editor")
            or spec_map.get("skin")
            or attempt_doc.editor
            or target_doc.editor
            or "designworld"
        ).strip()

        asset_sim = spec_map.get("asset_sim") if callable(spec_map.get("asset_sim")) else None

        graded = grade_documents(
            attempt_doc,
            target_doc,
            mode=mode,
            attempt_pixels=attempt_pixels,
            target_pixels=target_pixels,
            blank_pixels=blank_pixels,
            asset_sim=asset_sim,
            reward_version=reward_version_label,
            editor=editor,
            render_source=render_source,
        )
        score = float(min(1.0, max(0.0, graded.total)))
        passed = score >= pass_threshold
        breakdown = graded.as_dict()
        breakdown["pass_threshold"] = round(pass_threshold, 4)

        return DocumentVerdict(
            measured=True,
            passed=passed,
            score=score,
            reason=graded.summary_reason(),
            breakdown=breakdown,
        )
    except Exception as exc:  # noqa: BLE001
        return _unmeasured(
            f"document verification failed: {type(exc).__name__}",
            operator_detail=f"{type(exc).__name__}: {exc}",
        )


__all__ = [
    "CONFIGS",
    "DEFAULT_PASS_THRESHOLD",
    "DEFAULT_REWARD_VERSION",
    "DESCRIPTION",
    "IOU_PAD",
    "MAX_ELEMENTS",
    "NAMED_COLORS",
    "REFERENCE",
    "SUPPORTED_REWARD_VERSIONS",
    "V3_COARSE_MIX",
    "V3_COARSE_POS",
    "V3_COARSE_SIZE",
    "V3_GATE",
    "V3_TEXT_WEIGHT",
    "DesignDoc",
    "DocumentVerdict",
    "Element",
    "Grade",
    "PairScore",
    "ScoreConfig",
    "TextRun",
    "_match",
    "delta_e",
    "geometry",
    "geometry_v3",
    "grade_documents",
    "levenshtein",
    "pair_score",
    "parse_color",
    "parse_document",
    "pyramid",
    "ssim",
    "text_similarity",
    "to_lab",
    "to_rgba",
    "typography",
    "verify_document",
    "visual_score",
]
