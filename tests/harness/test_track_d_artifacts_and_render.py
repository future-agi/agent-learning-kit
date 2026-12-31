"""Track D tests for A-D3 (native document capture, SVG parser, privacy, grading) & A-D4 (page renderer)."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import page_render
from fi.alk.harness.cua_rl_lane import CuaEpisode
from fi.alk.harness.page_render import RenderedPage, render_page
from fi.alk.harness.run.grade import evaluate_surface_verifiers, grade_surface
from fi.alk.harness.scenario import Scenario, SurfaceTask
from fi.alk.harness.surface_artifacts import (
    DESIGN_DOCUMENT_SCHEMA,
    MAX_DOCUMENT_BYTES,
    MAX_PNG_BYTES,
    SurfaceArtifacts,
    capture_document,
    parse_svg,
)
from fi.alk.harness.terminal_verdict import Status, reward_for

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


# --- A-D4: Standalone page renderer tests -------------------------------------------------------


class _FakeRenderSession:
    def __init__(
        self,
        work_dir: Path,
        *,
        width: int,
        height: int,
        proxy_url: str,
        extra_args: tuple[str, ...],
        start_timeout: float,
        fail_start: bool = False,
        js_errors: list[str] | None = None,
        canvas_png: bytes | None = None,
        timeout_ready: bool = False,
    ) -> None:
        self.work_dir = work_dir
        self.width = width
        self.height = height
        self.proxy_url = proxy_url
        self.extra_args = tuple(extra_args)
        self.start_timeout = start_timeout
        self.fail_start = fail_start
        self.js_errors = list(js_errors or [])
        self.canvas_png = canvas_png
        self.timeout_ready = timeout_ready
        self.started = False
        self.closed = False
        self.cdp_calls: list[tuple[str, dict[str, Any]]] = []
        self.eval_scripts: list[str] = []

    def start(self) -> None:
        if self.fail_start:
            raise RuntimeError("chromium failed to start")
        self.started = True

    def close(self) -> None:
        self.closed = True

    def evaluate(self, script: str, *, internal: bool = True) -> Any:
        self.eval_scripts.append(script)
        return None

    def screenshot(self) -> bytes:
        return _PNG_1X1

    def cdp_call(
        self, method: str, params: dict[str, Any], *, internal: bool = True, timeout: float = 15.0
    ) -> dict[str, Any]:
        self.cdp_calls.append((method, dict(params)))
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "frame-main"}}}
        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            if "__alkRenderErrors" in expr:
                return {"result": {"value": list(self.js_errors)}}
            if "toDataURL" in expr:
                if self.canvas_png is None:
                    return {"result": {"value": None}}
                b64 = base64.b64encode(self.canvas_png).decode("ascii")
                return {"result": {"value": f"data:image/png;base64,{b64}"}}
            if self.timeout_ready:
                raise TimeoutError("infinite loop")
            return {"result": {"value": True}}
        return {}


def test_page_render_webgl_seeded_proxy_canvas_and_cleanup() -> None:
    created: list[_FakeRenderSession] = []

    def _factory(work_dir: Path, **kwargs: Any) -> _FakeRenderSession:
        sess = _FakeRenderSession(work_dir, canvas_png=_PNG_1X1, **kwargs)
        created.append(sess)
        return sess

    res = render_page(
        "<html><body><canvas id='gl'></canvas></body></html>",
        width=640,
        height=480,
        seed=42,
        webgl=True,
        canvas="#gl",
        _session_factory=_factory,
    )
    assert res.unavailable is False
    assert res.finished is True
    assert res.errors == ()
    assert res.png == _PNG_1X1
    assert len(created) == 1
    sess = created[0]
    assert sess.closed is True
    assert sess.proxy_url.startswith("http://127.0.0.1:")
    assert "--use-angle=swiftshader" in sess.extra_args
    assert "--enable-webgl" in sess.extra_args
    # Seeded Math.random injected before Page.setDocumentContent
    methods = [m for m, _ in sess.cdp_calls]
    assert methods.index("Page.addScriptToEvaluateOnNewDocument") < methods.index(
        "Page.setDocumentContent"
    )
    assert any("42" in s and "Math" in s for s in sess.eval_scripts)


def test_page_render_retries_twice_before_unavailable() -> None:
    attempts = 0

    def _always_fail(work_dir: Path, **kwargs: Any) -> _FakeRenderSession:
        nonlocal attempts
        attempts += 1
        return _FakeRenderSession(work_dir, fail_start=True, **kwargs)

    res = render_page("<html></html>", _session_factory=_always_fail)
    assert attempts == 3
    assert res.unavailable is True
    assert res.finished is False
    assert res.png == b""


def test_page_render_cli_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "in.html"
    out = tmp_path / "out.png"
    src.write_text("<html><body>ok</body></html>", encoding="utf-8")

    monkeypatch.setattr(
        page_render,
        "render_page",
        lambda *a, **kw: RenderedPage(png=_PNG_1X1, finished=True, errors=(), unavailable=False),
    )
    assert page_render.main([str(src), str(out)]) == 0
    assert out.read_bytes() == _PNG_1X1

    monkeypatch.setattr(
        page_render,
        "render_page",
        lambda *a, **kw: RenderedPage(
            png=b"", finished=True, errors=("ReferenceError: boom",), unavailable=False
        ),
    )
    assert page_render.main([str(src), str(out)]) == 1

    monkeypatch.setattr(
        page_render,
        "render_page",
        lambda *a, **kw: RenderedPage(
            png=b"", finished=False, errors=("no chromium",), unavailable=True
        ),
    )
    assert page_render.main([str(src), str(out)]) == 2


# --- A-D3: Native document capture situation table & SVG parsing --------------------------------


class _FakeWorld:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def state(self) -> dict[str, Any]:
        return {"design_documents": list(self._rows)}


class _FakeBrowserPending:
    def __init__(self, pending_seq: list[str], screenshot: bytes = _PNG_1X1) -> None:
        self._seq = list(pending_seq)
        self._png = screenshot

    def screenshot(self) -> bytes:
        return self._png

    def evaluate_isolated(self, expr: str) -> Any:
        if len(self._seq) > 1:
            return self._seq.pop(0)
        return self._seq[0] if self._seq else "0"


class _FakeDesktop:
    def __init__(
        self, workspace_dir: Path, *, exit_status: int | None = None
    ) -> None:
        self.workspace_dir = workspace_dir
        self._exit_status = exit_status
        self.actions: list[dict[str, Any]] = []

    def screenshot(self) -> bytes:
        return _PNG_1X1

    def app_exit_status(self) -> int | None:
        return self._exit_status

    def execute_action(
        self, payload: dict[str, Any], **_kwargs: Any
    ) -> dict[str, Any]:
        self.actions.append(dict(payload))
        return {"ok": True}


def test_capture_document_world_table_situations(tmp_path: Path) -> None:
    doc = {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "source": {"kind": "world_table", "app": "figma", "version": "1.0"},
        "width": 1080,
        "height": 1080,
        "background": "#ffffff",
        "elements": [
            {"id": "e1", "kind": "shape", "x": 10, "y": 20, "width": 100, "height": 50}
        ],
        "skipped": [],
    }

    # 1. Valid saved row (pending flips 1 -> 0) + render_fn produces render.png
    arts = capture_document(
        {"kind": "world_table", "table": "design_documents", "where": {"task_id": "t1"}},
        world=_FakeWorld([{"task_id": "t1", "document_json": json.dumps(doc)}]),
        browser=_FakeBrowserPending(["1", "0"]),
        desktop=None,
        output=tmp_path / "case1",
        render_fn=lambda html, **kw: RenderedPage(
            png=_PNG_1X1, finished=True, errors=(), unavailable=False
        ),
    )
    assert arts.problem == ""
    assert arts.document is not None
    assert len(arts.document["elements"]) == 1
    roles = {f.role for f in arts.files}
    assert {"document", "final_screen", "render"} <= roles

    # 2. Empty canvas (no matching row) -> measured empty document, NOT problem!
    arts_empty = capture_document(
        {"kind": "world_table", "table": "design_documents", "where": {"task_id": "t2"}},
        world=_FakeWorld([]),
        browser=_FakeBrowserPending(["0"]),
        desktop=None,
        output=tmp_path / "case2",
    )
    assert arts_empty.problem == ""
    assert arts_empty.document is not None
    assert arts_empty.document["elements"] == []

    # 3. Save still in flight after timeout -> problem set (unmeasured!)
    arts_pending = capture_document(
        {
            "kind": "world_table",
            "table": "design_documents",
            "pending_timeout_seconds": 0.05,
        },
        world=_FakeWorld([]),
        browser=_FakeBrowserPending(["1"]),
        desktop=None,
        output=tmp_path / "case3",
    )
    assert "pending" in arts_pending.problem

    # 4. Oversized document (> 256 KB) -> problem set
    huge_doc = {**doc, "elements": [{"id": f"e{i}", "kind": "text", "text": "x" * 2000} for i in range(200)]}
    arts_big = capture_document(
        {"kind": "world_table"},
        world=_FakeWorld([{"task_id": "t1", "document_json": json.dumps(huge_doc)}]),
        browser=_FakeBrowserPending(["0"]),
        desktop=None,
        output=tmp_path / "case4",
    )
    assert str(MAX_DOCUMENT_BYTES) in arts_big.problem

    # 5. Oversized PNG (> 5 MB) -> problem set
    arts_big_png = capture_document(
        {"kind": "world_table"},
        world=_FakeWorld([]),
        browser=_FakeBrowserPending(["0"], screenshot=b"0" * (MAX_PNG_BYTES + 1)),
        desktop=None,
        output=tmp_path / "case5",
    )
    assert str(MAX_PNG_BYTES) in arts_big_png.problem


def test_parse_svg_and_svg_file_capture_situations(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "logo.png").write_bytes(_PNG_1X1)

    svg = """<?xml version="1.0" encoding="UTF-8"?>
    <svg xmlns="http://www.w3.org/2000/svg" width="800" height="600" viewBox="0 0 800 600">
      <rect id="background" x="0" y="0" width="800" height="600" fill="#f8fafc"/>
      <g transform="translate(100, 50)">
        <rect id="box1" x="10" y="20" width="200" height="100" transform="rotate(45 110 70)" fill="#2563eb"/>
        <circle id="dot1" cx="50" cy="50" r="25" transform="scale(-1, 1)" fill="#10b981"/>
        <text id="lbl1" x="20" y="180" style="font-size:32px;font-family:Inter;fill:#0f172a">
          <tspan>Hello</tspan><tspan>World</tspan>
        </text>
      </g>
      <image id="ok_img" x="10" y="10" width="64" height="64" href="logo.png"/>
      <image id="evil_http" x="0" y="0" width="10" height="10" href="https://evil.example/a.png"/>
      <image id="evil_escape" x="0" y="0" width="10" height="10" href="/etc/passwd"/>
      <path d="M 0 0 L 10 10"/>
    </svg>"""
    parsed = parse_svg(svg, workspace_dir=ws, app="inkscape", version="1.2.2")
    assert parsed["schema_version"] == DESIGN_DOCUMENT_SCHEMA
    assert parsed["background"] == "#f8fafc"
    by_id = {e["id"]: e for e in parsed["elements"]}
    assert set(by_id) == {"box1", "dot1", "lbl1", "ok_img"}
    assert by_id["box1"]["angle"] == pytest.approx(45.0, abs=0.1)
    assert by_id["dot1"]["flip_x"] is True
    assert by_id["lbl1"]["text"] == "Hello\nWorld"
    assert by_id["ok_img"]["asset_id"] == "logo.png"
    skipped = {s["tag"]: s["count"] for s in parsed["skipped"]}
    assert skipped["external_image"] == 2
    assert skipped["path"] == 1

    # XXE entity attack must be blocked by defusedxml
    from defusedxml import DefusedXmlException

    xxe_svg = '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg><text>&xxe;</text></svg>'
    with pytest.raises((DefusedXmlException, ValueError)):
        parse_svg(xxe_svg, workspace_dir=ws)

    # Situation: Inkscape crashed by signal (-11) -> problem set (unmeasured!)
    (ws / "design.svg").write_text(svg, encoding="utf-8")
    arts_crash = capture_document(
        {"kind": "svg_file", "path": "design.svg"},
        world=None,
        browser=None,
        desktop=_FakeDesktop(ws, exit_status=-11),
        output=tmp_path / "svg_crash",
    )
    assert "crashed with signal 11" in arts_crash.problem

    # Situation: agent closed app cleanly (0) -> measured on last saved SVG!
    arts_clean_quit = capture_document(
        {"kind": "svg_file", "path": "design.svg"},
        world=None,
        browser=None,
        desktop=_FakeDesktop(ws, exit_status=0),
        output=tmp_path / "svg_quit",
    )
    assert arts_clean_quit.problem == ""
    assert arts_clean_quit.document is not None
    assert len(arts_clean_quit.document["elements"]) == 4

    # Situation: agent deleted design.svg -> measured as empty document!
    (ws / "design.svg").unlink()
    arts_deleted = capture_document(
        {"kind": "svg_file", "path": "design.svg", "trigger_save": False},
        world=None,
        browser=None,
        desktop=_FakeDesktop(ws, exit_status=0),
        output=tmp_path / "svg_del",
    )
    assert arts_deleted.problem == ""
    assert arts_deleted.document is not None
    assert arts_deleted.document["elements"] == []

    # Situation: corrupt SVG XML -> problem set (unmeasured!)
    (ws / "design.svg").write_text("<svg><unclosed>", encoding="utf-8")
    arts_bad_xml = capture_document(
        {"kind": "svg_file", "path": "design.svg", "trigger_save": False},
        world=None,
        browser=None,
        desktop=_FakeDesktop(ws, exit_status=0),
        output=tmp_path / "svg_bad",
    )
    assert "SVG parse failed" in arts_bad_xml.problem


# --- A-D3 / D4: document_verifier measures valid docs & stays fail-closed + Privacy check -------


def test_document_verifier_measures_and_a_broken_render_is_unmeasured_never_pass(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.surface_artifacts import ArtifactFile

    ref_doc = {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "source": {"kind": "world_table", "app": "figma", "version": "1.0"},
        "width": 1080,
        "height": 1080,
        "background": "#0f172a",
        "elements": [
            {
                "id": "e1",
                "kind": "shape",
                "shape": "rect",
                "x": 80,
                "y": 90,
                "width": 920,
                "height": 220,
                "angle": 0,
                "opacity": 1.0,
                "fill": "#1e3a8a",
            },
            {
                "id": "e2",
                "kind": "text",
                "x": 120,
                "y": 140,
                "width": 760,
                "height": 84,
                "angle": 0,
                "opacity": 1.0,
                "fill": "#f8fafc",
                "text": "OPEN SOURCE SUMMIT",
                "font_family": "sans-serif",
                "font_size": 64,
            },
        ],
        "skipped": [],
    }
    st = SurfaceTask(
        category="core_workflow",
        document={"kind": "world_table"},
        verifiers=["document"],
        verifier_specs=[{"name": "design_doc", "kind": "document"}],
    )

    # 1. Valid sealed DesignWorld document matching reference -> measured=True, passed=True, score=1.0
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    doc_bytes = json.dumps(ref_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    (valid_dir / "document.json").write_bytes(doc_bytes)
    arts_ok = SurfaceArtifacts(
        document=ref_doc,
        files=(
            ArtifactFile(
                role="document",
                path="document.json",
                media_type="application/json",
                sha256=hashlib.sha256(doc_bytes).hexdigest(),
                size=len(doc_bytes),
            ),
        ),
        root=valid_dir,
        problem="",
    )
    world_state: dict[str, Any] = {}
    sg_ok = grade_surface(
        st,
        world_state=world_state,
        surface_artifacts=arts_ok,
        reference_document=ref_doc,
    )
    ver_ok = sg_ok.report["verifiers"][0]
    assert ver_ok["kind"] == "document"
    assert ver_ok["measured"] is True
    assert ver_ok["passed"] is True
    assert ver_ok["score"] == pytest.approx(1.0, abs=1e-4)
    assert sg_ok.evaluations[0].score == pytest.approx(1.0, abs=1e-4)
    doc_grade = world_state["episode"]["document_grade"]
    assert doc_grade["reward_version"] == "v1"
    assert doc_grade["editor"] == "figma"
    assert len(doc_grade["elements"]) == 2

    # 2. Missing reference -> fail-closed (measured=False, passed=False, no score)
    sg_no_ref = grade_surface(st, surface_artifacts=arts_ok, reference_document=None)
    ver_no_ref = sg_no_ref.report["verifiers"][0]
    assert ver_no_ref["measured"] is False
    assert ver_no_ref["passed"] is False
    assert "score" not in ver_no_ref

    # 3. Missing surface_artifacts -> fail-closed
    sg_no_arts = grade_surface(st, surface_artifacts=None, reference_document=ref_doc)
    ver_no_arts = sg_no_arts.report["verifiers"][0]
    assert ver_no_arts["measured"] is False
    assert ver_no_arts["passed"] is False

    # 4. Broken/corrupt render PNG -> fail-closed (measured=False, passed=False, NEVER a pass!)
    bad_render_dir = tmp_path / "bad_render"
    bad_render_dir.mkdir()
    (bad_render_dir / "document.json").write_bytes(doc_bytes)
    bad_png = b"not-a-valid-png-payload"
    (bad_render_dir / "render.png").write_bytes(bad_png)
    arts_bad_render = SurfaceArtifacts(
        document=ref_doc,
        files=(
            ArtifactFile(
                role="document",
                path="document.json",
                media_type="application/json",
                sha256=hashlib.sha256(doc_bytes).hexdigest(),
                size=len(doc_bytes),
            ),
            ArtifactFile(
                role="render",
                path="render.png",
                media_type="image/png",
                sha256=hashlib.sha256(bad_png).hexdigest(),
                size=len(bad_png),
            ),
        ),
        root=bad_render_dir,
        problem="",
    )
    sg_bad_render = grade_surface(
        st, surface_artifacts=arts_bad_render, reference_document=ref_doc
    )
    ver_bad_render = sg_bad_render.report["verifiers"][0]
    assert ver_bad_render["measured"] is False
    assert ver_bad_render["passed"] is False
    assert "unreadable render" in ver_bad_render["reason"]
    assert sg_bad_render.evaluations[0].score is None

    # 5. Forged document.json digest mismatch -> fail-closed
    arts_bad_digest = SurfaceArtifacts(
        document=ref_doc,
        files=(
            ArtifactFile(
                role="document",
                path="document.json",
                media_type="application/json",
                sha256="0" * 64,
                size=len(doc_bytes),
            ),
        ),
        root=valid_dir,
        problem="",
    )
    sg_bad_digest = grade_surface(
        st, surface_artifacts=arts_bad_digest, reference_document=ref_doc
    )
    ver_bad_digest = sg_bad_digest.report["verifiers"][0]
    assert ver_bad_digest["measured"] is False
    assert ver_bad_digest["passed"] is False
    assert "digest mismatch" in ver_bad_digest["reason"]

    # 6. Dict-form surface_task with document + visual and NO document check is still refused
    with pytest.raises(ValueError, match="document check"):
        evaluate_surface_verifiers(
            {
                "document": {"kind": "world_table"},
                "verifiers": ["visual"],
                "verifier_specs": [{"name": "v", "kind": "visual"}],
            }
        )


def test_cua_episode_privacy_never_leaks_reference_or_artifact_paths_to_trainer(
    tmp_path: Path,
) -> None:
    secret_doc = {
        "schema_version": DESIGN_DOCUMENT_SCHEMA,
        "width": 1080,
        "height": 1080,
        "background": "#123456",
        "elements": [
            {
                "id": "secret_el_999",
                "kind": "text",
                "x": 777,
                "y": 888,
                "width": 200,
                "height": 50,
                "text": "SUPER_SECRET_REFERENCE_TEXT_XYZ",
            }
        ],
        "skipped": [],
    }
    secret_hash = hashlib.sha256(
        json.dumps(secret_doc, sort_keys=True).encode("utf-8")
    ).hexdigest()

    class _Browser:
        width = 1280
        height = 800

        def screenshot(self) -> bytes:
            return _PNG_1X1

        def evaluate_isolated(self, expr: str) -> str:
            return "0"

        def cdp_call(self, method: str, params: dict[str, Any], *, internal: bool = True) -> dict[str, Any]:
            return {}

    class _World:
        def __init__(self) -> None:
            self.browser_session = _Browser()
            self.calls: list[Any] = []

        def state(self) -> dict[str, Any]:
            return {"design_documents": []}

    st = SurfaceTask(
        category="core_workflow",
        observation="screenshot",
        document={"kind": "world_table", "table": "design_documents"},
        verifiers=["document"],
        verifier_specs=[{"name": "design_doc", "kind": "document"}],
    )
    sc = Scenario(
        name="privacy_test",
        instruction="Recreate the target design.",
        surface_task=st,
        solution=[
            {
                "tool": "design_save",
                "arguments": {"task_id": "t1", "expected_version": 0, "document": secret_doc},
            }
        ],
    )
    ep = CuaEpisode(
        episode_id="ep-priv",
        scenario=sc,
        world=_World(),
        mode="browser",
        trajectory_dir=tmp_path / "traj",
        run_setup=False,
        reference_png=_PNG_1X1,
    )
    obs = ep.observe()
    step_rec = ep.step(action_id="a1", tool="browser_click", arguments={"x": 50, "y": 50})
    decision = ep.grade()
    # With document_verifier installed, an empty submitted canvas is measured as a real failure (0.0), not unmeasured
    assert decision.status is Status.FAILED
    assert decision.graded is True
    assert reward_for(decision) == 0.0

    traj = ep.trajectory()
    trainer_visible = json.dumps(
        {
            "prompt": obs.prompt,
            "obs_blocks": obs.blocks,
            "step_output": step_rec.public.output,
            "step_blocks": step_rec.public.blocks,
            "trajectory": traj,
        },
        default=str,
    )
    assert "SUPER_SECRET_REFERENCE_TEXT_XYZ" not in trainer_visible
    assert "secret_el_999" not in trainer_visible
    assert secret_hash not in trainer_visible
    assert "document.json" not in trainer_visible
    assert "artifacts" not in trainer_visible
    assert "document verifier not installed" not in trainer_visible

    # P2-D6: Reference coordinates and background also absent from serialized terminal status!
    from dataclasses import asdict

    terminal_status_json = json.dumps(
        {
            "decision": asdict(decision),
            "reward": reward_for(decision),
        },
        default=str,
    )
    for secret_token in ("SUPER_SECRET_REFERENCE_TEXT_XYZ", "secret_el_999", "777", "888", "#123456"):
        assert secret_token not in terminal_status_json
        assert secret_token not in trainer_visible


def test_p2_d3_wait_pending_error_and_svg_save_unsettled_problem(tmp_path: Path) -> None:
    """P2-D3: _wait_pending_zero returns False on eval error; svg_file sets problem if save unsettled."""
    from fi.alk.harness.surface_artifacts import _wait_pending_zero

    class _ExplodingBrowser:
        def evaluate_isolated(self, _expr: str) -> Any:
            raise RuntimeError("CDP disconnected")

    assert _wait_pending_zero(_ExplodingBrowser(), 0.2) is False

    ws = tmp_path / "ws_unsettled"
    ws.mkdir()
    (ws / "design.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")

    class _NoopSaveDesktop:
        workspace_dir = ws

        def app_exit_status(self) -> int | None:
            return None  # app still running

        def execute_action(
            self, _act: dict[str, Any], **_kwargs: Any
        ) -> dict[str, Any]:
            return {"ok": True}  # does not touch design.svg

    arts = capture_document(
        {"kind": "svg_file", "path": "design.svg", "save_wait_seconds": 0.1},
        world=None,
        browser=None,
        desktop=_NoopSaveDesktop(),
        output=tmp_path / "out_unsettled",
    )
    assert "did not settle" in arts.problem
    assert arts.document is None


def test_p2_d6_cua_episode_grade_cleans_up_ephemeral_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-D6: CuaEpisode.grade() cleans up ephemeral alk-cua-artifacts-* temp dirs in finally."""
    import tempfile

    created_dirs: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def _tracking_mkdtemp(*args: Any, **kwargs: Any) -> str:
        d = real_mkdtemp(*args, **kwargs)
        created_dirs.append(Path(d))
        return d

    monkeypatch.setattr(tempfile, "mkdtemp", _tracking_mkdtemp)

    class _Browser:
        width = 1280
        height = 800

        def screenshot(self) -> bytes:
            return _PNG_1X1

        def evaluate_isolated(self, _expr: str) -> str:
            return "0"

    class _World:
        def __init__(self) -> None:
            self.browser_session = _Browser()
            self.calls: list[Any] = []

        def state(self) -> dict[str, Any]:
            return {"design_documents": []}

    st = SurfaceTask(
        category="core_workflow",
        document={"kind": "world_table", "table": "design_documents"},
        verifiers=["document"],
        verifier_specs=[{"name": "design_doc", "kind": "document"}],
    )
    sc = Scenario(name="cleanup_test", instruction="test", surface_task=st)
    ep = CuaEpisode(
        episode_id="ep-clean",
        scenario=sc,
        world=_World(),
        mode="browser",
        trajectory_dir=None,  # forces mkdtemp
        run_setup=False,
    )
    ep.grade()
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()


def test_r3_p1_3_inkscape_exit_zero_is_graded_while_nonzero_crash_is_ungraded_and_eval_card(
    tmp_path: Path,
) -> None:
    """R3-P1-3 & R2-P2-D2: grading-time exit-0 with blank SVG is measured/graded (no Ctrl+Q dodge); exit 139 is ungraded."""
    from fi.alk.harness.eval_card import summarize_episodes

    # R3-P1-3: exit_status == 0 (agent pressed Ctrl+Q) with blank design.svg -> measured/graded (problem == ""),
    # NOT ungraded, so an agent cannot dodge a 0.0 score by quitting Inkscape.
    ws = tmp_path / "ws_blank_exit0"
    ws.mkdir()
    (ws / "design.svg").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600" viewBox="0 0 800 600">\n'
        '  <rect id="background" x="0" y="0" width="800" height="600" fill="#ffffff"/>\n'
        "</svg>\n",
        encoding="utf-8",
    )
    arts = capture_document(
        {"kind": "svg_file", "path": "design.svg", "app": "inkscape"},
        world=None,
        browser=None,
        desktop=_FakeDesktop(ws, exit_status=0),
        output=tmp_path / "out_blank_exit0",
    )
    assert arts.problem == ""
    assert arts.document is not None
    assert arts.document["elements"] == []

    # Non-zero crash (e.g. exit code 139 / SIGSEGV) flags problem (ungraded, document=None).
    arts_crash = capture_document(
        {"kind": "svg_file", "path": "design.svg", "app": "inkscape"},
        world=None,
        browser=None,
        desktop=_FakeDesktop(ws, exit_status=139),
        output=tmp_path / "out_rc139",
    )
    assert arts_crash.document is None
    assert "code 139" in arts_crash.problem

    # R2-P2-D2: timeout/error/errored/unserved/infra_error/cancelled/canceled without grading_status=="graded" are ungraded.
    row, cov = summarize_episodes(
        [
            {"status": "timeout", "reward": 0.0},
            {"status": "error", "reward": 0.0},
            {"status": "errored", "reward": 0.0},
            {"status": "unserved", "reward": 0.0},
            {"status": "infra_error", "reward": 0.0},
            {"status": "cancelled", "reward": 0.0},
            {"status": "canceled", "reward": 0.0},
            {"status": "timeout", "grading_status": "graded", "reward": 0.0},
            {"status": "passed", "reward": 1.0},
        ]
    )
    assert row["runs"] == 2
    assert row["mean"] == 0.5
    assert cov["graded"] == 2
    assert sum(cov["ungraded"].values()) == 7
