"""Tests for Wave 1 DOM Readback in ``fi.alk.harness.page_render``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import page_render
from fi.alk.harness.browser_door import find_chromium
from fi.alk.harness.cdp_transport import _CdpProtocolError
from fi.alk.harness.page_render import (
    DOM_GT_READBACK_JS,
    PageRenderError,
    RenderedPage,
    extract_dom_gt_readback,
    render_page,
)

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

_MACOS_CHROMIUM_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _discover_test_chromium() -> str | None:
    try:
        return find_chromium()
    except FileNotFoundError:
        pass
    for candidate in _MACOS_CHROMIUM_CANDIDATES:
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


_TEST_CHROMIUM = _discover_test_chromium()


@pytest.fixture
def live_chromium(monkeypatch: pytest.MonkeyPatch) -> str:
    if _TEST_CHROMIUM is None:
        pytest.skip("No Chromium/Chrome binary available on host")
    monkeypatch.setenv("ALK_CHROMIUM", _TEST_CHROMIUM)
    return _TEST_CHROMIUM


class _RecordingSession:
    """Deterministic fake session to verify call ordering, proxy isolation, and error handling."""

    def __init__(
        self,
        work_dir: Path,
        *,
        width: int,
        height: int,
        proxy_url: str,
        extra_args: tuple[str, ...],
        start_timeout: float,
        readback_response: dict[str, Any] | None = None,
        readback_exc: Exception | None = None,
    ) -> None:
        self.work_dir = work_dir
        self.width = width
        self.height = height
        self.proxy_url = proxy_url
        self.extra_args = tuple(extra_args)
        self.start_timeout = start_timeout
        self.readback_response = readback_response
        self.readback_exc = readback_exc
        self.closed = False
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def close(self) -> None:
        self.closed = True
        self.events.append("close")

    def evaluate(self, script: str, *, internal: bool = True) -> Any:
        self.events.append("evaluate:bootstrap")
        return None

    def screenshot(self) -> bytes:
        self.events.append("screenshot")
        return _PNG_1X1

    def cdp_call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        internal: bool = True,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        if method == "Page.getFrameTree":
            self.events.append("cdp:Page.getFrameTree")
            return {"frameTree": {"frame": {"id": "frame-1"}}}
        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            if "__alkReadbackTarget" in expr:
                self.events.append("cdp:readback")
                if self.readback_exc is not None:
                    raise self.readback_exc
                return (
                    self.readback_response
                    if self.readback_response is not None
                    else {"result": {"value": {"ok": True}}}
                )
            if "__alkRenderErrors" in expr:
                self.events.append("cdp:errors")
                return {"result": {"value": []}}
            if "document.fonts" in expr:
                self.events.append("cdp:fonts_and_paint")
                return {"result": {"value": True}}
            if "Boolean(" in expr:
                self.events.append("cdp:ready_predicate")
                return {"result": {"value": True}}
            self.events.append("cdp:Runtime.evaluate")
            return {"result": {"value": True}}
        self.events.append(f"cdp:{method}")
        return {}


# --- Unit tests (fast, deterministic, mock-free of browser startup) -----------------------------


def test_rendered_page_readback_backward_compatible() -> None:
    positional = RenderedPage(_PNG_1X1, True, (), False)
    assert positional.readback is None

    keyword = RenderedPage(png=_PNG_1X1, finished=True, errors=(), unavailable=False)
    assert keyword.readback is None

    with_rb = RenderedPage(
        png=_PNG_1X1, finished=True, errors=(), unavailable=False, readback={"k": 1}
    )
    assert with_rb.readback == {"k": 1}


def test_readback_none_leaves_readback_none_and_skips_readback_eval() -> None:
    sessions: list[_RecordingSession] = []

    def _factory(work_dir: Path, **kwargs: Any) -> _RecordingSession:
        sess = _RecordingSession(work_dir, **kwargs)
        sessions.append(sess)
        return sess

    res = render_page("<html><body>ok</body></html>", _session_factory=_factory)
    assert res.finished is True
    assert res.unavailable is False
    assert res.readback is None
    assert res.png == _PNG_1X1
    assert len(sessions) == 1
    assert sessions[0].closed is True
    assert "cdp:readback" not in sessions[0].events
    assert "cdp:fonts_and_paint" in sessions[0].events
    assert sessions[0].events.index("cdp:fonts_and_paint") < sessions[0].events.index("screenshot")


def test_readback_runs_after_fonts_and_ready_before_screenshot_with_closed_proxy() -> None:
    sessions: list[_RecordingSession] = []

    def _factory(work_dir: Path, **kwargs: Any) -> _RecordingSession:
        sess = _RecordingSession(
            work_dir,
            readback_response={"result": {"value": {"answer": 42}}},
            **kwargs,
        )
        sessions.append(sess)
        return sess

    res = render_page(
        "<html><body>ok</body></html>",
        ready="window.__done === true",
        readback="() => ({ answer: 42 })",
        _session_factory=_factory,
    )
    assert res.finished is True
    assert res.readback == {"answer": 42}
    assert res.png == _PNG_1X1
    assert len(sessions) == 1
    sess = sessions[0]
    assert sess.closed is True
    assert sess.proxy_url.startswith("http://127.0.0.1:")
    assert (
        sess.events.index("cdp:ready_predicate")
        < sess.events.index("cdp:fonts_and_paint")
        < sess.events.index("cdp:readback")
        < sess.events.index("screenshot")
    )


def test_readback_js_error_raises_page_render_error_loudly_without_retry_and_closes_session() -> None:
    sessions: list[_RecordingSession] = []

    def _factory(work_dir: Path, **kwargs: Any) -> _RecordingSession:
        sess = _RecordingSession(
            work_dir,
            readback_response={
                "exceptionDetails": {
                    "text": "Uncaught (in promise)",
                    "exception": {"description": "ReferenceError: missingVar is not defined"},
                }
            },
            **kwargs,
        )
        sessions.append(sess)
        return sess

    with pytest.raises(PageRenderError, match="missingVar is not defined"):
        render_page(
            "<html><body>ok</body></html>",
            readback="() => missingVar.foo",
            _session_factory=_factory,
        )
    # Must fail loudly on attempt 1 (no 3x browser-unavailable retries) and close session.
    assert len(sessions) == 1
    assert sessions[0].closed is True


def test_readback_protocol_and_unserializable_errors_raise_page_render_error() -> None:
    def _proto_factory(work_dir: Path, **kwargs: Any) -> _RecordingSession:
        return _RecordingSession(
            work_dir,
            readback_exc=_CdpProtocolError(
                "Runtime.evaluate", {"code": -32000, "message": "Object reference chain is too long"}
            ),
            **kwargs,
        )

    with pytest.raises(PageRenderError, match="Object reference chain is too long"):
        render_page(
            "<html><body>ok</body></html>",
            readback="() => window",
            _session_factory=_proto_factory,
        )

    def _nan_factory(work_dir: Path, **kwargs: Any) -> _RecordingSession:
        return _RecordingSession(
            work_dir,
            readback_response={"result": {"type": "number", "unserializableValue": "NaN"}},
            **kwargs,
        )

    with pytest.raises(PageRenderError, match="non-JSON-serializable"):
        render_page(
            "<html><body>ok</body></html>",
            readback="() => NaN",
            _session_factory=_nan_factory,
        )

    with pytest.raises(PageRenderError, match="non-empty"):
        render_page("<html></html>", readback="   ;  ", _session_factory=_nan_factory)


def test_extract_dom_gt_readback_validation_errors() -> None:
    no_rb = RenderedPage(png=_PNG_1X1, finished=True, errors=(), unavailable=False)
    with pytest.raises(PageRenderError, match="no readback payload"):
        extract_dom_gt_readback(no_rb)

    with pytest.raises(PageRenderError, match="elements"):
        extract_dom_gt_readback({"viewport": {}})

    with pytest.raises(PageRenderError, match="viewport"):
        extract_dom_gt_readback({"elements": []})

    with pytest.raises(TypeError):
        extract_dom_gt_readback(123)  # type: ignore[arg-type]


def test_cli_readback_out_and_error_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "in.html"
    out_png = tmp_path / "out.png"
    out_rb = tmp_path / "readback.json"
    src.write_text("<html><body>ok</body></html>", encoding="utf-8")

    seen_kwargs: dict[str, Any] = {}

    def _fake_render(*args: Any, **kwargs: Any) -> RenderedPage:
        seen_kwargs.update(kwargs)
        return RenderedPage(
            png=_PNG_1X1,
            finished=True,
            errors=(),
            unavailable=False,
            readback={"elements": [], "viewport": {"width": 1280}},
        )

    monkeypatch.setattr(page_render, "render_page", _fake_render)
    rc = page_render.main(
        [str(src), str(out_png), "--readback-dom-gt", "--readback-out", str(out_rb)]
    )
    assert rc == 0
    assert seen_kwargs["readback"] == DOM_GT_READBACK_JS
    assert json.loads(out_rb.read_text(encoding="utf-8")) == {
        "elements": [],
        "viewport": {"width": 1280},
    }

    def _raising_render(*args: Any, **kwargs: Any) -> RenderedPage:
        raise PageRenderError("boom")

    monkeypatch.setattr(page_render, "render_page", _raising_render)
    assert page_render.main([str(src), str(out_png), "--readback", "() => x"]) == 1


# --- Live headless Chromium tests ---------------------------------------------------------------


def test_live_dom_gt_readback_text_transform_overflow_rects_and_visibility(
    live_chromium: str,
) -> None:
    html = """<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: monospace; font-size: 16px; line-height: 20px; background: #fff; }
  .upper {
    text-transform: uppercase;
    position: absolute;
    left: 40px;
    top: 30px;
    width: 220px;
    height: 36px;
  }
  .h-overflow {
    position: absolute;
    left: 40px;
    top: 90px;
    width: 60px;
    height: 24px;
    overflow: hidden;
    white-space: nowrap;
  }
  .v-overflow {
    position: absolute;
    left: 40px;
    top: 130px;
    width: 140px;
    height: 20px;
    overflow: hidden;
  }
  .fits {
    position: absolute;
    left: 40px;
    top: 170px;
    width: 300px;
    height: 40px;
    overflow: hidden;
  }
  .vis-hidden {
    visibility: hidden;
    position: absolute;
    left: 40px;
    top: 230px;
    width: 120px;
    height: 24px;
  }
  .disp-none {
    display: none;
  }
  .zero-box {
    position: absolute;
    left: 40px;
    top: 270px;
    width: 0;
    height: 0;
    overflow: hidden;
  }
</style>
</head>
<body>
  <div class="upper" data-gt="invoice_id" data-gt-role="header" data-gt-type="identifier">inv-2026-ab</div>
  <div class="h-overflow" data-gt="clipped_horizontal">This line is far too wide for sixty pixels</div>
  <div class="v-overflow" data-gt="clipped_vertical">Line one<br/>Line two<br/>Line three</div>
  <div class="fits" data-gt="total_amount" data-gt-type="currency">$1,234.56</div>
  <div class="vis-hidden" data-gt="hidden_field">secret</div>
  <div class="disp-none" data-gt="none_field">gone</div>
  <div class="zero-box" data-gt="zero_field">tiny</div>
</body>
</html>"""

    page = render_page(
        html,
        width=800,
        height=600,
        deadline_seconds=30.0,
        readback=DOM_GT_READBACK_JS,
    )
    assert page.unavailable is False
    assert page.finished is True
    assert page.errors == ()
    assert page.png.startswith(b"\x89PNG\r\n\x1a\n")
    assert isinstance(page.readback, dict)

    # extract_dom_gt_readback validates and returns the same normalized structure.
    rb = extract_dom_gt_readback(page)
    assert rb == page.readback

    vp = rb["viewport"]
    assert vp["width"] == 800
    assert vp["height"] > 0
    assert vp["scrollWidth"] >= vp["width"]
    assert vp["scrollHeight"] >= vp["height"]
    assert vp["devicePixelRatio"] >= 1

    by_key = {el["key"]: el for el in rb["elements"]}
    assert set(by_key) == {
        "invoice_id",
        "clipped_horizontal",
        "clipped_vertical",
        "total_amount",
        "hidden_field",
        "none_field",
        "zero_field",
    }

    # 1. CSS text-transform: uppercase reflected in innerText while textContent keeps raw DOM.
    inv = by_key["invoice_id"]
    assert inv["role"] == "header"
    assert inv["field_type"] == "identifier"
    assert inv["innerText"] == "INV-2026-AB"
    assert inv["textContent"] == "inv-2026-ab"
    assert inv["overflow"] is False
    assert inv["visible"] is True
    assert "monospace" in inv["fontFamily"].lower()
    assert inv["rect"]["x"] == pytest.approx(40, abs=1)
    assert inv["rect"]["y"] == pytest.approx(30, abs=1)
    assert inv["rect"]["width"] == pytest.approx(220, abs=1)
    assert inv["rect"]["height"] == pytest.approx(36, abs=1)

    # 2. Overflow detection: horizontal & vertical overflow -> True; fitting box -> False.
    assert by_key["clipped_horizontal"]["overflow"] is True
    assert by_key["clipped_horizontal"]["role"] == "field"
    assert by_key["clipped_horizontal"]["field_type"] == "string"
    assert by_key["clipped_vertical"]["overflow"] is True

    total = by_key["total_amount"]
    assert total["role"] == "field"
    assert total["field_type"] == "currency"
    assert total["innerText"] == "$1,234.56"
    assert total["overflow"] is False
    assert total["visible"] is True

    # 3. Bounding boxes of visible elements are accurate and inside the viewport.
    for key in ("invoice_id", "clipped_horizontal", "clipped_vertical", "total_amount"):
        r = by_key[key]["rect"]
        assert r["x"] >= 0
        assert r["y"] >= 0
        assert r["width"] > 0
        assert r["height"] > 0
        assert r["x"] + r["width"] <= vp["width"]
        assert r["y"] + r["height"] <= vp["height"]

    # 4. Hidden / display:none / zero-sized elements report visible=False.
    assert by_key["hidden_field"]["visible"] is False
    assert by_key["none_field"]["visible"] is False
    assert by_key["zero_field"]["visible"] is False


def test_live_extract_dom_gt_readback_from_html_and_readback_none(live_chromium: str) -> None:
    html = """<!doctype html>
<html>
<head><title>Receipt #99</title></head>
<body>
  <span data-gt="merchant" style="text-transform: uppercase;">acme coffee</span>
</body>
</html>"""

    # readback=None leaves RenderedPage.readback is None.
    plain = render_page(html, width=640, height=480, deadline_seconds=30.0)
    assert plain.finished is True
    assert plain.unavailable is False
    assert plain.readback is None
    assert plain.png.startswith(b"\x89PNG\r\n\x1a\n")

    # extract_dom_gt_readback(html) convenience path works end-to-end.
    rb = extract_dom_gt_readback(html, width=640, height=480, deadline_seconds=30.0)
    assert len(rb["elements"]) == 1
    assert rb["elements"][0]["key"] == "merchant"
    assert rb["elements"][0]["innerText"] == "ACME COFFEE"
    assert rb["elements"][0]["textContent"] == "acme coffee"


def test_live_readback_custom_expressions_ready_predicate_and_offline_egress(
    live_chromium: str,
) -> None:
    html = """<!doctype html>
<html>
<head><title>Async Ready Demo</title></head>
<body>
  <div id="status" data-gt="net_status">pending</div>
  <script>
    window.__ready = false;
    fetch("https://example.com/must-be-blocked")
      .then(() => {
        document.getElementById("status").textContent = "leaked";
        window.__ready = true;
      })
      .catch(() => {
        document.getElementById("status").textContent = "offline-blocked";
        window.__ready = true;
      });
  </script>
</body>
</html>"""

    page = render_page(
        html,
        width=640,
        height=480,
        deadline_seconds=30.0,
        ready="window.__ready === true",
        readback="async () => ({ title: document.title, status: document.getElementById('status').innerText })",
    )
    assert page.finished is True
    assert page.unavailable is False
    assert page.readback == {"title": "Async Ready Demo", "status": "offline-blocked"}

    # Plain JS expression (not wrapped in an arrow function) also works.
    expr_page = render_page(
        "<html><head><title>Plain Expr</title></head><body>hi</body></html>",
        width=400,
        height=300,
        deadline_seconds=30.0,
        readback="document.title;",
    )
    assert expr_page.finished is True
    assert expr_page.readback == "Plain Expr"


def test_live_readback_js_errors_raise_page_render_error(live_chromium: str) -> None:
    html = "<html><body><p>ok</p></body></html>"

    with pytest.raises(PageRenderError, match="kaboom"):
        render_page(
            html,
            width=400,
            height=300,
            deadline_seconds=30.0,
            readback='() => { throw new Error("kaboom"); }',
        )

    with pytest.raises(PageRenderError, match="SyntaxError"):
        render_page(
            html,
            width=400,
            height=300,
            deadline_seconds=30.0,
            readback="({ invalid syntax",
        )

    with pytest.raises(PageRenderError, match="non-JSON-serializable"):
        render_page(
            html,
            width=400,
            height=300,
            deadline_seconds=30.0,
            readback="() => NaN",
        )
