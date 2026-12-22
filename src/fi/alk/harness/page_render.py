"""Standalone offline HTML/SVG/JS-to-PNG page renderer for design renders and visual tasks.

Spawns an isolated Chromium ``BrowserSession`` with a fresh temporary profile and a closed
loopback proxy (no external network access) per render, seeds ``Math.random`` before any
page script runs, optionally enables SwiftShader WebGL via ``extra_args``, and always
terminates Chromium in ``finally:``.

CLI usage::

    python -m fi.alk.harness.page_render in.html out.png [--width 1280] [--height 800] [--webgl]

Exit codes:
    0 — rendered cleanly
    1 — page error, deadline exceeded, or empty render
    2 — browser unavailable (retries exhausted)
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .browser_door import BrowserSession

logger = logging.getLogger(__name__)

_SWIFTSHADER_EXTRA_ARGS: tuple[str, ...] = (
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--enable-webgl",
    "--ignore-gpu-blocklist",
)

_MAX_BROWSER_ATTEMPTS = 3  # 1 initial attempt + 2 retries before unavailable=True


@dataclass(frozen=True)
class RenderedPage:
    """Result of rendering one untrusted HTML/SVG/JS document to PNG."""

    png: bytes
    finished: bool
    errors: tuple[str, ...]
    unavailable: bool


class _BrowserUnavailableError(RuntimeError):
    """Raised internally when Chromium cannot start or its CDP pipe fails."""


def _allocate_closed_loopback_port() -> int:
    """Reserve and immediately close a loopback TCP port so Chromium's proxy refuses all egress."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_and_error_bootstrap_script(seed: int) -> str:
    """Build an init script that seeds ``Math.random`` (Mulberry32) and captures JS errors."""
    s32 = int(seed) & 0xFFFFFFFF
    return (
        "(() => {\n"
        f"  let _s = {s32} >>> 0;\n"
        "  const _seededRandom = function() {\n"
        "    _s = (_s + 0x6D2B79F5) >>> 0;\n"
        "    let t = Math.imul(_s ^ (_s >>> 15), 1 | _s);\n"
        "    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;\n"
        "    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;\n"
        "  };\n"
        "  Object.defineProperty(Math, 'random', { value: _seededRandom, writable: false, configurable: false });\n"
        "  const _errs = [];\n"
        "  window.__alkRenderErrors = _errs;\n"
        "  window.addEventListener('error', (ev) => {\n"
        "    const msg = (ev && (ev.message || (ev.error && ev.error.message))) || 'Script error';\n"
        "    _errs.push(String(msg));\n"
        "  });\n"
        "  window.addEventListener('unhandledrejection', (ev) => {\n"
        "    const r = ev && ev.reason;\n"
        "    const msg = (r && r.message) ? r.message : String(r || 'Unhandled rejection');\n"
        "    _errs.push(String(msg));\n"
        "  });\n"
        "})();\n"
    )


def _make_browser_session(
    work_dir: Path,
    *,
    width: int,
    height: int,
    proxy_url: str,
    extra_args: Sequence[str],
    start_timeout: float,
) -> BrowserSession:
    return BrowserSession(
        work_dir,
        headless=True,
        width=width,
        height=height,
        proxy_url=proxy_url,
        extra_args=extra_args,
        start_timeout=start_timeout,
    )


def _render_once(
    html: str,
    *,
    width: int,
    height: int,
    seed: int,
    deadline_seconds: float,
    ready: str | None,
    webgl: bool,
    canvas: str | None,
    session_factory: Callable[..., Any],
) -> RenderedPage:
    closed_port = _allocate_closed_loopback_port()
    proxy_url = f"http://127.0.0.1:{closed_port}"
    extra_args = _SWIFTSHADER_EXTRA_ARGS if webgl else ()
    deadline = time.monotonic() + max(0.5, float(deadline_seconds))
    start_timeout = min(20.0, max(5.0, float(deadline_seconds)))
    cdp_errors: list[str] = []

    with tempfile.TemporaryDirectory(prefix="alk-page-render-") as tmp:
        work_dir = Path(tmp)
        session: Any = None
        try:
            session = session_factory(
                work_dir,
                width=width,
                height=height,
                proxy_url=proxy_url,
                extra_args=extra_args,
                start_timeout=start_timeout,
            )
            session.start()
        except Exception as exc:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    logger.debug("page_render: close after start failure", exc_info=True)
            raise _BrowserUnavailableError(f"{type(exc).__name__}: {exc}") from exc

        try:
            transport = getattr(session, "_transport", None)

            def _on_cdp_event(msg: Any) -> None:
                if not isinstance(msg, dict):
                    return
                if msg.get("method") == "Runtime.exceptionThrown":
                    details = (msg.get("params") or {}).get("exceptionDetails") or {}
                    exc_obj = details.get("exception") or {}
                    text = (
                        exc_obj.get("description")
                        or exc_obj.get("value")
                        or details.get("text")
                        or "Runtime exception"
                    )
                    cdp_errors.append(str(text))

            if transport is not None and callable(getattr(transport, "add_listener", None)):
                transport.add_listener(_on_cdp_event)

            try:
                session.cdp_call("Page.enable", {}, internal=True, timeout=5.0)
                session.cdp_call("Runtime.enable", {}, internal=True, timeout=5.0)
                bootstrap = _seed_and_error_bootstrap_script(seed)
                session.cdp_call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {"source": bootstrap},
                    internal=True,
                    timeout=5.0,
                )
                session.evaluate(bootstrap, internal=True)
                tree = session.cdp_call("Page.getFrameTree", {}, internal=True, timeout=5.0)
                frame_id = str(
                    ((tree.get("frameTree") or {}).get("frame") or {}).get("id") or ""
                )
                if not frame_id:
                    raise _BrowserUnavailableError("missing main frameId from Chromium")
                remaining = max(0.2, deadline - time.monotonic())
                session.cdp_call(
                    "Page.setDocumentContent",
                    {"frameId": frame_id, "html": html},
                    internal=True,
                    timeout=remaining,
                )
            except _BrowserUnavailableError:
                raise
            except TimeoutError:
                return RenderedPage(
                    png=b"",
                    finished=False,
                    errors=tuple(cdp_errors),
                    unavailable=False,
                )
            except Exception as exc:
                raise _BrowserUnavailableError(f"{type(exc).__name__}: {exc}") from exc

            # Wait for readiness predicate or document load + two animation frames.
            finished = False
            while time.monotonic() < deadline:
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    if ready is not None:
                        val = session.cdp_call(
                            "Runtime.evaluate",
                            {
                                "expression": f"Boolean({ready})",
                                "returnByValue": True,
                                "awaitPromise": True,
                            },
                            internal=True,
                            timeout=min(remaining, 2.0),
                        )
                        if val.get("exceptionDetails"):
                            cdp_errors.append(
                                str(
                                    (val["exceptionDetails"].get("exception") or {}).get(
                                        "description"
                                    )
                                    or val["exceptionDetails"].get("text")
                                    or "ready predicate error"
                                )
                            )
                            break
                        if bool((val.get("result") or {}).get("value")):
                            finished = True
                            break
                    else:
                        val = session.cdp_call(
                            "Runtime.evaluate",
                            {
                                "expression": (
                                    "new Promise((resolve) => {"
                                    "  const done = () => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true)));"
                                    "  if (document.readyState === 'complete') done();"
                                    "  else window.addEventListener('load', done, { once: true });"
                                    "})"
                                ),
                                "returnByValue": True,
                                "awaitPromise": True,
                            },
                            internal=True,
                            timeout=remaining,
                        )
                        if bool((val.get("result") or {}).get("value")):
                            finished = True
                            break
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        finished = False
                        break
                except Exception as exc:
                    if time.monotonic() >= deadline:
                        finished = False
                        break
                    raise _BrowserUnavailableError(
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

            # Collect page-level JS errors recorded via window event listeners.
            page_errors: list[str] = []
            if finished:
                try:
                    err_res = session.cdp_call(
                        "Runtime.evaluate",
                        {
                            "expression": "Array.isArray(window.__alkRenderErrors) ? window.__alkRenderErrors.slice() : []",
                            "returnByValue": True,
                        },
                        internal=True,
                        timeout=min(3.0, max(0.2, deadline - time.monotonic())),
                    )
                    raw_errs = (err_res.get("result") or {}).get("value")
                    if isinstance(raw_errs, list):
                        page_errors = [str(e) for e in raw_errs if e]
                except Exception:
                    logger.debug("page_render: failed reading __alkRenderErrors", exc_info=True)

            # Merge page errors and CDP exceptions in order without duplicates.
            merged_errors: list[str] = []
            seen: set[str] = set()
            for item in [*page_errors, *cdp_errors]:
                if item and item not in seen:
                    seen.add(item)
                    merged_errors.append(item)

            if not finished:
                return RenderedPage(
                    png=b"",
                    finished=False,
                    errors=tuple(merged_errors),
                    unavailable=False,
                )

            png = b""
            if canvas is not None:
                try:
                    canvas_res = session.cdp_call(
                        "Runtime.evaluate",
                        {
                            "expression": (
                                f"(() => {{"
                                f"  const el = document.querySelector({json.dumps(canvas)});"
                                f"  if (!el || typeof el.toDataURL !== 'function') return null;"
                                f"  return el.toDataURL('image/png');"
                                f"}})()"
                            ),
                            "returnByValue": True,
                        },
                        internal=True,
                        timeout=min(5.0, max(0.5, deadline - time.monotonic())),
                    )
                    if canvas_res.get("exceptionDetails"):
                        merged_errors.append(
                            str(
                                (
                                    canvas_res["exceptionDetails"].get("exception")
                                    or {}
                                ).get("description")
                                or "canvas.toDataURL failed"
                            )
                        )
                    else:
                        data_url = (canvas_res.get("result") or {}).get("value")
                        prefix = "data:image/png;base64,"
                        if isinstance(data_url, str) and data_url.startswith(prefix):
                            png = base64.b64decode(data_url[len(prefix) :])
                        else:
                            merged_errors.append(
                                f"canvas selector {canvas!r} did not return a PNG data URL"
                            )
                except Exception as exc:  # noqa: BLE001
                    merged_errors.append(f"canvas read failed: {type(exc).__name__}: {exc}")
            else:
                try:
                    png = bytes(session.screenshot() or b"")
                except Exception as exc:
                    raise _BrowserUnavailableError(
                        f"screenshot failed: {type(exc).__name__}: {exc}"
                    ) from exc

            return RenderedPage(
                png=png,
                finished=True,
                errors=tuple(merged_errors),
                unavailable=False,
            )
        finally:
            try:
                session.close()
            except Exception:
                logger.warning("page_render: error closing Chromium session", exc_info=True)


def render_page(
    html: str,
    *,
    width: int = 1280,
    height: int = 800,
    seed: int = 0,
    deadline_seconds: float = 90.0,
    ready: str | None = None,
    webgl: bool = False,
    canvas: str | None = None,
    _session_factory: Callable[..., Any] | None = None,
) -> RenderedPage:
    """Render untrusted HTML/SVG/JS in an isolated, offline Chromium session and return PNG bytes.

    Retries browser startup/transport failures twice (3 total attempts) before returning
    ``RenderedPage(png=b"", finished=False, errors=(...,), unavailable=True)``.
    """
    factory = _session_factory or _make_browser_session
    last_err = ""
    for attempt in range(_MAX_BROWSER_ATTEMPTS):
        try:
            return _render_once(
                html,
                width=max(1, int(width)),
                height=max(1, int(height)),
                seed=int(seed),
                deadline_seconds=float(deadline_seconds),
                ready=ready,
                webgl=bool(webgl),
                canvas=canvas,
                session_factory=factory,
            )
        except _BrowserUnavailableError as exc:
            last_err = str(exc)
            logger.warning(
                "page_render attempt %d/%d browser unavailable: %s",
                attempt + 1,
                _MAX_BROWSER_ATTEMPTS,
                last_err,
            )
    return RenderedPage(
        png=b"",
        finished=False,
        errors=(last_err,) if last_err else ("browser unavailable",),
        unavailable=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fi.alk.harness.page_render",
        description="Render an offline HTML/SVG document to PNG via isolated Chromium.",
    )
    parser.add_argument("input_html", type=Path, help="Input HTML file path.")
    parser.add_argument("output_png", type=Path, help="Destination PNG file path.")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=800)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--deadline", type=float, default=90.0)
    parser.add_argument("--ready", type=str, default=None)
    parser.add_argument("--webgl", action="store_true")
    parser.add_argument("--canvas", type=str, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    html = args.input_html.read_text(encoding="utf-8")
    result = render_page(
        html,
        width=args.width,
        height=args.height,
        seed=args.seed,
        deadline_seconds=args.deadline,
        ready=args.ready,
        webgl=args.webgl,
        canvas=args.canvas,
    )
    if result.unavailable:
        for err in result.errors:
            print(f"page_render unavailable: {err}", file=sys.stderr)
        return 2
    if result.png:
        args.output_png.parent.mkdir(parents=True, exist_ok=True)
        args.output_png.write_bytes(result.png)
    if not result.finished or result.errors or not result.png:
        for err in result.errors:
            print(f"page_render error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
