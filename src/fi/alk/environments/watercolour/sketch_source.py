# Portions adapted from FineEnvs 02-watercolour (BSD-3-Clause); see NOTICE.md.

"""Extract and statically inventory p5.js + p5.brush watercolour sketch source.

Runs verifier-side before any browser launch so submissions that fail basic
structural or anti-cheat checks are rejected without paying for a render.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

# Calls that put paint on the canvas (13 methods from p5.brush 2.2.1).
PAINTING_CALLS: frozenset[str] = frozenset(
    {
        "arc",
        "box",
        "circle",
        "endShape",
        "endStroke",
        "flowLine",
        "hatch",
        "hatchArray",
        "line",
        "polygon",
        "rect",
        "spline",
        "wash",
    }
)

# Public state, configuration, and geometry helpers on p5.brush 2.2.1 (34 methods).
# Together with PAINTING_CALLS + `reBlend` / exact export table:
# Upstream sketch_source.py defines these exact 34 supporting calls + 13 painting calls.
SUPPORTING_CALLS: frozenset[str] = frozenset(
    {
        "add",
        "addField",
        "beginShape",
        "beginStroke",
        "clip",
        "field",
        "fill",
        "fillBleed",
        "fillTexture",
        "hatchStyle",
        "instance",
        "listFields",
        "load",
        "mass",
        "massArray",
        "move",
        "noClip",
        "noField",
        "noFill",
        "noHatch",
        "noMass",
        "noStroke",
        "noWash",
        "noiseSeed",
        "pick",
        "refreshField",
        "scaleBrushes",
        "seed",
        "set",
        "stroke",
        "strokeWeight",
        "vertex",
        "wRand",
        "wiggle",
    }
)

KNOWN_CALLS: frozenset[str] = PAINTING_CALLS | SUPPORTING_CALLS

# 13 bare p5 drawing primitives that bypass p5.brush when not preceded by a dot.
BARE_PRIMITIVES: tuple[str, ...] = (
    "arc",
    "beginShape",
    "bezier",
    "circle",
    "curve",
    "ellipse",
    "line",
    "point",
    "quad",
    "rect",
    "square",
    "triangle",
    "vertex",
)

# External-access and code-injection identifiers forbidden in untrusted sketches.
EXTERNAL_ACCESS: tuple[str, ...] = (
    "loadImage",
    "loadBytes",
    "loadJSON",
    "loadStrings",
    "loadTable",
    "loadXML",
    "loadModel",
    "loadFont",
    "loadShader",
    "createImg",
    "createVideo",
    "createCapture",
    "fetch",
    "XMLHttpRequest",
    "WebSocket",
    "EventSource",
    "importScripts",
    "createElement",
    "innerHTML",
    "document.write",
    "eval",
    "Function(",
)

_FENCE = re.compile(r"```(?:js|javascript)?\s*(.*?)```", re.DOTALL)
_ENTRY_POINT = re.compile(
    r"\b(?:function\s+(?:setup|draw)\s*\(|(?:setup|draw)\s*=\s*(?:function|\())"
)
_SETUP_DEF = re.compile(r"\b(?:function\s+setup\s*\(|setup\s*=\s*(?:function|\())")
_DRAW_DEF = re.compile(r"\b(?:function\s+draw\s*\(|draw\s*=\s*(?:function|\())")
_CALL = re.compile(r"\bbrush\s*\.\s*([A-Za-z_$][\w$]*)")
_CREATE_CANVAS = re.compile(r"\bcreateCanvas\s*\(([^)]*)\)")
_TEXT_CALL = re.compile(r"(^|[^.\w])text\s*\(", re.MULTILINE)
_DATA_URI = re.compile(r"data\s*:\s*image/", re.IGNORECASE)
_BARE_PRIMITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rf"(^|[^.\w]){name}\s*\(", re.MULTILINE))
    for name in BARE_PRIMITIVES
)


class SourceError(Exception):
    """Raised when a model reply contains no extractable p5 sketch."""


def strip_comments(source: str) -> str:
    """Return ``source`` with JavaScript ``/* ... */`` and ``// ...`` comments blanked out."""
    no_block = re.sub(r"/\*.*?\*/", " ", source, flags=re.S)
    return re.sub(r"//[^\n]*", " ", no_block)


@dataclass(frozen=True)
class SourceReport:
    """Static inventory of an extracted p5.js + p5.brush sketch."""

    source: str
    painting_calls: list[str] = field(default_factory=list)
    supporting_calls: list[str] = field(default_factory=list)
    unknown_calls: list[str] = field(default_factory=list)
    bare_primitives: list[str] = field(default_factory=list)
    external_access: list[str] = field(default_factory=list)
    has_data_uri_image: bool = False
    has_setup: bool = False
    has_draw: bool = False
    webgl: bool = False
    calls_no_loop: bool = False
    writes_text: bool = False
    balanced: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable inventory without the raw sketch source."""
        data = asdict(self)
        data.pop("source", None)
        return data


def extract_sketch(response: str) -> str:
    """Extract JavaScript sketch source from a raw or fenced model reply.

    Raises ``SourceError`` unless a ``setup`` or ``draw`` definition is present
    (mentions in refusal prose such as "I cannot draw" do not match).
    """
    text = str(response or "")
    match = _FENCE.search(text)
    source = (match.group(1) if match else text).strip()
    if not _ENTRY_POINT.search(strip_comments(source)):
        raise SourceError("no sketch in response")
    return source


def inspect_source(source: str) -> SourceReport:
    """Statically inventory a sketch without executing it."""
    code = strip_comments(source)
    used = set(_CALL.findall(code))
    canvas = _CREATE_CANVAS.search(code)
    bare = [name for name, pat in _BARE_PRIMITIVE_PATTERNS if pat.search(code)]
    external = [name for name in EXTERNAL_ACCESS if name in code]
    has_data_uri = bool(_DATA_URI.search(code))
    if has_data_uri:
        external.append("data_uri_image")
    return SourceReport(
        source=source,
        painting_calls=sorted(used & PAINTING_CALLS),
        supporting_calls=sorted(used & SUPPORTING_CALLS),
        unknown_calls=sorted(used - KNOWN_CALLS),
        bare_primitives=bare,
        external_access=external,
        has_data_uri_image=has_data_uri,
        has_setup=bool(_SETUP_DEF.search(code)),
        has_draw=bool(_DRAW_DEF.search(code)),
        webgl=bool(canvas and "WEBGL" in canvas.group(1)),
        calls_no_loop="noLoop" in code,
        writes_text=bool(_TEXT_CALL.search(code)),
        balanced=source.count("{") == source.count("}"),
    )
