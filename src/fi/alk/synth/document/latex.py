"""Self-contained offline KaTeX renderer for synthetic equation sheets and LaTeX-OCR tasks.

Requires a local offline KaTeX distribution (``/opt/katex`` or ``ALK_KATEX_DIR``) rendered via
headless Chromium ``page_render`` with ``throwOnError: true`` and strict ``.katex-error`` DOM
rejection. Fails closed with :class:`LatexRenderError` whenever KaTeX is missing or a parse
error occurs — never falls back to lossy regex/Unicode or Pillow approximations.
"""

from __future__ import annotations

import html
import io
import os
from dataclasses import dataclass
from pathlib import Path

from ...harness.page_render import render_page


class LatexRenderError(RuntimeError):
    """Raised when offline KaTeX rendering cannot proceed or produces a parse/DOM error."""


_MISSING_KATEX_HELP = (
    "Offline KaTeX distribution not found (expected katex.min.js and katex.min.css under "
    "/opt/katex or ALK_KATEX_DIR). Provision a local KaTeX dist at /opt/katex or set "
    "ALK_KATEX_DIR=/path/to/katex/dist before generating LaTeX tasks."
)

_KATEX_READBACK_JS: str = """() => {
  const errEls = Array.from(document.querySelectorAll('.katex-error'), (el) => el.textContent || '');
  const eq = document.getElementById('eq');
  return {
    katexErrorCount: errEls.length,
    katexErrors: errEls,
    hasRenderedFormula: Boolean(eq && eq.childElementCount > 0),
  };
}"""


@dataclass(frozen=True)
class LatexRenderResult:
    """Result of rendering one LaTeX expression offline via KaTeX + Chromium to PNG bytes."""

    png_bytes: bytes
    latex: str
    backend: str
    typeset_katex: bool
    width: int
    height: int


def find_katex_dir(explicit: str | Path | None = None) -> Path | None:
    """Locate a local offline KaTeX distribution containing ``katex.min.js`` and ``katex.min.css``."""
    env_dir = os.environ.get("ALK_KATEX_DIR")
    candidates: list[Path | None] = [
        Path(explicit) if explicit is not None else None,
        Path(env_dir) if env_dir else None,
        Path("/opt/katex"),
        Path("/usr/share/katex"),
        Path("/usr/local/share/katex"),
    ]
    for cand in candidates:
        if cand is not None and (cand / "katex.min.js").is_file() and (cand / "katex.min.css").is_file():
            return cand.resolve()
    return None


def katex_available(katex_dir: str | Path | None = None) -> bool:
    """Return True when a local offline KaTeX distribution is installed."""
    return find_katex_dir(katex_dir) is not None


def _require_katex_dir(katex_dir: str | Path | None = None) -> Path:
    resolved = find_katex_dir(katex_dir)
    if resolved is None:
        raise LatexRenderError(_MISSING_KATEX_HELP)
    return resolved


def latex_to_unicode_math(latex: str) -> str:
    """Disabled: regex/Unicode LaTeX approximation corrupts expressions and is forbidden."""
    del latex
    raise LatexRenderError(
        "latex_to_unicode_math fallback is disabled because regex/Unicode conversion corrupts "
        "LaTeX expressions. " + _MISSING_KATEX_HELP
    )


def latex_to_html_math(latex: str) -> str:
    """Disabled: regex/HTML LaTeX approximation corrupts expressions and is forbidden."""
    del latex
    raise LatexRenderError(
        "latex_to_html_math fallback is disabled because regex/HTML conversion corrupts "
        "LaTeX expressions. " + _MISSING_KATEX_HELP
    )


def render_latex_pillow(
    latex: str,
    *,
    width: int = 720,
    height: int = 160,
    padding: int = 24,
) -> LatexRenderResult:
    """Disabled: Pillow Unicode math fallback corrupts LaTeX expressions and is forbidden."""
    del latex, width, height, padding
    raise LatexRenderError(
        "render_latex_pillow fallback is disabled; production LaTeX rendering requires offline "
        "KaTeX + Chromium. " + _MISSING_KATEX_HELP
    )


def build_katex_inline_assets(
    katex_dir: str | Path | None = None,
) -> tuple[str, str, bool]:
    """Return ``(head_assets_html, body_init_script, True)`` for offline Chromium pages.

    Embeds ``katex.min.css`` (rewriting relative font paths to local ``file://`` URIs) and
    ``katex.min.js`` inline so ``Page.setDocumentContent`` stays 100% offline. Fails closed
    with :class:`LatexRenderError` when KaTeX is missing.

    The emitted init script invokes ``katex.render`` with ``throwOnError: true``, performs no
    ``try/catch`` error swallowing, and throws if any ``.katex-error`` element exists in the DOM.
    """
    resolved = _require_katex_dir(katex_dir)
    css_text = (resolved / "katex.min.css").read_text(encoding="utf-8")
    fonts_dir = resolved / "fonts"
    if fonts_dir.is_dir():
        fonts_uri = fonts_dir.resolve().as_uri().rstrip("/")
        css_text = css_text.replace("url(fonts/", f"url({fonts_uri}/")
        css_text = css_text.replace('url("fonts/', f'url("{fonts_uri}/')
        css_text = css_text.replace("url('fonts/", f"url('{fonts_uri}/")
    js_text = (resolved / "katex.min.js").read_text(encoding="utf-8")
    head_html = f"<style>{css_text}</style><script>{js_text}</script>"
    init_script = (
        "<script>"
        "if (typeof katex === 'undefined' || typeof katex.render !== 'function') {"
        "  throw new Error('KaTeX runtime unavailable: katex.render is not defined');"
        "}"
        "document.querySelectorAll('[data-latex-src]').forEach(function(el) {"
        "  katex.render(el.getAttribute('data-latex-src') || '', el, "
        "    {displayMode: true, throwOnError: true});"
        "});"
        "if (document.querySelector('.katex-error')) {"
        "  throw new Error('KaTeX rendered a .katex-error element in DOM');"
        "}"
        "</script>"
    )
    return head_html, init_script, True


def render_latex_expression_png(
    latex: str,
    *,
    width: int = 720,
    height: int = 180,
    katex_dir: str | Path | None = None,
    seed: int = 0,
    prefer_chromium: bool = True,
) -> LatexRenderResult:
    """Render one LaTeX equation offline via Chromium + local KaTeX (fails closed on errors)."""
    if not prefer_chromium:
        raise LatexRenderError(
            "Offline LaTeX rendering requires Chromium + KaTeX (prefer_chromium=True); "
            "Pillow fallback is disabled."
        )

    from .render import ensure_chromium_env

    head_assets, init_script, _katex_used = build_katex_inline_assets(katex_dir)
    ensure_chromium_env()

    body_inner = (
        f'<div id="eq" data-gt="formula_0" data-gt-role="formula" data-gt-type="string" '
        f'data-latex-src="{html.escape(latex, quote=True)}"></div>{init_script}'
    )
    page_html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"{head_assets}"
        "<style>"
        "html,body{margin:0;padding:0;background:#ffffff;color:#111827;"
        "display:flex;align-items:center;justify-content:center;width:100%;height:100%;}"
        "#eq{padding:18px 28px;max-width:94%;text-align:center;}"
        "</style></head>"
        f"<body>{body_inner}</body></html>"
    )
    rendered = render_page(
        page_html,
        width=max(520, int(width)),
        height=max(160, int(height)),
        seed=seed,
        deadline_seconds=30.0,
        readback=_KATEX_READBACK_JS,
    )
    if rendered.unavailable:
        err = "; ".join(rendered.errors) or "Chromium unavailable"
        raise LatexRenderError(f"Chromium unavailable during KaTeX render: {err}")
    if rendered.errors:
        raise LatexRenderError(f"KaTeX render failed with JS error(s): {'; '.join(rendered.errors)}")
    rb = rendered.readback if isinstance(rendered.readback, dict) else {}
    if int(rb.get("katexErrorCount") or 0) > 0:
        raise LatexRenderError(
            f"KaTeX rendered .katex-error element(s): {rb.get('katexErrors')!r}"
        )
    if not rendered.finished or not rendered.png:
        raise LatexRenderError("KaTeX render did not produce PNG output")

    from PIL import Image

    with Image.open(io.BytesIO(rendered.png)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        fresh = Image.frombytes("RGB", (w, h), rgb.tobytes())
        buf = io.BytesIO()
        fresh.save(buf, format="PNG", optimize=False)
        return LatexRenderResult(
            png_bytes=buf.getvalue(),
            latex=latex,
            backend="chromium_katex",
            typeset_katex=True,
            width=w,
            height=h,
        )


def build_latex_equation_markup(
    latex: str,
    *,
    gt_key: str,
    katex_used: bool = True,
) -> str:
    """Return HTML element markup for one equation embedded inside a ``latex_sheet`` template."""
    if not katex_used:
        raise LatexRenderError(
            "Refusing to emit non-KaTeX HTML math fallback markup. " + _MISSING_KATEX_HELP
        )
    attrs = (
        f'data-gt="{html.escape(gt_key, quote=True)}" '
        'data-gt-role="formula" data-gt-type="string"'
    )
    return (
        f'<div class="eq-box" {attrs} '
        f'data-latex-src="{html.escape(latex, quote=True)}"></div>'
    )


__all__ = [
    "LatexRenderError",
    "LatexRenderResult",
    "build_katex_inline_assets",
    "build_latex_equation_markup",
    "find_katex_dir",
    "katex_available",
    "latex_to_html_math",
    "latex_to_unicode_math",
    "render_latex_expression_png",
    "render_latex_pillow",
]
