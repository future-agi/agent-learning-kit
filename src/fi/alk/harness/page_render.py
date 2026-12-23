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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .browser_door import BrowserSession
from .cdp_transport import _CdpProtocolError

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
    readback: Any = None


class PageRenderError(RuntimeError):
    """Raised when page rendering or DOM readback fails with a non-retryable error."""


class _BrowserUnavailableError(RuntimeError):
    """Raised internally when Chromium cannot start or its CDP pipe fails."""


DOM_GT_READBACK_JS: str = """() => {
  const vw = window.innerWidth || 0;
  const vh = window.innerHeight || 0;
  const nodes = Array.from(document.querySelectorAll("[data-gt], [data-gt-id]"));
  const elements = nodes.map((el) => {
    const r = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    const visible = (
      style.visibility !== "hidden"
      && style.display !== "none"
      && parseFloat(style.opacity || "1") > 0
      && r.width > 0
      && r.height > 0
    );
    const disabled = Boolean(el.disabled)
      || el.hasAttribute("disabled")
      || el.getAttribute("aria-disabled") === "true";
    const ariaDisabled = el.getAttribute("aria-disabled") === "true";
    const pointerNone = style.pointerEvents === "none";

    let centerHit = false;
    let visibleProbeCount = 0;
    let occludingId = null;

    if (visible && typeof document.elementFromPoint === "function" && vw > 0 && vh > 0) {
      const cx = r.x + r.width / 2;
      const cy = r.y + r.height / 2;
      const dx = Math.min(r.width * 0.2, 8);
      const dy = Math.min(r.height * 0.2, 8);
      const probes = [
        [cx, cy, true],
        [r.x + dx, r.y + dy, false],
        [r.x + r.width - dx, r.y + dy, false],
        [r.x + dx, r.y + r.height - dy, false],
        [r.x + r.width - dx, r.y + r.height - dy, false],
      ];
      for (const [px, py, isCenter] of probes) {
        if (px < 0 || py < 0 || px >= vw || py >= vh) {
          continue;
        }
        const hit = document.elementFromPoint(px, py);
        const matchesEl = Boolean(hit && (hit === el || el.contains(hit)));
        if (matchesEl) {
          visibleProbeCount += 1;
          if (isCenter) {
            centerHit = true;
          }
        } else if (hit && (isCenter || occludingId === null)) {
          const holder = hit.closest ? hit.closest("[data-gt-id], [data-gt], [id]") : null;
          occludingId = (holder && (
            holder.getAttribute("data-gt-id")
            || holder.getAttribute("data-gt")
            || holder.id
          )) || hit.id || (hit.tagName ? hit.tagName.toLowerCase() : "unknown");
        }
      }
    }

    const occluded = !visible || !centerHit || visibleProbeCount < 3;
    const clickable = visible && !occluded && !disabled && !pointerNone;
    const gtId = el.getAttribute("data-gt-id") || null;

    return {
      key: el.getAttribute("data-gt"),
      gt_id: gtId,
      role: el.getAttribute("data-gt-role") || "field",
      field_type: el.getAttribute("data-gt-type") || "string",
      innerText: el.innerText !== undefined ? el.innerText : (el.textContent || ""),
      textContent: el.textContent,
      rect: { x: r.x, y: r.y, width: r.width, height: r.height },
      overflow: (el.scrollWidth > el.clientWidth + 1) || (el.scrollHeight > el.clientHeight + 1),
      visible,
      fontFamily: style.fontFamily,
      fontSizePx: parseFloat(style.fontSize) || 0,
      center_hit: centerHit,
      visible_probe_count: visibleProbeCount,
      occluded,
      occluding_element_id: occluded ? occludingId : null,
      disabled,
      aria_disabled: ariaDisabled,
      clickable,
    };
  });
  const docEl = document.documentElement;
  return {
    elements,
    viewport: {
      width: vw,
      height: vh,
      scrollWidth: docEl ? docEl.scrollWidth : 0,
      scrollHeight: docEl ? docEl.scrollHeight : 0,
      devicePixelRatio: window.devicePixelRatio,
    },
  };
}"""

_FONTS_AND_PAINT_SETTLE_JS: str = (
    "new Promise((resolve) => {"
    "  const fonts = (document.fonts && document.fonts.ready)"
    "    ? document.fonts.ready.catch(() => undefined)"
    "    : Promise.resolve();"
    "  fonts.then(() => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))));"
    "})"
)


def _format_exception_details(details: Mapping[str, Any], default: str = "JS error") -> str:
    exc_obj = details.get("exception")
    if isinstance(exc_obj, Mapping):
        desc = exc_obj.get("description") or exc_obj.get("value")
        if desc:
            return str(desc)
    text = details.get("text")
    if text:
        return str(text)
    return default


def _build_readback_expression(readback: str) -> str:
    expr = readback.strip().rstrip(";").strip()
    if not expr:
        raise PageRenderError("readback JS expression must be non-empty")
    return (
        "(async () => {\n"
        "  const __alkReadbackTarget = (\n"
        f"{expr}\n"
        "  );\n"
        "  return typeof __alkReadbackTarget === 'function'\n"
        "    ? await __alkReadbackTarget()\n"
        "    : await __alkReadbackTarget;\n"
        "})()"
    )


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
    readback: str | None,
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
                                    "  const done = () => {"
                                    "    const fonts = (document.fonts && document.fonts.ready)"
                                    "      ? document.fonts.ready.catch(() => undefined)"
                                    "      : Promise.resolve();"
                                    "    fonts.then(() => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))));"
                                    "  };"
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

            # When a custom ready predicate was used, wait for document.fonts.ready and paint
            # settle before evaluating readback or capturing the screenshot.
            if ready is not None:
                try:
                    session.cdp_call(
                        "Runtime.evaluate",
                        {
                            "expression": _FONTS_AND_PAINT_SETTLE_JS,
                            "returnByValue": True,
                            "awaitPromise": True,
                        },
                        internal=True,
                        timeout=min(5.0, max(0.5, deadline - time.monotonic())),
                    )
                except TimeoutError:
                    logger.debug("page_render: fonts/paint settle timed out after ready predicate")
                except Exception as exc:
                    raise _BrowserUnavailableError(
                        f"settle failed: {type(exc).__name__}: {exc}"
                    ) from exc

            readback_value: Any = None
            if readback is not None:
                rb_expr = _build_readback_expression(readback)
                try:
                    rb_res = session.cdp_call(
                        "Runtime.evaluate",
                        {
                            "expression": rb_expr,
                            "returnByValue": True,
                            "awaitPromise": True,
                        },
                        internal=True,
                        timeout=min(15.0, max(0.5, deadline - time.monotonic())),
                    )
                except _CdpProtocolError as exc:
                    raise PageRenderError(f"readback evaluation failed: {exc}") from exc
                except TimeoutError as exc:
                    raise PageRenderError(f"readback evaluation timed out: {exc}") from exc
                except Exception as exc:
                    raise _BrowserUnavailableError(
                        f"readback transport failed: {type(exc).__name__}: {exc}"
                    ) from exc

                if rb_res.get("exceptionDetails"):
                    detail = _format_exception_details(
                        rb_res["exceptionDetails"], default="readback JS error"
                    )
                    raise PageRenderError(f"readback JS error: {detail}")

                result_obj = rb_res.get("result") or {}
                if "unserializableValue" in result_obj:
                    raise PageRenderError(
                        "readback returned non-JSON-serializable value: "
                        f"{result_obj['unserializableValue']!r}"
                    )
                readback_value = result_obj.get("value")
                try:
                    json.dumps(readback_value)
                except (TypeError, ValueError) as exc:
                    raise PageRenderError(
                        f"readback result is not JSON-serializable: {exc}"
                    ) from exc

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
                readback=readback_value,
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
    readback: str | None = None,
    _session_factory: Callable[..., Any] | None = None,
) -> RenderedPage:
    """Render untrusted HTML/SVG/JS in an isolated, offline Chromium session and return PNG bytes.

    When ``readback`` is provided (a JS expression or function string such as
    ``DOM_GT_READBACK_JS``), it is evaluated after ``document.fonts.ready`` / readiness and
    paint settle and before taking the screenshot, storing the JSON-serializable result in
    ``RenderedPage.readback``. Any JS error during readback raises ``PageRenderError``.

    Retries browser startup/transport failures twice (3 total attempts) before returning
    ``RenderedPage(png=b"", finished=False, errors=(...,), unavailable=True)``.
    """
    if readback is not None:
        _build_readback_expression(readback)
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
                readback=readback,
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


def _validate_dom_gt_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise PageRenderError(
            f"DOM GT readback payload must be a mapping, got {type(payload).__name__}"
        )
    raw_elements = payload.get("elements")
    raw_viewport = payload.get("viewport")
    if not isinstance(raw_elements, list):
        raise PageRenderError("DOM GT readback payload is missing 'elements' list")
    if not isinstance(raw_viewport, Mapping):
        raise PageRenderError("DOM GT readback payload is missing 'viewport' mapping")

    elements: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_elements):
        if not isinstance(item, Mapping):
            raise PageRenderError(f"DOM GT element[{idx}] must be a mapping")
        rect = item.get("rect")
        if not isinstance(rect, Mapping):
            raise PageRenderError(f"DOM GT element[{idx}] is missing 'rect' mapping")
        for coord in ("x", "y", "width", "height"):
            if coord not in rect or not isinstance(rect[coord], (int, float)):
                raise PageRenderError(
                    f"DOM GT element[{idx}].rect.{coord} must be numeric"
                )
        elem: dict[str, Any] = {
            "key": item.get("key"),
            "role": str(item.get("role") or "field"),
            "field_type": str(item.get("field_type") or "string"),
            "innerText": "" if item.get("innerText") is None else str(item.get("innerText")),
            "textContent": (
                "" if item.get("textContent") is None else str(item.get("textContent"))
            ),
            "rect": {
                "x": rect["x"],
                "y": rect["y"],
                "width": rect["width"],
                "height": rect["height"],
            },
            "overflow": bool(item.get("overflow", False)),
            "visible": bool(item.get("visible", False)),
            "fontFamily": str(item.get("fontFamily") or ""),
        }
        if "gt_id" in item:
            elem["gt_id"] = None if item["gt_id"] is None else str(item["gt_id"])
        if "fontSizePx" in item and isinstance(item["fontSizePx"], (int, float)):
            elem["fontSizePx"] = item["fontSizePx"]
        if "center_hit" in item:
            elem["center_hit"] = bool(item["center_hit"])
        if "visible_probe_count" in item and isinstance(item["visible_probe_count"], int):
            elem["visible_probe_count"] = item["visible_probe_count"]
        if "occluded" in item:
            elem["occluded"] = bool(item["occluded"])
        if "occluding_element_id" in item:
            elem["occluding_element_id"] = (
                None if item["occluding_element_id"] is None else str(item["occluding_element_id"])
            )
        if "disabled" in item:
            elem["disabled"] = bool(item["disabled"])
        if "aria_disabled" in item:
            elem["aria_disabled"] = bool(item["aria_disabled"])
        if "clickable" in item:
            elem["clickable"] = bool(item["clickable"])
        elements.append(elem)

    viewport: dict[str, Any] = {}
    for vp_key in ("width", "height", "scrollWidth", "scrollHeight", "devicePixelRatio"):
        val = raw_viewport.get(vp_key)
        if not isinstance(val, (int, float)):
            raise PageRenderError(f"DOM GT viewport.{vp_key} must be numeric")
        viewport[vp_key] = val

    return {"elements": elements, "viewport": viewport}


def extract_dom_gt_readback(
    target: str | RenderedPage | Mapping[str, Any],
    *,
    width: int = 1280,
    height: int = 800,
    seed: int = 0,
    deadline_seconds: float = 90.0,
    ready: str | None = None,
    webgl: bool = False,
    canvas: str | None = None,
    _session_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Extract and validate ``[data-gt]`` DOM ground-truth readback.

    Accepts either:
    - an HTML string (renders via ``render_page(..., readback=DOM_GT_READBACK_JS)``),
    - an already-rendered ``RenderedPage`` produced with ``readback=DOM_GT_READBACK_JS``, or
    - a raw readback mapping.

    Raises ``PageRenderError`` if rendering fails, the browser is unavailable, or the payload
    is missing or malformed.
    """
    if isinstance(target, str):
        rendered = render_page(
            target,
            width=width,
            height=height,
            seed=seed,
            deadline_seconds=deadline_seconds,
            ready=ready,
            webgl=webgl,
            canvas=canvas,
            readback=DOM_GT_READBACK_JS,
            _session_factory=_session_factory,
        )
        if rendered.unavailable:
            err = "; ".join(rendered.errors) or "browser unavailable"
            raise PageRenderError(f"DOM GT readback failed (browser unavailable): {err}")
        if not rendered.finished:
            err = "; ".join(rendered.errors) or "render did not finish"
            raise PageRenderError(f"DOM GT readback failed: {err}")
        return _validate_dom_gt_payload(rendered.readback)
    if isinstance(target, RenderedPage):
        if target.readback is None:
            raise PageRenderError("RenderedPage has no readback payload")
        return _validate_dom_gt_payload(target.readback)
    if isinstance(target, Mapping):
        return _validate_dom_gt_payload(target)
    raise TypeError(
        "extract_dom_gt_readback expects HTML str, RenderedPage, or Mapping; "
        f"got {type(target).__name__}"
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
    parser.add_argument("--readback", type=str, default=None)
    parser.add_argument(
        "--readback-dom-gt",
        action="store_true",
        help="Evaluate built-in DOM_GT_READBACK_JS instead of custom --readback expression.",
    )
    parser.add_argument(
        "--readback-out",
        type=Path,
        default=None,
        help="Optional JSON output file path for readback payload.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    html = args.input_html.read_text(encoding="utf-8")
    readback_expr = DOM_GT_READBACK_JS if args.readback_dom_gt else args.readback
    render_kwargs: dict[str, Any] = {
        "width": args.width,
        "height": args.height,
        "seed": args.seed,
        "deadline_seconds": args.deadline,
        "ready": args.ready,
        "webgl": args.webgl,
        "canvas": args.canvas,
    }
    if readback_expr is not None:
        render_kwargs["readback"] = readback_expr
    try:
        result = render_page(html, **render_kwargs)
    except PageRenderError as exc:
        print(f"page_render error: {exc}", file=sys.stderr)
        return 1
    if result.unavailable:
        for err in result.errors:
            print(f"page_render unavailable: {err}", file=sys.stderr)
        return 2
    if result.png:
        args.output_png.parent.mkdir(parents=True, exist_ok=True)
        args.output_png.write_bytes(result.png)
    if args.readback_out is not None and result.readback is not None:
        args.readback_out.parent.mkdir(parents=True, exist_ok=True)
        args.readback_out.write_text(
            json.dumps(result.readback, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    if not result.finished or result.errors or not result.png:
        for err in result.errors:
            print(f"page_render error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
