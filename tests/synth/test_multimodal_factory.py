"""Comprehensive real-Chromium & E2E tests for the Synthetic Multimodal Factory (Track 3)."""

from __future__ import annotations

import io
import json
import os
import random
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image, ImageStat

from fi.alk.environments.designworld import pack as dw_pack
from fi.alk.environments.watercolour import pack as wc_pack
from fi.alk.harness.browser_door import find_chromium
from fi.alk.harness.corpora import (
    CorpusAccess,
    CorpusReleases,
    PredictionRecord,
    is_corpus_bundle,
    load_corpus_suite,
)
from fi.alk.harness.corpora.__main__ import main as corpora_cli_main
from fi.alk.harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX
from fi.alk.harness.corpora.verdict import (
    document_fields_verifier,
    layout_detection_verifier,
    mcq_vqa_verifier,
    numeric_answer_verifier,
    resolve_verifier,
)
from fi.alk.harness.page_render import RenderedPage
from fi.alk.harness.terminal_verdict import Status
from fi.alk.media import Media, from_wire
from fi.alk.synth import SynthSpec
from fi.alk.synth.multimodal import (
    CHART_TYPES,
    DESIGN_TEST_PALETTES,
    DESIGN_TEST_SKINS,
    DESIGN_TRAIN_PALETTES,
    DESIGN_TRAIN_SKINS,
    SCREEN_TYPES,
    TEST_LAYOUT_VARIANTS,
    TEST_PALETTES,
    TEST_UI_THEMES,
    TRAIN_LAYOUT_VARIANTS,
    TRAIN_PALETTES,
    TRAIN_UI_THEMES,
    ChartSeries,
    ChartSpec,
    build_multimodal_corpus,
    generate_chart_qa,
    generate_chart_spec,
    generate_multimodal_rows,
    generate_ui_screen_spec,
    make_arithmetic_qa,
    make_count_qa,
    make_extremum_qa,
    make_legend_mapping_qa,
    make_trend_qa,
    make_value_readoff_qa,
    mint_design_briefs,
    mint_watercolour_briefs,
    render_chart_png,
    render_chart_svg,
    render_ui_screen,
    validate_ui_readback_and_extract_boxes,
)
from fi.alk.synth.multimodal.charts import detect_colliding_value_labels
from fi.alk.synth.multimodal.ui import (
    TEST_UI_MCQ_TEMPLATE_IDS,
    TRAIN_UI_MCQ_TEMPLATE_IDS,
    _question_leaks_answer,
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


def _assert_non_blank_png(png: bytes, *, min_w: int = 300, min_h: int = 200) -> tuple[int, int]:
    assert png and png.startswith(b"\x89PNG\r\n\x1a\n")
    im = Image.open(io.BytesIO(png))
    im.load()
    w, h = im.size
    assert w >= min_w and h >= min_h
    stat = ImageStat.Stat(im.convert("RGB"))
    assert max(stat.stddev) > 2.0, f"rendered PNG appears blank (stddev={stat.stddev})"
    return w, h


def _wrong_choice(correct: str) -> str:
    for letter in ("A", "B", "C", "D"):
        if letter != correct.strip():
            return letter
    return "Z"


# --- 1. Real Chromium rendering for all 7 chart types ---------------------------------------


@pytest.mark.parametrize("chart_type", CHART_TYPES)
def test_all_seven_chart_types_render_crisp_non_blank_svg_png(
    live_chromium: str,
    chart_type: str,
) -> None:
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=101,
        extra={"data_labels_shown": True},
    )
    chart = generate_chart_spec(
        spec,
        seed=spec.task_seed(0) + CHART_TYPES.index(chart_type),  # type: ignore[arg-type]
        split="train",
        chart_type=chart_type,  # type: ignore[arg-type]
    )
    svg = render_chart_svg(chart)

    # Pure valid XML SVG with zero network URLs (aside from standard SVG XML namespace).
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    urls = re.findall(r"https?://[^\s\"'<>]+", svg)
    assert set(urls) <= {"http://www.w3.org/2000/svg"}

    rendered = render_chart_png(chart, seed=42)
    assert rendered.finished is True
    assert rendered.unavailable is False
    assert rendered.errors == ()
    _assert_non_blank_png(rendered.png, min_w=640, min_h=400)


def test_chart_field_schema_customization() -> None:
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=7,
        field_schema={
            "title": "Custom Widget Throughput",
            "x_label": "Cluster",
            "y_label": "Throughput",
            "unit": "ops/s",
            "categories": ["Alpha", "Beta", "Gamma", "Delta"],
            "series_names": ["v1", "v2"],
        },
    )
    chart = generate_chart_spec(spec, seed=77, split="train", chart_type="grouped_bar")
    assert chart.title == "Custom Widget Throughput"
    assert chart.x_label == "Cluster"
    assert chart.y_label == "Throughput"
    assert chart.unit == "ops/s"
    assert set(chart.categories) <= {"Alpha", "Beta", "Gamma", "Delta"}
    assert set(s.name for s in chart.series) == {"v1", "v2"}


# --- 2. Exact Chart Q&A grading through numeric_answer.v1 & mcq_vqa.v1 ----------------------


def test_chart_qa_exact_grading_all_types() -> None:
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=202,
        extra={"data_labels_shown": True},
    )
    line_chart = generate_chart_spec(spec, seed=2020, split="train", chart_type="line")
    rng = random.Random(999)

    qas = [
        make_value_readoff_qa(line_chart, rng),
        make_extremum_qa(line_chart, rng, mode="argmax"),
        make_extremum_qa(line_chart, rng, mode="argmin"),
        make_arithmetic_qa(line_chart, rng, op="difference"),
        make_arithmetic_qa(line_chart, rng, op="sum"),
        make_arithmetic_qa(line_chart, rng, op="ratio"),
        make_trend_qa(line_chart, rng),
        make_count_qa(line_chart, rng),
        make_legend_mapping_qa(line_chart, rng),
    ]
    assert all(qa is not None for qa in qas), f"missing QA: {[q.qa_type if q else None for q in qas]}"

    for qa in qas:
        assert qa is not None
        verifier = resolve_verifier(qa.verifier_id)
        if qa.verifier_id == "numeric_answer.v1":
            assert verifier is numeric_answer_verifier
            assert qa.kind == "number"
            right_ans = str(qa.reference)
            wrong_ans = str(float(qa.reference) + 9999.0)
        else:
            assert verifier is mcq_vqa_verifier
            assert qa.kind == "choice"
            right_ans = str(qa.reference)
            wrong_ans = _wrong_choice(right_ans)

        ok_rec = PredictionRecord(
            task="t:ok",
            family=f"chart_{qa.qa_type}",
            language="en",
            script="Latn",
            answer=right_ans,
            kind=qa.kind,
            reference=qa.reference,
            metadata=qa.metadata,
        )
        ok_dec = verifier(ok_rec)
        assert ok_dec.status == Status.PASSED, f"{qa.qa_type} failed exact answer: {ok_dec}"
        assert ok_dec.score == 1.0

        bad_rec = PredictionRecord(
            task="t:bad",
            family=f"chart_{qa.qa_type}",
            language="en",
            script="Latn",
            answer=wrong_ans,
            kind=qa.kind,
            reference=qa.reference,
            metadata=qa.metadata,
        )
        bad_dec = verifier(bad_rec)
        assert bad_dec.status == Status.FAILED, f"{qa.qa_type} unexpectedly passed wrong answer"
        assert bad_dec.score == 0.0

    # Verify count threshold has zero points within epsilon of T.
    count_qa = next(q for q in qas if q is not None and q.qa_type == "count")
    threshold = float(count_qa.metadata["threshold"])
    eps = float(count_qa.metadata["epsilon"])
    assert any(
        all(abs(v - threshold) >= eps - 1e-9 for v in s.values)
        for s in line_chart.series
    )


def test_chart_qa_edge_guards_no_ties_and_unlabeled_tolerance() -> None:
    # Tied chart must refuse argmax/argmin cleanly (returns None).
    tied_chart = ChartSpec(
        chart_type="bar",
        title="Tied Bar",
        x_label="Cat",
        y_label="Val",
        unit="",
        categories=("A", "B", "C", "D"),
        series=(ChartSeries(name="S", values=(10.0, 50.0, 50.0, 10.0)),),
        data_labels_shown=True,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    rng = random.Random(1)
    assert make_extremum_qa(tied_chart, rng, mode="argmax") is None
    assert make_extremum_qa(tied_chart, rng, mode="argmin") is None

    # Unlabeled bar chart must set explicit relaxed tolerance (rel_tol >= 0.05).
    unlabeled_bar = ChartSpec(
        chart_type="bar",
        title="Unlabeled Bar",
        x_label="Cat",
        y_label="Val",
        unit="ms",
        categories=("A", "B", "C", "D"),
        series=(ChartSeries(name="S", values=(10.0, 40.0, 80.0, 120.0)),),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    ro_qa = make_value_readoff_qa(unlabeled_bar, rng)
    assert ro_qa is not None
    assert ro_qa.metadata["rel_tol"] >= 0.05
    assert ro_qa.metadata["abs_tol"] >= 1.0

    # Unlabeled pie chart must NOT emit value_readoff (angles lack absolute scale).
    unlabeled_pie = ChartSpec(
        chart_type="pie",
        title="Unlabeled Pie",
        x_label="Cat",
        y_label="Val",
        unit="units",
        categories=("A", "B", "C", "D"),
        series=(ChartSeries(name="S", values=(15.0, 25.0, 35.0, 45.0)),),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    assert make_value_readoff_qa(unlabeled_pie, rng) is None
    # Still generates valid MCQ questions (argmax/argmin/legend_mapping).
    pie_qas = generate_chart_qa(unlabeled_pie, seed=12, max_questions=2)
    assert len(pie_qas) >= 1


def test_extremum_qa_rejects_tight_margin_unlabeled_charts() -> None:
    """P1-11: Unlabeled pie 45 vs 44 and tight-margin extrema must be rejected cleanly."""
    rng = random.Random(42)

    # Pie 45 vs 44: gap = 1/124 = 0.8% < 4.0% share margin -> argmax rejected!
    tight_pie_max = ChartSpec(
        chart_type="pie",
        title="Tight Pie Max",
        x_label="Segment",
        y_label="Share",
        unit="units",
        categories=("North", "South", "East", "West"),
        series=(ChartSeries(name="Share", values=(45.0, 44.0, 20.0, 15.0)),),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    assert make_extremum_qa(tight_pie_max, rng, mode="argmax") is None
    # generate_chart_qa skips ambiguous argmax and selects unambiguous alternatives.
    qas = generate_chart_qa(tight_pie_max, seed=7, max_questions=2)
    assert qas and all(q.qa_type != "argmax" for q in qas)

    # Both max (45 vs 44) and min (15 vs 16) within <4% total share -> both rejected!
    tight_pie_both = ChartSpec(
        chart_type="pie",
        title="Tight Pie Both",
        x_label="Segment",
        y_label="Share",
        unit="units",
        categories=("North", "South", "East", "West"),
        series=(ChartSeries(name="Share", values=(45.0, 44.0, 16.0, 15.0)),),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    assert make_extremum_qa(tight_pie_both, rng, mode="argmax") is None
    assert make_extremum_qa(tight_pie_both, rng, mode="argmin") is None
    fallback_qas = generate_chart_qa(tight_pie_both, seed=9, max_questions=1)
    assert len(fallback_qas) == 1 and fallback_qas[0].qa_type == "legend_mapping"

    # Unlabeled bar with tight top (100 vs 99) and tight bottom (10 vs 11) -> both rejected!
    tight_bar = ChartSpec(
        chart_type="bar",
        title="Tight Bar",
        x_label="Cat",
        y_label="Val",
        unit="ms",
        categories=("A", "B", "C", "D"),
        series=(ChartSeries(name="S", values=(10.0, 11.0, 99.0, 100.0)),),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    assert make_extremum_qa(tight_bar, rng, mode="argmax") is None
    assert make_extremum_qa(tight_bar, rng, mode="argmin") is None

    # Unlabeled line with tight top (100 vs 98) -> argmax rejected!
    tight_line = ChartSpec(
        chart_type="line",
        title="Tight Line",
        x_label="Period",
        y_label="Val",
        unit="",
        categories=("Q1", "Q2", "Q3", "Q4"),
        series=(ChartSeries(name="S", values=(20.0, 50.0, 98.0, 100.0)),),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    assert make_extremum_qa(tight_line, rng, mode="argmax") is None

    # Unlabeled scatter with tight series peaks (100 vs 99) -> argmax rejected!
    tight_scatter = ChartSpec(
        chart_type="scatter",
        title="Tight Scatter",
        x_label="Load",
        y_label="Latency",
        unit="ms",
        categories=("P1", "P2", "P3", "P4"),
        series=(
            ChartSeries(name="S1", values=(20.0, 50.0, 80.0, 100.0), x_values=(10.0, 30.0, 50.0, 70.0)),
            ChartSeries(name="S2", values=(15.0, 45.0, 75.0, 99.0), x_values=(15.0, 35.0, 55.0, 75.0)),
        ),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    assert make_extremum_qa(tight_scatter, rng, mode="argmax") is None


def test_colliding_value_labels_detected_and_never_graded_tight() -> None:
    """P1-11: Colliding line/scatter labels are detected, suppressed in SVG, and never 1%-graded."""
    # Line chart with two nearly identical overlapping series at every x-coordinate.
    overlapping_line = ChartSpec(
        chart_type="line",
        title="Overlapping Line",
        x_label="Period",
        y_label="Latency",
        unit="ms",
        categories=("Q1", "Q2", "Q3", "Q4", "Q5"),
        series=(
            ChartSeries(name="Baseline", values=(50.0, 80.0, 110.0, 140.0, 170.0)),
            ChartSeries(name="Canary", values=(51.0, 81.0, 111.0, 141.0, 171.0)),
            ChartSeries(name="Shadow", values=(50.5, 80.5, 110.5, 140.5, 170.5)),
        ),
        data_labels_shown=True,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    line_colliding = detect_colliding_value_labels(overlapping_line)
    assert len(line_colliding) >= 5, f"expected colliding labels on overlapping line, got {line_colliding}"

    svg = render_chart_svg(overlapping_line)
    # Rendered SVG must suppress colliding val-label nodes (strictly fewer than total 15 points).
    rendered_val_labels = svg.count('class="val-label"')
    assert rendered_val_labels == 15 - len(line_colliding)

    # Every read-off on a colliding point MUST fall back to relaxed (>=5%) tolerance.
    saw_collided_fallback = False
    for qseed in range(60):
        qa = make_value_readoff_qa(overlapping_line, random.Random(qseed))
        assert qa is not None
        if qa.metadata.get("label_collided"):
            saw_collided_fallback = True
            assert qa.metadata["data_labels_shown"] is False
            assert qa.metadata["rel_tol"] >= 0.05
            assert qa.metadata["abs_tol"] >= 1.0
    assert saw_collided_fallback

    # Scatter chart where every point pair collides in 2D space -> value_readoff returns None.
    all_colliding_scatter = ChartSpec(
        chart_type="scatter",
        title="Clustered Scatter",
        x_label="Load",
        y_label="Latency",
        unit="ms",
        categories=("P1", "P2", "P3", "P4"),
        series=(
            ChartSeries(name="A", values=(20.0, 60.0, 100.0, 140.0), x_values=(10.0, 40.0, 70.0, 100.0)),
            ChartSeries(name="B", values=(20.5, 60.5, 100.5, 140.5), x_values=(10.2, 40.2, 70.2, 100.2)),
        ),
        data_labels_shown=True,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    scatter_colliding = detect_colliding_value_labels(all_colliding_scatter)
    assert len(scatter_colliding) == 8
    assert make_value_readoff_qa(all_colliding_scatter, random.Random(3)) is None

    # Partially colliding scatter: only clean (non-colliding) points may be asked.
    partial_scatter = ChartSpec(
        chart_type="scatter",
        title="Partial Collision Scatter",
        x_label="Load",
        y_label="Latency",
        unit="ms",
        categories=("P1", "P2", "P3", "P4"),
        series=(
            ChartSeries(name="A", values=(20.0, 120.0, 121.0, 190.0), x_values=(15.0, 50.0, 50.5, 90.0)),
            ChartSeries(name="B", values=(180.0, 120.5, 121.5, 30.0), x_values=(15.0, 50.2, 50.8, 90.0)),
        ),
        data_labels_shown=True,
        palette_id="corporate_blue",
        layout_variant="standard_top_legend",
    )
    partial_colliding = detect_colliding_value_labels(partial_scatter)
    assert partial_colliding and len(partial_colliding) < 8
    for qseed in range(25):
        qa = make_value_readoff_qa(partial_scatter, random.Random(qseed))
        assert qa is not None
        assert qa.metadata["data_labels_shown"] is True
        # Ensure the asked (series, category) is NOT in partial_colliding.
        for s_idx, ser in enumerate(partial_scatter.series):
            if f"'{ser.name}'" in qa.prompt:
                for c_idx, cat in enumerate(partial_scatter.categories):
                    if f"in {cat}?" in qa.prompt:
                        assert (s_idx, c_idx) not in partial_colliding


# --- 3. Real Chromium rendering for UI screens + DOM readback + 3 verifiers -----------------


@pytest.mark.parametrize(
    ("screen_type", "split"),
    [
        ("dashboard", "train"),
        ("settings", "train"),
        ("checkout", "test"),
        ("orders", "test"),
    ],
)
def test_ui_screens_render_zero_overflow_and_grade_all_three_verifiers(
    live_chromium: str,
    screen_type: str,
    split: str,
) -> None:
    spec = SynthSpec(modality="multimodal_vqa", domain="ui", count=1, seed=303)
    screen = generate_ui_screen_spec(
        spec,
        seed=3030 + SCREEN_TYPES.index(screen_type),  # type: ignore[arg-type]
        split=split,
        screen_type=screen_type,  # type: ignore[arg-type]
    )
    if split == "test":
        assert screen.theme_id in TEST_UI_THEMES
    else:
        assert screen.theme_id in TRAIN_UI_THEMES

    rendered_ui, err = render_ui_screen(screen, seed=77)
    assert err is None, f"UI screen {screen_type} ({split}) rejected: {err}"
    assert rendered_ui is not None
    _assert_non_blank_png(rendered_ui.png, min_w=800, min_h=500)

    # Confirm zero viewport overflow and zero element overflow in DOM readback.
    vp = rendered_ui.readback["viewport"]
    assert vp["scrollWidth"] <= vp["width"] + 1
    assert vp["scrollHeight"] <= vp["height"] + 1
    assert all(el["visible"] and not el["overflow"] for el in rendered_ui.readback["elements"])

    # Verify all 3 emitted tasks grade 1.0 on exact right answers and fail on wrong answers.
    by_kind = {t.task_kind: t for t in rendered_ui.tasks}
    assert set(by_kind.keys()) == {"fields", "layout", "mcq"}

    # 3a. document_fields.v1
    f_task = by_kind["fields"]
    assert f_task.verifier_id == "document_fields.v1"
    f_ok = document_fields_verifier(
        PredictionRecord(
            task="ui:f:ok",
            family=f_task.family,
            language="en",
            script="Latn",
            answer=json.dumps(f_task.reference),
            kind="fields",
            reference=f_task.reference,
            metadata=f_task.metadata,
        )
    )
    assert f_ok.status == Status.PASSED and f_ok.score == 1.0
    f_bad = document_fields_verifier(
        PredictionRecord(
            task="ui:f:bad",
            family=f_task.family,
            language="en",
            script="Latn",
            answer=json.dumps({k: "WRONG_VALUE" for k in f_task.reference}),
            kind="fields",
            reference=f_task.reference,
            metadata=f_task.metadata,
        )
    )
    assert f_bad.status == Status.FAILED and f_bad.score == 0.0

    # 3b. layout_detection.v1
    l_task = by_kind["layout"]
    assert l_task.verifier_id == "layout_detection.v1"
    l_ok = layout_detection_verifier(
        PredictionRecord(
            task="ui:l:ok",
            family=l_task.family,
            language="en",
            script="Latn",
            answer=json.dumps(l_task.reference),
            kind="boxes",
            reference=l_task.reference,
            metadata=l_task.metadata,
        )
    )
    assert l_ok.status == Status.PASSED and l_ok.score == 1.0
    l_bad = layout_detection_verifier(
        PredictionRecord(
            task="ui:l:bad",
            family=l_task.family,
            language="en",
            script="Latn",
            answer=json.dumps([{"label": "title", "bbox": [0, 0, 5, 5]}]),
            kind="boxes",
            reference=l_task.reference,
            metadata=l_task.metadata,
        )
    )
    assert l_bad.status == Status.FAILED and (l_bad.score or 0.0) < 0.5

    # 3c. mcq_vqa.v1
    m_task = by_kind["mcq"]
    assert m_task.verifier_id == "mcq_vqa.v1"
    m_ok = mcq_vqa_verifier(
        PredictionRecord(
            task="ui:m:ok",
            family=m_task.family,
            language="en",
            script="Latn",
            answer=str(m_task.reference),
            kind="choice",
            reference=m_task.reference,
            metadata=m_task.metadata,
        )
    )
    assert m_ok.status == Status.PASSED and m_ok.score == 1.0
    m_bad = mcq_vqa_verifier(
        PredictionRecord(
            task="ui:m:bad",
            family=m_task.family,
            language="en",
            script="Latn",
            answer=_wrong_choice(str(m_task.reference)),
            kind="choice",
            reference=m_task.reference,
            metadata=m_task.metadata,
        )
    )
    assert m_bad.status == Status.FAILED and m_bad.score == 0.0


def test_ui_validator_rejects_overflow_and_offscreen_elements() -> None:
    spec = SynthSpec(modality="multimodal_vqa", domain="ui", count=1, seed=11)
    screen = generate_ui_screen_spec(spec, seed=11, split="train", screen_type="dashboard")

    # Create a real non-blank 1280x800 PNG via Pillow for unit testing the validator.
    im = Image.new("RGB", (1280, 800), (240, 240, 240))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    # Viewport overflow must be rejected.
    overflow_page = RenderedPage(
        png=png_bytes,
        finished=True,
        errors=(),
        unavailable=False,
        readback={
            "viewport": {
                "width": 1280,
                "height": 800,
                "scrollWidth": 1400,
                "scrollHeight": 800,
                "devicePixelRatio": 1,
            },
            "elements": [
                {
                    "key": "page_title",
                    "role": "title",
                    "field_type": "title",
                    "innerText": "Title",
                    "textContent": "Title",
                    "rect": {"x": 10, "y": 10, "width": 200, "height": 30},
                    "overflow": False,
                    "visible": True,
                    "fontFamily": "sans-serif",
                }
            ],
        },
    )
    ok, reason, *_ = validate_ui_readback_and_extract_boxes(overflow_page, screen)
    assert ok is False and reason == "viewport_overflow"

    # Offscreen element must be rejected.
    offscreen_page = RenderedPage(
        png=png_bytes,
        finished=True,
        errors=(),
        unavailable=False,
        readback={
            "viewport": {
                "width": 1280,
                "height": 800,
                "scrollWidth": 1280,
                "scrollHeight": 800,
                "devicePixelRatio": 1,
            },
            "elements": [
                {
                    "key": "btn_off",
                    "role": "button",
                    "field_type": "text",
                    "innerText": "Go",
                    "textContent": "Go",
                    "rect": {"x": 1250, "y": 10, "width": 80, "height": 30},
                    "overflow": False,
                    "visible": True,
                    "fontFamily": "sans-serif",
                }
            ],
        },
    )
    ok2, reason2, *_ = validate_ui_readback_and_extract_boxes(offscreen_page, screen)
    assert ok2 is False and reason2 == "offscreen_gt:btn_off"


def test_ui_mcq_grounded_no_answer_leak_and_split_disjoint_templates(
    live_chromium: str,
) -> None:
    """P1-12: UI MCQs must be visually grounded, leak zero answer text, and split templates."""
    assert set(TRAIN_UI_MCQ_TEMPLATE_IDS).isdisjoint(set(TEST_UI_MCQ_TEMPLATE_IDS))

    spec = SynthSpec(modality="multimodal_vqa", domain="ui", count=1, seed=909)
    train_templates: set[str] = set()
    test_templates: set[str] = set()

    for split in ("train", "validation", "test"):
        for idx, screen_type in enumerate(SCREEN_TYPES):
            for offset in range(2):
                seed = 8000 + idx * 31 + offset * 7 + (1000 if split == "test" else 0)
                screen = generate_ui_screen_spec(
                    spec, seed=seed, split=split, screen_type=screen_type
                )
                rendered_ui, err = render_ui_screen(
                    screen, seed=seed ^ 0x1234, task_types=("mcq",)
                )
                assert err is None and rendered_ui is not None, f"{split}/{screen_type}: {err}"
                assert len(rendered_ui.tasks) == 1
                mcq = rendered_ui.tasks[0]
                assert mcq.verifier_id == "mcq_vqa.v1"

                # Legacy keyword-matching intent prompt must never appear.
                assert "should you click to" not in mcq.prompt.lower()

                question_stem = mcq.prompt.split("\n\n")[0]
                correct_text = str(mcq.metadata["options"][mcq.reference])
                assert correct_text.lower() not in question_stem.lower()
                assert not _question_leaks_answer(question_stem, correct_text), (
                    f"UI MCQ leaked answer {correct_text!r} in {question_stem!r}"
                )

                tid = str(mcq.metadata["mcq_template_id"])
                if split == "test":
                    assert tid in TEST_UI_MCQ_TEMPLATE_IDS
                    test_templates.add(tid)
                else:
                    assert tid in TRAIN_UI_MCQ_TEMPLATE_IDS
                    train_templates.add(tid)

                dec = mcq_vqa_verifier(
                    PredictionRecord(
                        task=f"ui:{split}:{screen_type}:{offset}",
                        family=mcq.family,
                        language="en",
                        script="Latn",
                        answer=str(mcq.reference),
                        kind="choice",
                        reference=mcq.reference,
                        metadata=mcq.metadata,
                    )
                )
                assert dec.status == Status.PASSED and dec.score == 1.0

    assert len(train_templates) >= 2 and len(test_templates) >= 2
    assert train_templates.isdisjoint(test_templates)


# --- 4. DesignWorld & Watercolour brief minting ---------------------------------------------


def test_designworld_and_watercolour_brief_minting_and_grading() -> None:
    dw_spec = SynthSpec(
        modality="multimodal_vqa",
        domain="design_briefs",
        count=8,
        seed=505,
        splits=(0.6, 0.2, 0.2),
    )
    dw_tasks = mint_design_briefs(dw_spec)
    assert len(dw_tasks) == 8
    assert all(isinstance(t, dw_pack.DesignTaskSpec) for t in dw_tasks)
    assert all(t.document["schema"] == dw_pack.DESIGN_DOCUMENT_SCHEMA for t in dw_tasks)
    assert all(dw_pack.compute_step_budget(t.document) >= 72 for t in dw_tasks)

    dw_rows, dw_stats = generate_multimodal_rows(dw_spec)
    assert len(dw_rows) == 8
    assert dw_stats.accepted == 8 and dw_stats.skipped == 0

    train_dw_palettes = set()
    test_dw_palettes = set()
    train_dw_skins = set()
    test_dw_skins = set()
    forbidden_unreadable_keys = {"canvas_width", "canvas_height", "step_budget"}
    for row in dw_rows:
        _assert_non_blank_png(row.media_bytes, min_w=200, min_h=200)
        labels = json.loads(row.labels_json)
        if row.split == "test":
            test_dw_palettes.add(labels["palette_id"])
            test_dw_skins.add(labels["skin"])
        else:
            train_dw_palettes.add(labels["palette_id"])
            train_dw_skins.add(labels["skin"])
        ref = json.loads(row.reference_json)
        meta = json.loads(row.metadata_json)
        # P1-13: only visually readable canvas fields; zero canvas_width/canvas_height/step_budget.
        assert forbidden_unreadable_keys.isdisjoint(ref.keys()), f"unreadable keys in {ref}"
        assert set(ref.keys()) == {"headline", "subtitle", "element_count"}
        assert set(meta["field_types"].keys()) == set(ref.keys())
        dec = document_fields_verifier(
            PredictionRecord(
                task=row.row_key,
                family=row.family,
                language=row.language,
                script=row.script,
                answer=json.dumps(ref),
                kind="fields",
                reference=ref,
                metadata=meta,
            )
        )
        assert dec.status == Status.PASSED and dec.score == 1.0

    assert train_dw_palettes and test_dw_palettes
    assert train_dw_palettes.isdisjoint(test_dw_palettes)
    assert train_dw_skins.isdisjoint(test_dw_skins)
    assert test_dw_palettes <= {p[0] for p in DESIGN_TEST_PALETTES}
    assert train_dw_palettes <= {p[0] for p in DESIGN_TRAIN_PALETTES}
    assert test_dw_skins <= set(DESIGN_TEST_SKINS)
    assert train_dw_skins <= set(DESIGN_TRAIN_SKINS)

    # Watercolour briefs
    wc_spec = SynthSpec(
        modality="multimodal_vqa",
        domain="watercolour_briefs",
        count=8,
        seed=606,
        splits=(0.6, 0.2, 0.2),
    )
    wc_tasks = mint_watercolour_briefs(wc_spec)
    assert len(wc_tasks) == 8
    assert all(isinstance(t, wc_pack.WatercolourTaskSpec) for t in wc_tasks)
    assert all("brush." in t.system_prompt for t in wc_tasks)
    # Test subjects must NEVER overlap built-in TRAIN_SUBJECTS or synthesized train subjects.
    wc_train_subjects = {t.subject for t in wc_tasks if t.split == "train"}
    wc_test_subjects = {t.subject for t in wc_tasks if t.split == "test"}
    assert wc_train_subjects and wc_test_subjects
    assert wc_test_subjects.isdisjoint(wc_train_subjects)
    assert wc_test_subjects.isdisjoint(set(wc_pack.TRAIN_SUBJECTS))

    wc_rows, wc_stats = generate_multimodal_rows(wc_spec)
    assert len(wc_rows) == 8
    assert wc_stats.accepted == 8 and wc_stats.skipped == 0
    for row in wc_rows:
        _assert_non_blank_png(row.media_bytes, min_w=300, min_h=200)
        ref = json.loads(row.reference_json)
        meta = json.loads(row.metadata_json)
        # P1-13: zero canvas_width/canvas_height/step_budget; visible card fields only.
        assert forbidden_unreadable_keys.isdisjoint(ref.keys()), f"unreadable keys in {ref}"
        assert set(ref.keys()) == {"subject", "palette_mood"}
        assert set(meta["field_types"].keys()) == set(ref.keys())
        dec = document_fields_verifier(
            PredictionRecord(
                task=row.row_key,
                family=row.family,
                language=row.language,
                script=row.script,
                answer=json.dumps(ref),
                kind="fields",
                reference=ref,
                metadata=meta,
            )
        )
        assert dec.status == Status.PASSED and dec.score == 1.0


# --- 5. Held-out disjointness, determinism across 2 runs, and full E2E corpus seal ----------


def test_mixed_factory_heldout_disjointness_determinism_and_corpora_verify_e2e(
    live_chromium: str,
    tmp_path: Path,
) -> None:
    # Verify static disjointness guarantees.
    assert set(TRAIN_PALETTES).isdisjoint(set(TEST_PALETTES))
    assert set(TRAIN_LAYOUT_VARIANTS).isdisjoint(set(TEST_LAYOUT_VARIANTS))
    assert set(TRAIN_UI_THEMES).isdisjoint(set(TEST_UI_THEMES))

    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="mixed",
        count=6,  # 3 charts + 3 UI screens
        seed=707,
        splits=(0.5, 0.17, 0.33),
        extra={"questions_per_chart": 2},
    )

    out_a = tmp_path / "bundle_a"
    out_b = tmp_path / "bundle_b"
    rows_a = tmp_path / "rows_a"
    rows_b = tmp_path / "rows_b"

    sealed_a = build_multimodal_corpus(spec, out_a, rows_dir=rows_a)
    sealed_b = build_multimodal_corpus(spec, out_b, rows_dir=rows_b)

    # Exact determinism across 2 full Chromium-backed builds!
    assert sealed_a.document.snapshot == sealed_b.document.snapshot
    assert sealed_a.suite.digest == sealed_b.suite.digest
    assert [s.sha256 for s in sealed_a.document.shards] == [
        s.sha256 for s in sealed_b.document.shards
    ]
    assert sealed_a.blind_handles == sealed_b.blind_handles
    assert sealed_a.index_report.media_bytes_read == 0
    assert sealed_a.evaluation_only is False

    # Inspect rows directly to verify held-out palette/theme disjointness across splits.
    rows, stats = generate_multimodal_rows(spec)
    assert stats.accepted == 6 and stats.skipped == 0
    chart_train_pals = set()
    chart_test_pals = set()
    ui_train_themes = set()
    ui_test_themes = set()
    splits_by_doc: dict[str, set[str]] = {}
    for r in rows:
        splits_by_doc.setdefault(r.doc_id, set()).add(r.split)
        labels = json.loads(r.labels_json)
        if labels.get("domain") == "charts":
            if r.split == "test":
                chart_test_pals.add(labels["palette_id"])
            else:
                chart_train_pals.add(labels["palette_id"])
        elif labels.get("domain") == "ui":
            if r.split == "test":
                ui_test_themes.add(labels["theme_id"])
            else:
                ui_train_themes.add(labels["theme_id"])

    # Zero doc_id overlap across splits.
    assert all(len(s) == 1 for s in splits_by_doc.values())
    assert chart_train_pals <= set(TRAIN_PALETTES)
    assert chart_test_pals <= set(TEST_PALETTES)
    assert chart_train_pals.isdisjoint(chart_test_pals)
    assert ui_train_themes <= set(TRAIN_UI_THEMES)
    assert ui_test_themes <= set(TEST_UI_THEMES)
    assert ui_train_themes.isdisjoint(ui_test_themes)

    # load_corpus_suite(..., verify_hosted_license=True) + CLI `corpora verify --hosted`.
    assert is_corpus_bundle(out_a / "suite")
    suite, doc, blind = load_corpus_suite(out_a / "suite", verify_hosted_license=True)
    assert suite.corpus.license.spdx == SYNTHETIC_LICENSE_SPDX
    assert doc.snapshot == sealed_a.document.snapshot
    assert len(blind) >= 1
    assert corpora_cli_main(["verify", "--bundle", str(out_a), "--hosted"]) == 0

    # Serve through CorpusReleases and open a train episode end-to-end.
    releases = CorpusReleases(
        [(out_a / "environment", out_a / "suite")],
        access=CorpusAccess(root=out_a),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(suite.name, split="train", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "image"
        assert isinstance(parts[1], str) and len(parts[1]) > 10
    finally:
        releases.close()


def test_mixed_corpus_grades_every_task_with_exact_reference_e2e(
    live_chromium: str,
    tmp_path: Path,
) -> None:
    """P0-1 + P1-11/12 E2E: Mixed chart/UI corpus grades EVERY task across all 4 verifiers -> 100% PASS."""
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="mixed",
        count=8,  # 4 charts + 4 UI screens across train/validation/test
        seed=1234,
        splits=(0.5, 0.25, 0.25),
        extra={"questions_per_chart": 2},
    )
    out_dir = tmp_path / "mixed_e2e"
    rows, stats = generate_multimodal_rows(spec)
    assert stats.accepted == 8 and stats.skipped == 0

    verifiers_in_rows = {r.verifier_id for r in rows}
    assert verifiers_in_rows == {
        "mcq_vqa.v1",
        "numeric_answer.v1",
        "document_fields.v1",
        "layout_detection.v1",
    }

    sealed = build_multimodal_corpus(spec, out_dir)
    assert sealed.suite.corpus.verifier_id == "synthetic_dispatch.v1"

    # Index exact ground-truth references by (split, prompt) so we can answer every episode.
    refs_by_key: dict[tuple[str, str], list[tuple[str, str, object]]] = {}
    for r in rows:
        refs_by_key.setdefault((r.split, r.prompt), []).append(
            (r.verifier_id, r.kind, json.loads(r.reference_json))
        )

    releases = CorpusReleases(
        [(out_dir / "environment", out_dir / "suite")],
        access=CorpusAccess(root=out_dir),
        verify_hosted_license=True,
    )
    graded_count = 0
    verifiers_passed: set[str] = set()
    try:
        splits_counts: dict[str, int] = {}
        for g in sealed.document.groups:
            splits_counts[g.split] = splits_counts.get(g.split, 0) + g.count

        for split_name, total_in_split in sorted(splits_counts.items()):
            for idx in range(total_in_split):
                ep = releases.open_episode(
                    sealed.suite.name,
                    split=split_name,
                    index=idx,
                    task=None,
                )
                try:
                    parts = from_wire(ep.blocks)
                    assert isinstance(parts[0], Media) and parts[0].kind == "image"
                    prompt_text = str(parts[1])
                    candidates = refs_by_key[(split_name, prompt_text)]
                    verifier_id, kind, ref_val = candidates.pop(0)
                    if kind in ("fields", "boxes"):
                        ep.set_answer(json.dumps(ref_val))
                    else:
                        ep.set_answer(str(ref_val))
                    dec = releases.grade(ep)
                    assert dec.status == Status.PASSED, (
                        f"split={split_name} idx={idx} verifier={verifier_id} failed: {dec}"
                    )
                    assert dec.score == 1.0
                    graded_count += 1
                    verifiers_passed.add(verifier_id)
                finally:
                    ep.close()
    finally:
        releases.close()

    assert graded_count == len(rows)
    assert verifiers_passed == {
        "mcq_vqa.v1",
        "numeric_answer.v1",
        "document_fields.v1",
        "layout_detection.v1",
    }


def test_unsupported_domain_raises_value_error() -> None:
    bad_spec = SynthSpec(modality="multimodal_vqa", domain="nonexistent_domain", count=2)
    with pytest.raises(ValueError, match="Unsupported multimodal domain"):
        generate_multimodal_rows(bad_spec)


def test_wave0_materialize_visual_prompt_keys_tolerances_and_multi_task(
    live_chromium: str,
) -> None:
    """Wave 0: prompt key preservation, chart tolerance propagation, and full UI/VQA tasks."""
    from fi.alk.harness.corpora.verdict import grade_multi_task
    from fi.alk.synth.multimodal import materialize_visual

    # 1. Prompt override on design_brief & watercolour appends exact JSON keys
    dw = materialize_visual(
        {"domain": "design_brief", "prompt": "Describe this design mockup."},
        seed=11,
        split="train",
    )
    for k in ("element_count", "headline", "subtitle"):
        assert k in dw.prompt

    wc = materialize_visual(
        {"domain": "watercolour", "prompt": "Summarize this painting brief."},
        seed=12,
        split="train",
    )
    for k in ("palette_mood", "subject"):
        assert k in wc.prompt

    # 2. Unlabeled chart carries its 5%+ rel_tol and abs_tol into verifier_config, tasks, & metadata
    chart_res = materialize_visual(
        {
            "domain": "charts",
            "chart_type": "bar",
            "qa_types": ["value_readoff"],
            "extra": {"data_labels_shown": False},
        },
        seed=42,
        split="train",
    )
    assert chart_res.quality["passed"] is True
    assert chart_res.verifier_id == "numeric_answer.v1"
    vc = chart_res.ground_truth["verifier_config"]
    assert vc["rel_tol"] >= 0.05
    assert vc["abs_tol"] >= 1.0
    assert chart_res.metadata["rel_tol"] == vc["rel_tol"]
    assert chart_res.metadata["abs_tol"] == vc["abs_tol"]
    assert len(chart_res.ground_truth["tasks"]) >= 1
    assert chart_res.ground_truth["tasks"][0]["rel_tol"] == vc["rel_tol"]
    assert chart_res.ground_truth["tasks"][0]["expected"] == chart_res.ground_truth["reference"]

    # Verify a 4% off answer PASSES with propagated tolerance (would fail 1% default!)
    ref_val = float(chart_res.ground_truth["reference"])
    approx_ans = str(round(ref_val * 1.04, 4))
    dec_tol = numeric_answer_verifier(
        PredictionRecord(
            task="w0.chart.tol",
            family="numeric",
            language="en",
            script="Latn",
            answer=approx_ans,
            kind="number",
            reference=ref_val,
            metadata=dict(chart_res.metadata),
        )
    )
    assert dec_tol.status is Status.PASSED

    # 3. UI materialization preserves custom prompt keys AND stores ALL tasks for multi-task grading
    ui_res = materialize_visual(
        {
            "domain": "ui",
            "screen_type": "dashboard",
            "prompt": "Inspect this SaaS dashboard screen.",
        },
        seed=73,
        split="train",
    )
    assert ui_res.quality["passed"] is True
    for k in ui_res.ground_truth["fields"]:
        assert k in ui_res.prompt
    ui_tasks = ui_res.ground_truth["tasks"]
    assert len(ui_tasks) >= 2
    assert all("verifier_id" in t and "expected" in t and "required" in t for t in ui_tasks)

    # Grading all UI tasks via grade_multi_task passes only when ALL tasks are answered!
    all_ui_answers = {t["task_id"]: t["expected"] for t in ui_tasks}
    dec_all = grade_multi_task(
        ui_tasks,
        all_ui_answers,
        image_size=(ui_res.metadata["image_width"], ui_res.metadata["image_height"]),
        base_metadata=dict(ui_res.metadata),
    )
    assert dec_all.status is Status.PASSED
    assert dec_all.provenance["details"]["passed_tasks"] == len(ui_tasks)

    only_first = {ui_tasks[0]["task_id"]: ui_tasks[0]["expected"]}
    dec_only_first = grade_multi_task(
        ui_tasks,
        only_first,
        image_size=(ui_res.metadata["image_width"], ui_res.metadata["image_height"]),
        base_metadata=dict(ui_res.metadata),
    )
    assert dec_only_first.status is Status.FAILED
    assert dec_only_first.provenance["details"]["passed_tasks"] == 1
