# Portions adapted from FineEnvs 02-watercolour (BSD-3-Clause); see NOTICE.md.

"""Headless Chromium renderer for untrusted p5.js + p5.brush watercolour sketches.

Drives ALK's installed Chromium (``/usr/local/bin/alk-chromium`` or ``ALK_CHROMIUM``)
via ``BrowserSession`` / CDP with SwiftShader WebGL and a closed loopback proxy
(zero external egress). ``p5.min.js`` and ``p5.brush.js`` are NEVER vendored in git
(OQ-P2-L1); they are loaded at runtime from ``ALK_WATERCOLOUR_VENDOR_DIR`` or
``/opt/watercolour-vendor/``.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import socket
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from .scoring import PAINT_DISTANCE_THRESHOLD, compute_paint_fraction

logger = logging.getLogger(__name__)

CANVAS_SIZE = 600
RENDER_DEADLINE_S = 90.0
POLL_INTERVAL_S = 0.04

DEFAULT_VENDOR_DIR = Path("/opt/watercolour-vendor")
VENDOR_DIR_ENV = "ALK_WATERCOLOUR_VENDOR_DIR"
VENDOR_FILES: tuple[str, str] = ("p5.min.js", "p5.brush.js")

CHROMIUM_ARGS: tuple[str, ...] = (
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--enable-webgl",
    "--ignore-gpu-blocklist",
)

_TEMPLATE_PATH = Path(__file__).parent / "site" / "template.html"

# Exact upstream readiness predicate: supports setup-only sketches (no draw) and
# closes the race where noLoop() inside setup() makes isLooping() false before frame 1.
_DONE = (
    "!!window.__setupDone"
    " && (typeof draw !== 'function'"
    "     || (typeof frameCount !== 'undefined' && frameCount >= 1"
    "         && (typeof isLooping !== 'function' || !isLooping())))"
)

# Bail early when draw() threw after setup() completed so we keep whatever was painted.
_DEAD = "window.__errors.length > 0 && !!window.__setupDone"


class RenderError(Exception):
    """Raised when a sketch produced no canvas or the browser session failed."""


class VendorAssetsMissingError(RenderError):
    """Raised when runtime p5.js / p5.brush vendor scripts are missing."""


@dataclass(frozen=True)
class Render:
    """Outcome of rendering one watercolour sketch."""

    png: bytes
    paint_fraction: float
    finished: bool
    errors: list[str]
    elapsed_ms: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary without raw PNG bytes."""
        data = asdict(self)
        data.pop("png", None)
        return data


class SketchRendererLike(Protocol):
    """Minimal renderer contract consumed by the gate and grader."""

    def render(self, sketch: str, *, seed: int = 0) -> Render: ...


def resolve_vendor_dir(vendor_dir: Path | str | None = None) -> Path:
    """Resolve the directory holding build-time fetched p5.js and p5.brush.js."""
    if vendor_dir is not None:
        return Path(vendor_dir)
    configured = os.environ.get(VENDOR_DIR_ENV, "").strip()
    if configured:
        return Path(configured)
    return DEFAULT_VENDOR_DIR


def load_vendor_scripts(vendor_dir: Path | str | None = None) -> tuple[str, str]:
    """Load ``p5.min.js`` and ``p5.brush.js`` from the runtime vendor directory.

    Raises ``VendorAssetsMissingError`` if either file is absent or empty.
    """
    root = resolve_vendor_dir(vendor_dir)
    missing: list[str] = []
    contents: list[str] = []
    for filename in VENDOR_FILES:
        path = root / filename
        if not path.is_file():
            missing.append(str(path))
            continue
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            missing.append(f"{path} (empty)")
            continue
        contents.append(text)
    if missing:
        raise VendorAssetsMissingError(
            "Watercolour vendor JS files missing or empty: "
            + ", ".join(missing)
            + f". Set {VENDOR_DIR_ENV} or run inside the certified E2B image "
            + f"containing {DEFAULT_VENDOR_DIR}."
        )
    return contents[0], contents[1]


_SCRIPT_CLOSE_RE = re.compile(r"</(script)", re.IGNORECASE)


def build_sketch_html(
    sketch: str,
    *,
    p5_source: str,
    brush_source: str,
    seed: int = 0,
) -> str:
    """Render the watercolour HTML template with seeded LCG injected before library load.

    Escapes ``</script`` (case-insensitive) inside ``sketch`` so untrusted sketch code
    can never break out of the inline ``<script>`` element.
    """
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    s32 = int(seed) & 0xFFFFFFFF
    safe_sketch = _SCRIPT_CLOSE_RE.sub(r"<\\/\1", sketch)
    return (
        template.replace("%%SEED%%", str(s32))
        .replace("%%P5%%", p5_source)
        .replace("%%BRUSH%%", brush_source)
        .replace("%%SKETCH%%", safe_sketch)
    )


def _allocate_closed_loopback_port() -> int:
    """Reserve and immediately close a loopback port so Chromium refuses all egress."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _default_session_factory(
    work_dir: Path,
    *,
    width: int,
    height: int,
    proxy_url: str,
    extra_args: Sequence[str],
    start_timeout: float,
    chromium_path: str | None = None,
) -> Any:
    from fi.alk.harness.browser_door import BrowserSession

    return BrowserSession(
        work_dir,
        headless=True,
        width=width,
        height=height,
        proxy_url=proxy_url,
        extra_args=extra_args,
        start_timeout=start_timeout,
        chromium_path=chromium_path,
    )


class SketchRenderer:
    """Headless Chromium renderer for p5.js + p5.brush watercolour sketches.

    Each ``render()`` launches an isolated ``BrowserSession`` with a closed loopback
    proxy and SwiftShader WebGL, loads ``p5.min.js`` and ``p5.brush.js`` from
    ``vendor_dir`` (``ALK_WATERCOLOUR_VENDOR_DIR`` or ``/opt/watercolour-vendor/``),
    injects the deterministic LCG seed before library load, polls readiness every
    40 ms up to the 90 s deadline, and extracts the WebGL canvas via ``toDataURL()``.
    """

    def __init__(
        self,
        *,
        vendor_dir: Path | str | None = None,
        chromium_path: str | None = None,
        deadline_s: float = RENDER_DEADLINE_S,
        poll_interval_s: float = POLL_INTERVAL_S,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._vendor_dir = vendor_dir
        self._chromium_path = chromium_path
        self._deadline_s = max(0.5, float(deadline_s))
        self._poll_interval_s = max(0.005, float(poll_interval_s))
        self._session_factory = session_factory or _default_session_factory
        self._cached_vendor: tuple[str, str] | None = None

    def _vendor_scripts(self) -> tuple[str, str]:
        if self._cached_vendor is None:
            self._cached_vendor = load_vendor_scripts(self._vendor_dir)
        return self._cached_vendor

    def render(self, sketch: str, *, seed: int = 0) -> Render:
        """Render ``sketch`` headlessly and return its PNG bytes and paint coverage."""
        p5_source, brush_source = self._vendor_scripts()
        html = build_sketch_html(
            sketch,
            p5_source=p5_source,
            brush_source=brush_source,
            seed=seed,
        )

        started = time.monotonic()
        deadline = started + self._deadline_s
        closed_port = _allocate_closed_loopback_port()
        proxy_url = f"http://127.0.0.1:{closed_port}"
        start_timeout = min(20.0, max(5.0, self._deadline_s))
        viewport_dim = CANVAS_SIZE + 100

        with tempfile.TemporaryDirectory(prefix="alk-watercolour-render-") as tmp:
            session: Any = None
            try:
                session = self._session_factory(
                    Path(tmp),
                    width=viewport_dim,
                    height=viewport_dim,
                    proxy_url=proxy_url,
                    extra_args=CHROMIUM_ARGS,
                    start_timeout=start_timeout,
                    chromium_path=self._chromium_path,
                )
                session.start()
            except Exception as exc:
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        logger.debug("watercolour render: close after start failure", exc_info=True)
                raise RenderError(f"chromium start failed: {type(exc).__name__}: {exc}") from exc

            try:
                session.cdp_call("Page.enable", {}, internal=True, timeout=5.0)
                session.cdp_call("Runtime.enable", {}, internal=True, timeout=5.0)
                tree = session.cdp_call("Page.getFrameTree", {}, internal=True, timeout=5.0)
                frame_id = str(
                    ((tree.get("frameTree") or {}).get("frame") or {}).get("id") or ""
                )
                if not frame_id:
                    raise RenderError("missing main frameId from Chromium")

                remaining = max(0.5, deadline - time.monotonic())
                session.cdp_call(
                    "Page.setDocumentContent",
                    {"frameId": frame_id, "html": html},
                    internal=True,
                    timeout=remaining,
                )

                finished = False
                while time.monotonic() < deadline:
                    step_timeout = min(30.0, max(1.0, deadline - time.monotonic()))
                    done_res = session.cdp_call(
                        "Runtime.evaluate",
                        {"expression": f"Boolean({_DONE})", "returnByValue": True},
                        internal=True,
                        timeout=step_timeout,
                    )
                    if bool((done_res.get("result") or {}).get("value")):
                        finished = True
                        break

                    dead_res = session.cdp_call(
                        "Runtime.evaluate",
                        {"expression": f"Boolean({_DEAD})", "returnByValue": True},
                        internal=True,
                        timeout=step_timeout,
                    )
                    if bool((dead_res.get("result") or {}).get("value")):
                        break

                    sleep_for = min(self._poll_interval_s, max(0.0, deadline - time.monotonic()))
                    if sleep_for > 0:
                        time.sleep(sleep_for)

                prefix = "data:image/png;base64,"
                png: bytes | None = None
                data_url: Any = None
                to_data_url_exc: Exception | None = None
                extract_timeout = max(5.0, deadline - time.monotonic())
                try:
                    canvas_res = session.cdp_call(
                        "Runtime.evaluate",
                        {
                            "expression": (
                                "(() => {"
                                "  const c = document.querySelector('canvas');"
                                "  return c && typeof c.toDataURL === 'function'"
                                "    ? c.toDataURL('image/png') : null;"
                                "})()"
                            ),
                            "returnByValue": True,
                        },
                        internal=True,
                        timeout=extract_timeout,
                    )
                    data_url = (canvas_res.get("result") or {}).get("value")
                except Exception as exc:
                    to_data_url_exc = exc
                    logger.warning(
                        "watercolour render: toDataURL failed (%s: %s); falling back to Page.captureScreenshot",
                        type(exc).__name__,
                        exc,
                    )

                if isinstance(data_url, str) and data_url.startswith(prefix):
                    encoded_payload = data_url[len(prefix) :].strip()
                    if encoded_payload:
                        png = base64.b64decode(encoded_payload)

                # SwiftShader WebGL fallback: if toDataURL timed out or returned empty/null
                # (e.g. cleared drawing buffer), capture the rendered canvas via CDP screenshot.
                if not png:
                    canvas_rect: dict[str, Any] | None = None
                    try:
                        rect_res = session.cdp_call(
                            "Runtime.evaluate",
                            {
                                "expression": (
                                    "(() => {"
                                    "  const c = document.querySelector('canvas');"
                                    "  if (!c || typeof c.getBoundingClientRect !== 'function') return null;"
                                    "  const r = c.getBoundingClientRect();"
                                    "  return {x: r.x, y: r.y, width: r.width, height: r.height};"
                                    "})()"
                                ),
                                "returnByValue": True,
                            },
                            internal=True,
                            timeout=min(15.0, max(5.0, deadline - time.monotonic())),
                        )
                        raw_rect = (rect_res.get("result") or {}).get("value")
                        if isinstance(raw_rect, dict):
                            canvas_rect = raw_rect
                    except Exception:
                        logger.debug("watercolour render: canvas rect query failed", exc_info=True)

                    shot_params: dict[str, Any] | None = None
                    if (
                        canvas_rect is not None
                        and float(canvas_rect.get("width") or 0.0) > 0.0
                        and float(canvas_rect.get("height") or 0.0) > 0.0
                    ):
                        shot_params = {
                            "format": "png",
                            "clip": {
                                "x": float(canvas_rect.get("x") or 0.0),
                                "y": float(canvas_rect.get("y") or 0.0),
                                "width": float(canvas_rect["width"]),
                                "height": float(canvas_rect["height"]),
                                "scale": 1,
                            },
                        }
                    elif to_data_url_exc is not None or isinstance(data_url, str):
                        shot_params = {"format": "png"}

                    if shot_params is not None:
                        try:
                            shot_res = session.cdp_call(
                                "Page.captureScreenshot",
                                shot_params,
                                internal=True,
                                timeout=max(5.0, deadline - time.monotonic()),
                            )
                            shot_b64 = shot_res.get("data") if isinstance(shot_res, dict) else None
                            if isinstance(shot_b64, str) and shot_b64.strip():
                                png = base64.b64decode(shot_b64.strip())
                        except Exception:
                            logger.debug(
                                "watercolour render: Page.captureScreenshot fallback failed",
                                exc_info=True,
                            )

                errors: list[str] = []
                try:
                    err_res = session.cdp_call(
                        "Runtime.evaluate",
                        {
                            "expression": "Array.isArray(window.__errors) ? window.__errors.slice() : []",
                            "returnByValue": True,
                        },
                        internal=True,
                        timeout=min(10.0, max(5.0, deadline - time.monotonic())),
                    )
                    raw_errors = (err_res.get("result") or {}).get("value")
                    errors = [str(e) for e in raw_errors] if isinstance(raw_errors, list) else []
                except Exception:
                    if not png:
                        raise
                    logger.debug("watercolour render: __errors query failed after screenshot fallback", exc_info=True)
            except RenderError:
                raise
            except Exception as exc:
                raise RenderError(f"chromium render failed: {type(exc).__name__}: {exc}") from exc
            finally:
                try:
                    session.close()
                except Exception:
                    logger.warning("watercolour render: error closing session", exc_info=True)

        if not png:
            if to_data_url_exc is not None:
                raise RenderError(
                    f"chromium render failed: {type(to_data_url_exc).__name__}: {to_data_url_exc}"
                ) from to_data_url_exc
            raise RenderError("sketch created no canvas")

        elapsed_ms = int((time.monotonic() - started) * 1000)
        return Render(
            png=png,
            paint_fraction=compute_paint_fraction(png, threshold=PAINT_DISTANCE_THRESHOLD),
            finished=finished,
            errors=errors,
            elapsed_ms=elapsed_ms,
        )

    async def render_async(self, sketch: str, *, seed: int = 0) -> Render:
        """Async wrapper around ``render()`` for coroutine callers."""
        return await asyncio.to_thread(self.render, sketch, seed=seed)


__all__ = [
    "CANVAS_SIZE",
    "CHROMIUM_ARGS",
    "DEFAULT_VENDOR_DIR",
    "PAINT_DISTANCE_THRESHOLD",
    "POLL_INTERVAL_S",
    "RENDER_DEADLINE_S",
    "VENDOR_DIR_ENV",
    "VENDOR_FILES",
    "Render",
    "RenderError",
    "SketchRenderer",
    "SketchRendererLike",
    "VendorAssetsMissingError",
    "build_sketch_html",
    "compute_paint_fraction",
    "load_vendor_scripts",
    "resolve_vendor_dir",
]
