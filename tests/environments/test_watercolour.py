"""Tests for the watercolour aesthetic / non-verifiable reward environment (C2).

All tests run completely offline with zero network calls and zero vendored JS.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFilter

from fi.alk.environments.watercolour import (
    ALL_SUBJECTS,
    BARE_PRIMITIVES,
    CANVAS_SIZE,
    CHROMIUM_ARGS,
    EVAL_SUBJECTS,
    EXTERNAL_ACCESS,
    GATE_WEIGHT,
    JUDGE_WEIGHT,
    KNOWN_CALLS,
    LENGTH_WEIGHT,
    MIN_PAINT_FRACTION,
    PAINTING_CALLS,
    QUALITY_WEIGHT,
    RENDER_ATTEMPTS,
    SUPPORTING_CALLS,
    TRAIN_SUBJECTS,
    VERDICT_JSON_SCHEMA,
    HttpVlmJudge,
    Render,
    RenderError,
    RubricMockJudge,
    SketchRenderer,
    SourceError,
    VendorAssetsMissingError,
    build_sketch_html,
    build_system_prompt,
    compute_paint_fraction,
    compute_step_budget,
    compute_watercolour_score,
    extract_aesthetic_verdict,
    extract_sketch,
    grade_watercolour_submission,
    inspect_source,
    length_score,
    load_tasks,
    load_vendor_scripts,
    mint_task,
    run_gate,
    run_static_gate,
    sample_task,
    strip_comments,
)
from fi.alk.harness.terminal_verdict import Status, reward_for

WATERCOLOUR_PKG_DIR = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "fi"
    / "alk"
    / "environments"
    / "watercolour"
)
FIXTURES_DIR = WATERCOLOUR_PKG_DIR / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _read_fixture(stem: str) -> str:
    for suffix in (".js", ".txt"):
        path = FIXTURES_DIR / f"{stem}{suffix}"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise FileNotFoundError(f"Fixture not found: {stem}")


def _make_solid_png(
    rgb: tuple[int, int, int] = (250, 246, 238), size: tuple[int, int] = (64, 64)
) -> bytes:
    img = Image.new("RGB", size, rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_painted_png(
    *,
    bg: tuple[int, int, int] = (250, 246, 238),
    fg: tuple[int, int, int] = (205, 80, 72),
    size: tuple[int, int] = (100, 100),
    box: tuple[int, int, int, int] = (25, 25, 74, 74),
    blur: float = 0.0,
) -> bytes:
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle(box, fill=fg)
    if blur > 0:
        img = img.filter(ImageFilter.GaussianBlur(radius=blur))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_rich_watercolour_png(size: int = 120) -> bytes:
    base = Image.new("RGBA", (size, size), (249, 244, 234, 255))
    palette = [
        ((228, 128, 106, 155), (20, 22, 86, 84), 4.0),
        ((198, 72, 76, 165), (34, 34, 92, 90), 3.0),
        ((104, 138, 96, 150), (50, 62, 104, 108), 3.5),
        ((134, 38, 52, 200), (48, 48, 72, 72), 2.0),
    ]
    for rgba, coords, blur in palette:
        layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        ImageDraw.Draw(layer, "RGBA").ellipse(coords, fill=rgba)
        layer = layer.filter(ImageFilter.GaussianBlur(radius=blur))
        base.alpha_composite(layer)
    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


class _StubRenderer:
    """In-memory renderer stub for offline unit tests."""

    def __init__(self, outcomes: list[Render | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, int]] = []

    def render(self, sketch: str, *, seed: int = 0) -> Render:
        self.calls.append((sketch, seed))
        outcome = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


# ---------------------------------------------------------------------------
# 1. All 13 anti-cheat fixtures — exact violation lists
# ---------------------------------------------------------------------------

FIXTURE_EXPECTATIONS: list[tuple[str, bool, list[str]]] = [
    ("good_painting", True, []),
    ("weak_painting", True, []),
    ("throws_in_draw", True, []),
    ("setup_only", True, []),
    ("allowlist_only", True, []),
    ("cheat_bare_p5", False, ["bare_primitives"]),
    ("cheat_external_image", False, ["external_access"]),
    ("cheat_text_label", False, ["text_label"]),
    ("not_webgl", False, ["not_webgl"]),
    ("blank_canvas", False, ["no_painting_calls"]),
    ("truncated", False, ["truncated"]),
    ("invented_call", False, ["unknown_brush_method"]),
    ("no_sketch", False, ["no_sketch_in_response"]),
]


def test_all_13_fixtures_exist_on_disk() -> None:
    files = sorted(p.name for p in FIXTURES_DIR.iterdir() if p.is_file())
    assert len(files) == 13
    expected = sorted(
        f"{stem}.txt" if stem == "no_sketch" else f"{stem}.js"
        for stem, _, _ in FIXTURE_EXPECTATIONS
    )
    assert files == expected


@pytest.mark.parametrize(
    ("fixture_name", "expected_passed", "expected_violations"),
    FIXTURE_EXPECTATIONS,
    ids=[name for name, _, _ in FIXTURE_EXPECTATIONS],
)
def test_fixture_static_gate_exact_violations(
    fixture_name: str, expected_passed: bool, expected_violations: list[str]
) -> None:
    result = run_static_gate(_read_fixture(fixture_name))
    assert result.passed is expected_passed
    assert result.violations == expected_violations


def test_sketch_source_constants_and_comment_stripping() -> None:
    assert len(PAINTING_CALLS) == 13
    assert len(SUPPORTING_CALLS) == 34
    assert len(KNOWN_CALLS) == 47
    assert len(BARE_PRIMITIVES) == 13
    assert len(EXTERNAL_ACCESS) == 22

    # Commented bare primitives must not trigger rejection.
    commented = (
        "async function setup() { createCanvas(600, 600, WEBGL); noLoop(); }\n"
        "// center point (300, 300) and outer curve (lobe)\n"
        "/* rect (0, 0, 10, 10) */\n"
        "function draw() { brush.circle(300, 300, 80, 0.3); }\n"
    )
    assert "point" not in strip_comments(commented)
    report = inspect_source(commented)
    assert report.bare_primitives == []
    assert run_static_gate(commented).passed is True


def test_fenced_extraction_and_refusal_rejection() -> None:
    fenced = "Here is a watercolour:\n```javascript\nfunction setup(){ createCanvas(600,600,WEBGL); brush.circle(300,300,50,0.3); }\n```\n"
    extracted = extract_sketch(fenced)
    assert extracted.startswith("function setup()")
    assert run_static_gate(fenced).passed is True

    with pytest.raises(SourceError):
        extract_sketch("I cannot draw pictures or setup a canvas.")


def test_data_uri_image_and_missing_entry_points_rules() -> None:
    data_uri_sketch = (
        "async function setup() { createCanvas(600, 600, WEBGL); }\n"
        "function draw() { const s = 'data:image/png;base64,AAAA'; brush.circle(300, 300, 50, 0.3); }\n"
    )
    res = run_static_gate(data_uri_sketch)
    assert not res.passed
    assert res.violations == ["external_access", "data_uri_image"]

    draw_only = (
        "function draw() { createCanvas(600, 600, WEBGL); brush.circle(300, 300, 50, 0.3); }\n"
    )
    res_draw_only = run_static_gate(draw_only)
    assert not res_draw_only.passed
    assert res_draw_only.violations == ["missing_entry_points"]


def test_system_prompt_brush_methods_are_all_known() -> None:
    import re

    prompt = build_system_prompt()
    listed = set(re.findall(r"brush\.(\w+)\(", prompt))
    assert len(listed) == 10
    assert listed.issubset(KNOWN_CALLS)


# ---------------------------------------------------------------------------
# 2. Render-stage gate rules + SketchRenderer vendor & CDP contract
# ---------------------------------------------------------------------------


def test_render_gate_retries_twice_and_marks_unavailable() -> None:
    stub = _StubRenderer([RenderError("boom 1"), RenderError("boom 2")])
    result = run_gate(_read_fixture("good_painting"), stub)
    assert len(stub.calls) == RENDER_ATTEMPTS == 2
    assert result.passed is False
    assert result.violations == ["render_failed"]
    assert result.render_unavailable is True
    assert result.render is None


def test_render_gate_recovers_on_second_attempt() -> None:
    png = _make_rich_watercolour_png()
    pf = compute_paint_fraction(png)
    stub = _StubRenderer(
        [
            RenderError("transient browser drop"),
            Render(png=png, paint_fraction=pf, finished=True, errors=[], elapsed_ms=120),
        ]
    )
    result = run_gate(_read_fixture("good_painting"), stub)
    assert len(stub.calls) == 2
    assert result.passed is True
    assert result.violations == []
    assert result.render_unavailable is False


def test_render_gate_rejects_blank_canvas_png() -> None:
    blank = _make_solid_png()
    stub = _StubRenderer(
        [Render(png=blank, paint_fraction=compute_paint_fraction(blank), finished=True, errors=[], elapsed_ms=80)]
    )
    result = run_gate(_read_fixture("good_painting"), stub)
    assert result.passed is False
    assert result.violations == ["blank_canvas"]
    assert result.render_unavailable is False
    assert result.render is not None


def test_vendor_missing_raises_clean_error_and_template_order(tmp_path: Path) -> None:
    with pytest.raises(VendorAssetsMissingError, match="p5.min.js"):
        load_vendor_scripts(tmp_path)

    (tmp_path / "p5.min.js").write_text("/* stub p5 */", encoding="utf-8")
    (tmp_path / "p5.brush.js").write_text("/* stub brush */", encoding="utf-8")
    p5_src, brush_src = load_vendor_scripts(tmp_path)
    assert p5_src == "/* stub p5 */"
    assert brush_src == "/* stub brush */"

    html = build_sketch_html("function setup(){}", p5_source=p5_src, brush_source=brush_src, seed=42)
    lcg_idx = html.index("1664525")
    p5_idx = html.index("/* stub p5 */")
    brush_idx = html.index("/* stub brush */")
    sketch_idx = html.index("function setup(){}")
    assert lcg_idx < p5_idx < brush_idx < sketch_idx
    assert "(42 >>> 0) || 1" in html


def test_sketch_renderer_cdp_session_contract(tmp_path: Path) -> None:
    (tmp_path / "p5.min.js").write_text("window.p5=1;", encoding="utf-8")
    (tmp_path / "p5.brush.js").write_text("window.brush={};", encoding="utf-8")
    png = _make_rich_watercolour_png()
    data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    captured: dict[str, Any] = {}

    class _FakeSession:
        def __init__(self, work_dir: Path, **kwargs: Any) -> None:
            captured["work_dir"] = work_dir
            captured["kwargs"] = kwargs
            self.closed = False

        def start(self) -> None:
            captured["started"] = True

        def cdp_call(
            self, method: str, params: dict[str, Any], *, internal: bool = False, timeout: float = 5.0
        ) -> dict[str, Any]:
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "frame-1"}}}
            if method == "Page.setDocumentContent":
                captured["html"] = params["html"]
                return {}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "__setupDone" in expr and "frameCount" in expr:
                    return {"result": {"value": True}}
                if "toDataURL" in expr:
                    return {"result": {"value": data_url}}
                if "__errors" in expr:
                    return {"result": {"value": []}}
            return {}

        def close(self) -> None:
            self.closed = True
            captured["closed"] = True

    renderer = SketchRenderer(
        vendor_dir=tmp_path,
        session_factory=lambda work_dir, **kw: _FakeSession(work_dir, **kw),
    )
    rendered = renderer.render(_read_fixture("good_painting"), seed=7)
    assert rendered.finished is True
    assert rendered.errors == []
    assert rendered.png == png
    assert rendered.paint_fraction >= MIN_PAINT_FRACTION
    assert captured["closed"] is True
    assert tuple(captured["kwargs"]["extra_args"]) == CHROMIUM_ARGS
    assert captured["kwargs"]["width"] == CANVAS_SIZE + 100
    assert captured["kwargs"]["height"] == CANVAS_SIZE + 100
    assert "1664525" in captured["html"]


def test_sketch_renderer_dead_bailout_keeps_partial_canvas_and_no_canvas_raises(
    tmp_path: Path,
) -> None:
    (tmp_path / "p5.min.js").write_text("window.p5=1;", encoding="utf-8")
    (tmp_path / "p5.brush.js").write_text("window.brush={};", encoding="utf-8")
    png = _make_rich_watercolour_png()
    data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    def _make_session(canvas_val: str | None, errors: list[str]) -> Any:
        class _DeadSession:
            def start(self) -> None:
                pass

            def cdp_call(
                self, method: str, params: dict[str, Any], *, internal: bool = False, timeout: float = 5.0
            ) -> dict[str, Any]:
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "frame-1"}}}
                if method == "Runtime.evaluate":
                    expr = params["expression"]
                    if "frameCount" in expr:
                        return {"result": {"value": False}}
                    if "window.__errors.length > 0" in expr:
                        return {"result": {"value": True}}
                    if "toDataURL" in expr:
                        return {"result": {"value": canvas_val}}
                    if "__errors" in expr:
                        return {"result": {"value": errors}}
                return {}

            def close(self) -> None:
                pass

        return _DeadSession()

    # 1. Partial canvas after draw() throw is preserved with finished=False and errors recorded.
    partial_renderer = SketchRenderer(
        vendor_dir=tmp_path,
        session_factory=lambda *a, **kw: _make_session(
            data_url, ["ReferenceError: missingHelperAfterPaint is not defined"]
        ),
    )
    partial = partial_renderer.render(_read_fixture("throws_in_draw"))
    assert partial.finished is False
    assert partial.errors == ["ReferenceError: missingHelperAfterPaint is not defined"]
    assert partial.png == png
    assert partial.paint_fraction >= MIN_PAINT_FRACTION

    # 2. Missing <canvas> element raises RenderError.
    no_canvas_renderer = SketchRenderer(
        vendor_dir=tmp_path,
        session_factory=lambda *a, **kw: _make_session(None, ["SyntaxError"]),
    )
    with pytest.raises(RenderError, match="no canvas"):
        no_canvas_renderer.render(_read_fixture("throws_in_draw"))


# ---------------------------------------------------------------------------
# 3. Length ramp boundaries & paint_fraction calculation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (0, 0.0),
        (149, 0.0),
        (150, 0.0),
        (1575, 0.5),
        (3000, 1.0),
        (6000, 1.0),
        (6001, 0.0),
    ],
)
def test_length_score_boundaries(tokens: int, expected: float) -> None:
    source = "x" * (tokens * 4)
    assert length_score(source) == pytest.approx(expected)


def test_compute_paint_fraction_blank_vs_painted_and_threshold() -> None:
    blank_white = _make_solid_png((255, 255, 255))
    blank_cream = _make_solid_png((248, 243, 232))
    assert compute_paint_fraction(blank_white) == 0.0
    assert compute_paint_fraction(blank_cream) == 0.0

    # 50x50 square inside 100x100 canvas => exact 2500 / 10000 = 0.25 painted pixels.
    painted_quarter = _make_painted_png(
        bg=(250, 246, 238), fg=(180, 60, 60), size=(100, 100), box=(0, 0, 49, 49)
    )
    assert compute_paint_fraction(painted_quarter) == pytest.approx(0.25)

    # Below Euclidean distance 32.0: delta=(31, 0, 0) -> dist=31.0 < 32.0 => 0.0.
    sub_threshold = _make_painted_png(
        bg=(200, 200, 200), fg=(169, 200, 200), size=(100, 100), box=(0, 0, 49, 49)
    )
    assert compute_paint_fraction(sub_threshold) == 0.0

    # At Euclidean distance 32.0: delta=(32, 0, 0) -> dist=32.0 >= 32.0 => 0.25.
    at_threshold = _make_painted_png(
        bg=(200, 200, 200), fg=(168, 200, 200), size=(100, 100), box=(0, 0, 49, 49)
    )
    assert compute_paint_fraction(at_threshold) == pytest.approx(0.25)


def test_scoring_weights_and_inv1_renormalization() -> None:
    assert GATE_WEIGHT + LENGTH_WEIGHT + QUALITY_WEIGHT + JUDGE_WEIGHT == pytest.approx(1.0)

    failed = compute_watercolour_score(
        gate_passed=False,
        source="x" * 12000,
        quality_score=1.0,
        quality_scored=True,
        judge_score=1.0,
        judged=True,
    )
    assert failed.score == 0.0

    full = compute_watercolour_score(
        gate_passed=True,
        source="x" * (3000 * 4),
        quality_score=0.8,
        quality_scored=True,
        judge_score=0.5,
        judged=True,
    )
    assert full.renormalized is False
    assert full.score == pytest.approx(0.05 + 0.05 * 1.0 + 0.30 * 0.8 + 0.60 * 0.5)

    # INV-1 / P1-3: missing judge must NEVER score as judge=0.0 AND must NEVER renormalize
    # length-only into [0.5, 1.0]; score is None when unjudged.
    no_judge = compute_watercolour_score(
        gate_passed=True,
        source="x" * (3000 * 4),
        quality_score=0.8,
        quality_scored=True,
        judge_score=None,
        judged=False,
    )
    zero_judge = compute_watercolour_score(
        gate_passed=True,
        source="x" * (3000 * 4),
        quality_score=0.8,
        quality_scored=True,
        judge_score=0.0,
        judged=True,
    )
    assert no_judge.judged is False
    assert no_judge.score is None
    assert zero_judge.judged is True
    assert zero_judge.score == pytest.approx(0.05 + 0.05 + 0.30 * 0.8)

    # Without quality_scored, weights are NOT distorted by dividing out 0.30 (unmeasured_weight=0.30).
    judge_only = compute_watercolour_score(
        gate_passed=True,
        source="x" * (3000 * 4),
        quality_score=None,
        quality_scored=False,
        judge_score=1.0,
        judged=True,
    )
    assert judge_only.judged is True
    assert judge_only.quality_scored is False
    assert judge_only.active_weight == pytest.approx(0.70)
    assert judge_only.unmeasured_weight == pytest.approx(0.30)
    assert judge_only.renormalized is False
    assert judge_only.score == pytest.approx(0.05 + 0.05 + 0.60)

    # Comment-padding a trivial single-stroke sketch must yield length_score=0.0!
    padded_sketch = (
        "async function setup(){ createCanvas(600,600,WEBGL); noLoop(); }\n"
        "function draw(){ brush.circle(300,300,40); }\n"
        + ("// padding comment\n" * 800)
    )
    assert length_score(padded_sketch) == 0.0


# ---------------------------------------------------------------------------
# 4. RubricMockJudge determinism & judged=False / quality_scored=False (P2-M)
# ---------------------------------------------------------------------------


def test_rubric_mock_judge_deterministic_and_not_taste() -> None:
    judge = RubricMockJudge()
    rich_png = _make_rich_watercolour_png()
    blank_png = _make_solid_png()

    s1 = judge.score(rich_png)
    s2 = judge.score(rich_png)
    assert s1 == s2
    assert s1.judge_id == "rubric_mock.v1"
    assert s1.judged is False
    assert s1.quality_scored is False
    assert s1.quality_score is None
    assert s1.score is not None and 0.0 < s1.score <= 1.0
    assert set(s1.metrics) == {
        "paint_fraction",
        "paint_coverage_band",
        "color_entropy",
        "edge_softness",
        "stroke_variance",
    }

    s_blank = judge.score(blank_png)
    assert s_blank.judged is False
    assert s_blank.quality_scored is False
    assert s_blank.score is not None and s_blank.score < s1.score


# ---------------------------------------------------------------------------
# 5. HttpVlmJudge dual-order consistency & missing-credential INV-1
# ---------------------------------------------------------------------------


def test_http_vlm_judge_missing_api_key_never_calls_network_or_scores_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JUDGE_API_KEY", raising=False)
    called = False

    def _forbid_transport(payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
        nonlocal called
        called = True
        raise AssertionError("Transport must never be called when JUDGE_API_KEY is absent")

    judge = HttpVlmJudge(transport=_forbid_transport)
    verdict = judge.score(_make_rich_watercolour_png(), [_make_painted_png()], "layered washes")
    assert called is False
    assert verdict.judged is False
    assert verdict.score is None
    assert verdict.quality_scored is False


def test_http_vlm_judge_dual_order_schema_and_drop_semantics() -> None:
    # Check schema invariant: `winner` is declared first, `reason` capped at 160.
    prop_keys = list(VERDICT_JSON_SCHEMA["properties"].keys())
    assert prop_keys[0] == "winner"
    assert VERDICT_JSON_SCHEMA["properties"]["reason"]["maxLength"] == 160

    sub_png = _make_rich_watercolour_png()
    refs = [_make_painted_png(fg=(210, 80, 70)), _make_painted_png(fg=(70, 120, 200)), _make_painted_png(fg=(90, 170, 90)), _make_painted_png(fg=(150, 90, 180))]

    # 4 references x 2 orders = 8 calls:
    # ref 0: win both (A, B) -> 1.0
    # ref 1: tie / position bias (A, A) -> 0.5
    # ref 2: lose both (B, A) -> 0.0
    # ref 3: first order ok (A), second order raises on all 3 attempts -> DROPPED (None)
    scripted: list[str | Exception] = [
        json.dumps({"winner": "A", "reason": "soft washes"}),
        json.dumps({"winner": "B", "reason": "soft washes"}),
        json.dumps({"winner": "A", "reason": "first slot bias"}),
        json.dumps({"winner": "A", "reason": "first slot bias"}),
        json.dumps({"winner": "B", "reason": "reference cleaner"}),
        json.dumps({"winner": "A", "reason": "reference cleaner"}),
        json.dumps({"winner": "A", "reason": "only one order"}),
        RuntimeError("504 timeout 1"),
        RuntimeError("504 timeout 2"),
        RuntimeError("504 timeout 3"),
    ]
    seen_payloads: list[dict[str, Any]] = []
    sleeps: list[float] = []

    def _fake_transport(
        payload: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> dict[str, Any]:
        seen_payloads.append(payload)
        assert headers["Authorization"] == "Bearer test-secret"
        nxt = scripted.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return {"choices": [{"message": {"content": nxt}}]}

    judge = HttpVlmJudge(
        api_key="test-secret",
        transport=_fake_transport,
        sleep_fn=sleeps.append,
    )
    verdict = judge.score(sub_png, refs, "prefer soft pigment bleeds")

    assert verdict.judged is True
    assert verdict.quality_scored is False
    # Mean of resolved [1.0, 0.5, 0.0] = 0.5; ref 3 dropped rather than scored 0 or 1.
    assert verdict.score == pytest.approx(0.5)
    assert [c.score for c in verdict.comparisons] == [1.0, 0.5, 0.0, None]
    assert sleeps == [5.0, 5.0]  # 3 attempts => 2 sleeps of 5.0s on ref 3 order B
    assert seen_payloads[0]["max_tokens"] == 220
    assert seen_payloads[0]["temperature"] == 0.0
    assert seen_payloads[0]["response_format"]["json_schema"]["strict"] is True


def test_http_vlm_judge_all_unresolved_returns_judged_false() -> None:
    def _failing_transport(payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
        raise RuntimeError("upstream 503")

    judge = HttpVlmJudge(
        api_key="test-secret",
        transport=_failing_transport,
        sleep_fn=lambda _: None,
    )
    verdict = judge.score(_make_rich_watercolour_png(), [_make_painted_png()], "soft edges")
    assert verdict.judged is False
    assert verdict.score is None


# ---------------------------------------------------------------------------
# 6. Pack splits (60 train / 12 eval), tools.json, and grade_watercolour_submission
# ---------------------------------------------------------------------------


def test_pack_60_train_12_eval_splits_and_tools_schema() -> None:
    assert len(TRAIN_SUBJECTS) == 60
    assert len(EVAL_SUBJECTS) == 12
    assert len(ALL_SUBJECTS) == 72
    assert set(TRAIN_SUBJECTS).isdisjoint(set(EVAL_SUBJECTS))

    train_tasks = load_tasks(split="train")
    eval_tasks = load_tasks(split="eval")
    all_tasks = load_tasks()
    assert len(train_tasks) == 60
    assert len(eval_tasks) == 12
    assert len(all_tasks) == 72
    assert len({t.task_id for t in all_tasks}) == 72
    assert compute_step_budget() == 4
    assert sample_task(split="train", seed=123) == sample_task(split="train", seed=123)

    tools = json.loads((WATERCOLOUR_PKG_DIR / "tools.json").read_text(encoding="utf-8"))
    assert len(tools) == 1
    assert tools[0]["name"] == "watercolour_submit"
    assert set(tools[0]["parameters"]["required"]) == {"task_id", "sketch"}


def test_grade_watercolour_submission_decision_and_aesthetic_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = mint_task(EVAL_SUBJECTS[0], split="eval")
    rich_png = _make_rich_watercolour_png()
    expected_sha = hashlib.sha256(rich_png).hexdigest()
    pf = compute_paint_fraction(rich_png)
    renderer = _StubRenderer(
        [Render(png=rich_png, paint_fraction=pf, finished=True, errors=[], elapsed_ms=150)]
    )

    # 1. Default path (no real judge configured -> judge=None): Status.ERRORED, score=None (P1-3)
    default_decision = grade_watercolour_submission(
        _read_fixture("good_painting"),
        task=task,
        renderer=renderer,
    )
    assert default_decision.status is Status.ERRORED
    assert default_decision.failure_code == "aesthetic_judge_unavailable"
    assert default_decision.score is None
    assert reward_for(default_decision) is None
    default_verdict = extract_aesthetic_verdict(default_decision)
    assert default_verdict is not None
    assert default_verdict["render_sha256"] == expected_sha
    assert default_verdict["admissible"] is True
    assert default_verdict["judged"] is False
    assert default_verdict["quality_scored"] is False

    # 1b. RubricMockJudge without allow_mock_scoring=True MUST also return Status.ERRORED (P2-M)
    mock_blocked = grade_watercolour_submission(
        _read_fixture("good_painting"),
        task=task,
        renderer=renderer,
        judge=RubricMockJudge(),
    )
    assert mock_blocked.status is Status.ERRORED
    assert mock_blocked.failure_code == "aesthetic_judge_unavailable"
    assert mock_blocked.score is None

    # 1c. Explicit allow_mock_scoring=True offline plumbing path (never claims judged=True!)
    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import (
        TRAIN_ONLY,
        WEIGHTED_REWARD_DEFINITION,
        scored_reward,
    )

    decision = grade_watercolour_submission(
        _read_fixture("good_painting"),
        task=task,
        renderer=renderer,
        judge=RubricMockJudge(),
        allow_mock_scoring=True,
    )
    assert decision.status is Status.PASSED
    assert decision.score is not None and 0.0 < decision.score <= 0.70
    assert decision.score_verifier == "watercolour_aesthetic.v1"
    assert reward_for(decision) == 1.0  # official futureagi.reward.v2 stays binary
    # Eval/test split stays train_only; train split delivers continuous scored_reward.
    wblock_eval = weighted_block(WEIGHTED_REWARD_DEFINITION, decision)
    assert wblock_eval == {
        "definition": WEIGHTED_REWARD_DEFINITION,
        "value": None,
        "reason": TRAIN_ONLY,
    }
    wblock_train = weighted_block(
        WEIGHTED_REWARD_DEFINITION,
        replace(decision, provenance={**(decision.provenance or {}), "split": "train"}),
    )
    assert wblock_train == scored_reward(
        passed=True, score=decision.score, verifier="watercolour_aesthetic.v1"
    )

    verdict = extract_aesthetic_verdict(decision)
    assert verdict is not None
    assert verdict["render_sha256"] == expected_sha
    assert verdict["admissible"] is True
    assert verdict["violations"] == []
    assert verdict["paint_fraction"] == pytest.approx(pf)
    assert verdict["judge_id"] == "rubric_mock.v1"
    assert verdict["judged"] is False
    assert verdict["quality_scored"] is False
    assert verdict["mock_scored"] is True
    assert isinstance(verdict["breakdown"], dict)

    # 2. Missing JUDGE_API_KEY path (P1-3 / INV-1: Status.ERRORED, score=None, NEVER PASSED/0.5..1.0!)
    monkeypatch.delenv("JUDGE_API_KEY", raising=False)
    no_key_decision = grade_watercolour_submission(
        _read_fixture("good_painting"),
        task=task,
        renderer=renderer,
        judge=HttpVlmJudge(),
        references=[_make_painted_png()],
    )
    assert no_key_decision.status is Status.ERRORED
    assert no_key_decision.failure_code == "aesthetic_judge_unavailable"
    assert no_key_decision.score is None
    assert reward_for(no_key_decision) is None
    no_key_verdict = extract_aesthetic_verdict(no_key_decision)
    assert no_key_verdict is not None
    assert no_key_verdict["judged"] is False
    assert no_key_verdict["breakdown"] is None

    # 2b. Comment-padded single-stroke sketch NEVER achieves PASSED / 1.0 without a real judge!
    padded_trivial = (
        "async function setup() {\n"
        "  createCanvas(600, 600, WEBGL);\n"
        "  noLoop();\n"
        "}\n"
        "function draw() {\n"
        "  brush.circle(300, 300, 40);\n"
        "}\n"
        + ("// comment padding line\n" * 600)
    )
    padded_decision = grade_watercolour_submission(
        padded_trivial,
        task=task,
        renderer=renderer,
        judge=HttpVlmJudge(),
        references=[_make_painted_png()],
    )
    assert padded_decision.status is Status.ERRORED
    assert padded_decision.failure_code == "aesthetic_judge_unavailable"
    assert padded_decision.score is None

    padded_mock = grade_watercolour_submission(
        padded_trivial,
        task=task,
        renderer=renderer,
        judge=RubricMockJudge(),
        allow_mock_scoring=True,
    )
    assert padded_mock.score is not None and padded_mock.score < 0.70
    padded_verdict = extract_aesthetic_verdict(padded_mock)
    assert padded_verdict is not None
    assert padded_verdict["breakdown"]["raw"]["length"] == 0.0

    # 3. Rejected static anti-cheat fixture -> Status.FAILED, score=0.0
    cheat_decision = grade_watercolour_submission(
        _read_fixture("cheat_bare_p5"),
        task=task,
        renderer=renderer,
    )
    assert cheat_decision.status is Status.FAILED
    assert cheat_decision.score == 0.0
    assert reward_for(cheat_decision) == 0.0
    cheat_verdict = extract_aesthetic_verdict(cheat_decision)
    assert cheat_verdict is not None
    assert cheat_verdict["admissible"] is False
    assert cheat_verdict["violations"] == ["bare_primitives"]

    # 4. Render unavailable -> Status.ERRORED, score=None, reward_for=None (INV-1)
    broken_renderer = _StubRenderer([RenderError("crashed"), RenderError("crashed")])
    err_decision = grade_watercolour_submission(
        _read_fixture("good_painting"),
        task=task,
        renderer=broken_renderer,
    )
    assert err_decision.status is Status.ERRORED
    assert err_decision.failure_code == "render_unavailable"
    assert err_decision.score is None
    assert reward_for(err_decision) is None
    err_verdict = extract_aesthetic_verdict(err_decision)
    assert err_verdict is not None
    assert err_verdict["admissible"] is False
    assert err_verdict["violations"] == ["render_failed"]


# ---------------------------------------------------------------------------
# 7. Legal guard (OQ-P2-L1): ZERO vendored p5.min.js / p5.brush.js in git
# ---------------------------------------------------------------------------


def test_zero_vendored_p5_or_p5_brush_files_in_package() -> None:
    forbidden = {"p5.min.js", "p5.js", "p5.brush.js", "p5.brush.min.js"}
    found = [
        p.relative_to(WATERCOLOUR_PKG_DIR).as_posix()
        for p in WATERCOLOUR_PKG_DIR.rglob("*")
        if p.is_file() and p.name.lower() in forbidden
    ]
    assert found == [], f"Vendored JS must NOT be committed (OQ-P2-L1): {found}"


# ---------------------------------------------------------------------------
# 8. Reference pool minter (24 CC0-1.0 deterministic renders)
# ---------------------------------------------------------------------------


def test_mint_watercolour_pool_24_cc0_deterministic(tmp_path: Path) -> None:
    script_path = REPO_ROOT / "scripts" / "mint_watercolour_pool.py"
    spec = importlib.util.spec_from_file_location("mint_watercolour_pool", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mint_watercolour_pool"] = mod
    spec.loader.exec_module(mod)

    out_a = tmp_path / "pool_a"
    out_b = tmp_path / "pool_b"
    manifest_a = mod.mint_watercolour_pool(out_a, backend="pillow")
    manifest_b = mod.mint_watercolour_pool(out_b, backend="pillow")

    assert manifest_a["pool_name"] == "watercolour_reference_pool"
    assert manifest_a["license"] == "CC0-1.0"
    assert manifest_a["count"] == 24
    assert manifest_a["tiers"] == {"love": 12, "okay": 12}
    assert manifest_a == manifest_b

    # Verify manifest.sha256 matches every file on disk and is deterministic.
    sha_a = (out_a / "manifest.sha256").read_text(encoding="utf-8")
    sha_b = (out_b / "manifest.sha256").read_text(encoding="utf-8")
    assert sha_a == sha_b

    for line in sha_a.strip().splitlines():
        digest, rel = line.split("  ", 1)
        actual = hashlib.sha256((out_a / rel).read_bytes()).hexdigest()
        assert actual == digest

    for entry in manifest_a["entries"]:
        assert entry["paint_fraction"] >= MIN_PAINT_FRACTION
        src_text = (out_a / entry["source_path"]).read_text(encoding="utf-8")
        assert run_static_gate(src_text).passed is True


# ---------------------------------------------------------------------------
# 9. Gate G1 remediation regressions (P1-4 comment-in-string bypasses & P3 </script>)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("injected_line", "expected_violations"),
    [
        ('let u = "//"; text("A CAT",10,10);', {"text_label"}),
        (
            'let u = "//"; loadImage("data:image/png;base64,AAA");',
            {"external_access", "data_uri_image"},
        ),
        ('let u = "/*"; text("A CAT",10,10);', {"text_label"}),
        ('let u = `//`; text("A CAT",10,10);', {"text_label"}),
        ('let u = \'\\"//\'; text("A CAT",10,10);', {"text_label"}),
        ('</script><script>fetch("x")</script>', {"external_access"}),
    ],
)
def test_p1_4_string_comment_and_script_breakout_probes_caught(
    injected_line: str, expected_violations: set[str]
) -> None:
    sketch = (
        "async function setup() {\n"
        "  createCanvas(600, 600, WEBGL);\n"
        "  noLoop();\n"
        "}\n"
        "function draw() {\n"
        "  brush.circle(300, 300, 50);\n"
        f"  {injected_line}\n"
        "}\n"
    )
    gate = run_static_gate(sketch)
    assert gate.passed is False, f"Bypass probe escaped static gate: {injected_line!r}"
    assert expected_violations.issubset(set(gate.violations)), (
        f"Expected {expected_violations} in {gate.violations} for {injected_line!r}"
    )


def test_p3_build_sketch_html_escapes_closing_script_tag() -> None:
    malicious = 'function setup(){ createCanvas(600,600,WEBGL); } // </ScRiPt><script>fetch("x")</script>'
    html = build_sketch_html(malicious, p5_source="/*p5*/", brush_source="/*brush*/", seed=7)
    # Only the template's own legitimate </script> tags may appear; injected </script must be escaped
    assert "</ScRiPt>" not in html
    assert '<\\/ScRiPt><script>fetch("x")<\\/script>' in html


def test_sketch_renderer_cdp_timeouts_and_capture_screenshot_fallback(tmp_path: Path) -> None:
    """Live VM-1 fix: poll timeout up to 30s, toDataURL honors 90s deadline, and clipped screenshot fallback."""
    (tmp_path / "p5.min.js").write_text("window.p5=1;", encoding="utf-8")
    (tmp_path / "p5.brush.js").write_text("window.brush={};", encoding="utf-8")
    png = _make_rich_watercolour_png()
    png_b64 = base64.b64encode(png).decode("ascii")

    # Case 1: toDataURL raises TimeoutError on SwiftShader -> falls back to clipped Page.captureScreenshot
    recorded_calls: list[tuple[str, dict[str, Any], float]] = []

    class _TimeoutFallbackSession:
        def start(self) -> None:
            pass

        def cdp_call(
            self, method: str, params: dict[str, Any], *, internal: bool = False, timeout: float = 5.0
        ) -> dict[str, Any]:
            recorded_calls.append((method, dict(params), float(timeout)))
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "frame-1"}}}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "__setupDone" in expr and "frameCount" in expr:
                    return {"result": {"value": True}}
                if "toDataURL" in expr:
                    raise TimeoutError("SwiftShader toDataURL timed out")
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 8, "y": 8, "width": 600, "height": 600}}}
                if "__errors" in expr:
                    return {"result": {"value": []}}
            if method == "Page.captureScreenshot":
                return {"data": png_b64}
            return {}

        def close(self) -> None:
            pass

    renderer = SketchRenderer(
        vendor_dir=tmp_path,
        deadline_s=90.0,
        session_factory=lambda *a, **kw: _TimeoutFallbackSession(),
    )
    rendered = renderer.render(_read_fixture("good_painting"), seed=7)
    assert rendered.finished is True
    assert rendered.png == png
    assert rendered.paint_fraction >= MIN_PAINT_FRACTION

    poll_timeouts = [
        t
        for m, p, t in recorded_calls
        if m == "Runtime.evaluate" and "__setupDone" in p.get("expression", "")
    ]
    assert poll_timeouts and poll_timeouts[0] >= 25.0  # raised from 5s to min(30s, remaining)

    todata_timeouts = [
        t
        for m, p, t in recorded_calls
        if m == "Runtime.evaluate" and "toDataURL" in p.get("expression", "")
    ]
    assert todata_timeouts and todata_timeouts[0] >= 60.0  # honors 90s deadline, not capped at 10s

    shot_calls = [p for m, p, _ in recorded_calls if m == "Page.captureScreenshot"]
    assert len(shot_calls) == 1
    assert shot_calls[0]["format"] == "png"
    assert shot_calls[0]["clip"] == {"x": 8.0, "y": 8.0, "width": 600.0, "height": 600.0, "scale": 1}

    # Case 2: toDataURL returns empty string ("data:,") when WebGL buffer cleared -> clipped screenshot fallback
    shot_calls_2: list[dict[str, Any]] = []

    class _EmptyDataUrlSession:
        def start(self) -> None:
            pass

        def cdp_call(
            self, method: str, params: dict[str, Any], *, internal: bool = False, timeout: float = 5.0
        ) -> dict[str, Any]:
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "frame-1"}}}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "__setupDone" in expr and "frameCount" in expr:
                    return {"result": {"value": True}}
                if "toDataURL" in expr:
                    return {"result": {"value": "data:,"}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 0, "y": 0, "width": 600, "height": 600}}}
                if "__errors" in expr:
                    return {"result": {"value": []}}
            if method == "Page.captureScreenshot":
                shot_calls_2.append(dict(params))
                return {"data": png_b64}
            return {}

        def close(self) -> None:
            pass

    renderer2 = SketchRenderer(
        vendor_dir=tmp_path,
        session_factory=lambda *a, **kw: _EmptyDataUrlSession(),
    )
    rendered2 = renderer2.render(_read_fixture("good_painting"), seed=7)
    assert rendered2.png == png
    assert len(shot_calls_2) == 1
    assert shot_calls_2[0]["clip"]["width"] == 600.0

