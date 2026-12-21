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
# Together with the 13 PAINTING_CALLS, these form the 47 upstream brush methods.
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
    """Return ``source`` with JavaScript ``/* ... */`` and ``// ...`` comments blanked out.

    String- and template-literal-aware single-pass lexer: preserves ``'...'``,
    ``"..."``, and `` `...` `` (including backslash escapes and ``${...}`` template
    expressions) verbatim so ``//`` or ``/*`` inside a string literal NEVER strips
    subsequent code. Preserves newlines inside comments so line-anchored rules stay exact.
    """
    out: list[str] = []
    n = len(source)
    i = 0
    # Stack of brace depths for active `${ ... }` interpolations inside template literals.
    template_brace_stack: list[int] = []
    state = "code"  # "code" | "single" | "double" | "template" | "line_comment" | "block_comment"

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if state == "code":
            if ch == "/" and nxt == "/":
                out.append("  ")
                i += 2
                state = "line_comment"
            elif ch == "/" and nxt == "*":
                out.append("  ")
                i += 2
                state = "block_comment"
            elif ch == "'":
                out.append(ch)
                i += 1
                state = "single"
            elif ch == '"':
                out.append(ch)
                i += 1
                state = "double"
            elif ch == "`":
                out.append(ch)
                i += 1
                state = "template"
            elif ch == "{" and template_brace_stack:
                template_brace_stack[-1] += 1
                out.append(ch)
                i += 1
            elif ch == "}" and template_brace_stack:
                template_brace_stack[-1] -= 1
                out.append(ch)
                i += 1
                if template_brace_stack[-1] == 0:
                    template_brace_stack.pop()
                    state = "template"
            else:
                out.append(ch)
                i += 1
        elif state == "line_comment":
            if ch == "\n":
                out.append("\n")
                state = "code"
            else:
                out.append(" ")
            i += 1
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                out.append("  ")
                i += 2
                state = "code"
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
        elif state == "single":
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
            else:
                if ch == "'" or ch == "\n":
                    state = "code"
                i += 1
        elif state == "double":
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
            else:
                if ch == '"' or ch == "\n":
                    state = "code"
                i += 1
        elif state == "template":
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
            elif ch == "$" and nxt == "{":
                out.append("{")
                template_brace_stack.append(1)
                i += 2
                state = "code"
            elif ch == "`":
                state = "code"
                i += 1
            else:
                i += 1

    return "".join(out)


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
    """Statically inventory a sketch without executing it.

    P1-4: Runs ``external_access``, ``data:image/``, and ``text_label`` checks against
    BOTH the raw source and the string-aware comment-stripped source so comment/string
    tricks can never hide forbidden calls.
    """
    code = strip_comments(source)
    used = set(_CALL.findall(code))
    canvas = _CREATE_CANVAS.search(code)
    bare = [name for name, pat in _BARE_PRIMITIVE_PATTERNS if pat.search(code)]
    external = [
        name for name in EXTERNAL_ACCESS if name in code or name in source
    ]
    has_data_uri = bool(_DATA_URI.search(code) or _DATA_URI.search(source))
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
        writes_text=bool(_TEXT_CALL.search(code) or _TEXT_CALL.search(source)),
        balanced=source.count("{") == source.count("}"),
    )
