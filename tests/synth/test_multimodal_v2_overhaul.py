"""Wave 1D tests: Multimodal VQA & SaaS UI Overhaul.

Covers:
1. 5 new real SVG chart types (dual_axis, waterfall, heatmap, scatter_regression, annotated_timeseries)
2. Dual-axis right-axis read-off equals underlying data (and zero fake HTML badges)
3. Controlled ~10% ties with "Tie" MCQ option
4. Strict ValueError on unknown QA types
5. Dense 1440x900 6-panel BI dashboards with multi-hop QA, answer-changing footnotes & critic
6. 5 SaaS UI skins (1440x900 & 375x812), data-gt-id, and real elementFromPoint stacking occlusion
7. bbox_grounding.v1 & table_qa.v1 verifiers (including strict INV-2 no-leak checks)
"""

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

from fi.alk.harness.browser_door import find_chromium
from fi.alk.harness.corpora._verdict_vqa import (
    VQA_VERIFIER_REGISTRY,
    bbox_grounding_verifier,
    table_qa_verifier,
)
from fi.alk.harness.corpora.verdict import (
    PredictionRecord,
    mcq_vqa_verifier,
    numeric_answer_verifier,
)
from fi.alk.harness.page_render import DOM_GT_READBACK_JS, render_page
from fi.alk.harness.terminal_verdict import Status
from fi.alk.synth import SynthSpec
from fi.alk.synth.multimodal.charts import (
    compute_chart_mark_geometry,
    generate_chart_spec,
    render_chart_png,
    render_chart_svg,
)
from fi.alk.synth.multimodal.critic import check_vqa_quality, critique_vqa
from fi.alk.synth.multimodal.dashboard import (
    DASHBOARD_HEIGHT,
    DASHBOARD_WIDTH,
    generate_dashboard_spec,
    render_dashboard,
)
from fi.alk.synth.multimodal.factory import (
    _apply_html_visual_mutations,
    generate_multimodal_rows,
    materialize_visual,
)
from fi.alk.synth.multimodal.qa import (
    generate_chart_qa,
    generate_dashboard_qa,
    make_dual_axis_peak_bar_qa,
    make_dual_axis_readoff_qa,
    make_event_value_qa,
    make_extremum_qa,
    make_heatmap_cell_qa,
    make_outlier_identification_qa,
    make_waterfall_bridge_qa,
)
from fi.alk.synth.multimodal.ui import (
    SAAS_SKINS,
    build_saas_screen_spec,
    extract_ui_grounding_targets,
    render_ui_screen,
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


def _assert_crisp_png(png: bytes, *, min_w: int = 300, min_h: int = 200) -> tuple[int, int]:
    assert png and png.startswith(b"\x89PNG\r\n\x1a\n")
    im = Image.open(io.BytesIO(png))
    im.load()
    w, h = im.size
    assert w >= min_w and h >= min_h
    stat = ImageStat.Stat(im.convert("RGB"))
    assert max(stat.stddev) > 2.0
    return w, h


# ---------------------------------------------------------------------------
# 1. New Real SVG Chart Types + Exact Mark Geometry + Dual-Axis Read-Off
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "chart_type",
    ["dual_axis", "waterfall", "heatmap", "scatter_regression", "annotated_timeseries"],
)
def test_new_svg_chart_types_render_exact_marks_and_png(
    live_chromium: str,
    chart_type: str,
) -> None:
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=501,
        extra={"data_labels_shown": True, "allow_controlled_ties": False},
    )
    chart = generate_chart_spec(spec, seed=501, split="train", chart_type=chart_type)  # type: ignore[arg-type]
    svg = render_chart_svg(chart, width=960, height=560)

    # Pure XML SVG with zero external URLs
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    urls = re.findall(r"https?://[^\s\"'<>]+", svg)
    assert set(urls) <= {"http://www.w3.org/2000/svg"}

    # Exact mark geometry in SVG pixel coordinates
    geom = compute_chart_mark_geometry(chart, width=960, height=560)
    assert len(geom["marks"]) >= len(chart.categories)
    assert geom["min_font_px"] >= 10.0
    for mark in geom["marks"]:
        x1, y1, x2, y2 = mark["bbox"]
        assert 0.0 <= x1 < x2 <= 960.0
        assert 0.0 <= y1 < y2 <= 560.0

    rendered = render_chart_png(chart, seed=42)
    assert rendered.finished is True and rendered.errors == ()
    _assert_crisp_png(rendered.png, min_w=640, min_h=400)


def test_dual_axis_right_axis_readoff_matches_underlying_series_and_no_fake_badge(
    live_chromium: str,
) -> None:
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=99,
        extra={"data_labels_shown": True, "allow_controlled_ties": False},
    )
    chart = generate_chart_spec(spec, seed=99, split="train", chart_type="dual_axis")
    assert len(chart.secondary_series_indices) == 1
    sec_idx = chart.secondary_series_indices[0]
    sec_series = chart.series[sec_idx]
    bar_series = chart.series[0]

    svg = render_chart_svg(chart)
    assert 'data-dual-axis="true"' in svg
    assert 'data-axis="right"' in svg
    assert "alk-dual-axis-badge" not in svg

    # Right-axis read-off MUST equal the exact underlying secondary series value
    ro = make_dual_axis_readoff_qa(chart, random.Random(7))
    assert ro is not None
    assert ro.metadata["axis"] == "right"
    cat_idx = chart.categories.index(ro.metadata["category"])
    assert float(ro.reference) == pytest.approx(sec_series.values[cat_idx])

    # Multi-hop dual-axis peak-to-bar QA
    peak_qa = make_dual_axis_peak_bar_qa(chart, random.Random(7))
    assert peak_qa is not None
    expected_peak_idx = max(range(len(sec_series.values)), key=lambda i: sec_series.values[i])
    assert peak_qa.metadata["peak_category"] == chart.categories[expected_peak_idx]
    assert float(peak_qa.reference) == pytest.approx(bar_series.values[expected_peak_idx])

    # Verify dual_axis_trap mutation NEVER injects fake HTML badge
    mut_html, applied = _apply_html_visual_mutations(
        "<html><head></head><body><svg></svg></body></html>",
        [{"op": "dual_axis_trap"}],
        is_chart=True,
    )
    assert "alk-dual-axis-badge" not in mut_html
    assert applied[0]["svg_dual_axis"] is True

    # Verify materialize_visual with dual_axis_trap produces real dual_axis chart
    mat = materialize_visual(
        {
            "domain": "charts",
            "chart_type": "bar",
            "qa_types": ["dual_axis_readoff"],
            "visual_mutations": [{"op": "dual_axis_trap"}],
        },
        seed=88,
        split="train",
    )
    assert mat.quality["passed"] is True
    assert mat.metadata["chart_type"] == "dual_axis"
    assert mat.ground_truth["secondary_y_label"]


def test_waterfall_heatmap_scatter_regression_timeseries_qa_exactness() -> None:
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=123,
        extra={"data_labels_shown": True, "allow_controlled_ties": False},
    )
    rng = random.Random(17)

    wf = generate_chart_spec(spec, seed=123, split="train", chart_type="waterfall")
    assert wf.waterfall_roles[0] == "total" and wf.waterfall_roles[-1] == "total"
    assert float(wf.series[0].values[-1]) == pytest.approx(
        wf.series[0].values[0] + sum(wf.series[0].values[1:-1]), abs=1e-6
    )
    wf_qa = make_waterfall_bridge_qa(wf, rng)
    assert wf_qa is not None
    step_idx = wf.categories.index(wf_qa.metadata["step_category"])
    assert float(wf_qa.reference) == pytest.approx(wf.waterfall_cumulative[step_idx])

    hm = generate_chart_spec(spec, seed=124, split="train", chart_type="heatmap")
    hm_qa = make_heatmap_cell_qa(hm, rng)
    assert hm_qa is not None
    r_i = hm.categories.index(hm_qa.metadata["row"])
    c_i = next(i for i, s in enumerate(hm.series) if s.name == hm_qa.metadata["col"])
    assert float(hm_qa.reference) == pytest.approx(hm.series[c_i].values[r_i])

    sr = generate_chart_spec(spec, seed=125, split="train", chart_type="scatter_regression")
    assert "slope" in sr.regression_stats and "r_squared" in sr.regression_stats
    assert len(sr.regression_stats["outlier_indices"]) == 1
    sr_qa = make_outlier_identification_qa(sr, rng)
    assert sr_qa is not None
    assert sr_qa.metadata["options"][sr_qa.reference] == sr.regression_stats["outlier_points"][0]["category"]

    ts = generate_chart_spec(spec, seed=126, split="train", chart_type="annotated_timeseries")
    assert len(ts.event_annotations) >= 1 and len(ts.regime_bands) >= 1
    ts_qa = make_event_value_qa(ts, rng)
    assert ts_qa is not None
    assert float(ts_qa.reference) == pytest.approx(ts.event_annotations[0]["value"])


# ---------------------------------------------------------------------------
# 2. Controlled Ties (~10%) & Strict Unknown QA Type Validation
# ---------------------------------------------------------------------------


def test_controlled_ties_produce_tie_mcq_and_approximate_ten_percent_rate() -> None:
    # Explicit forced tie
    spec_force = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=42,
        extra={"data_labels_shown": True, "force_tie": "argmax"},
    )
    tied_chart = generate_chart_spec(spec_force, seed=42, split="train", chart_type="bar")
    assert tied_chart.controlled_tie is True
    assert tied_chart.tied_extremum_mode == "argmax"
    qa = make_extremum_qa(tied_chart, random.Random(5), mode="argmax")
    assert qa is not None
    assert qa.metadata.get("is_tie") is True
    assert qa.metadata["options"][qa.reference] == "Tie"
    dec = mcq_vqa_verifier(
        PredictionRecord(
            task="tie:ok",
            family="chart_argmax",
            language="en",
            script="Latn",
            answer=str(qa.reference),
            kind="choice",
            reference=qa.reference,
            metadata=qa.metadata,
        )
    )
    assert dec.status is Status.PASSED and dec.score == 1.0

    # Natural ~10% rate across 120 seeds
    spec_nat = SynthSpec(modality="multimodal_vqa", domain="charts", count=1, seed=1)
    tie_count = sum(
        1
        for s in range(120)
        if generate_chart_spec(spec_nat, seed=1000 + s, split="train", chart_type="bar").controlled_tie
    )
    assert 3 <= tie_count <= 28, f"expected ~10% controlled ties out of 120, got {tie_count}"


def test_unknown_qa_type_raises_value_error() -> None:
    spec = SynthSpec(modality="multimodal_vqa", domain="charts", count=1, seed=7)
    chart = generate_chart_spec(spec, seed=7, split="train", chart_type="bar")
    with pytest.raises(ValueError, match="Unknown QA type"):
        generate_chart_qa(chart, seed=7, qa_types=["nonexistent_qa_family"])

    dash = generate_dashboard_spec(seed=7, split="train")
    with pytest.raises(ValueError, match="Unknown QA type"):
        generate_dashboard_qa(dash, seed=7, qa_types=["hallucinated_hop"])

    with pytest.raises(ValueError, match="Unknown QA type"):
        materialize_visual(
            {"domain": "charts", "chart_type": "bar", "qa_types": ["bogus_qa"]},
            seed=7,
            split="train",
        )


# ---------------------------------------------------------------------------
# 3. 1440x900 6-Panel BI Dashboard + Multi-Hop QA + Footnote Flip + Critic
# ---------------------------------------------------------------------------


def test_six_panel_bi_dashboard_multihop_footnote_flip_and_critic(
    live_chromium: str,
) -> None:
    dash = generate_dashboard_spec(seed=2026, split="train")
    assert dash.viewport_width == DASHBOARD_WIDTH == 1440
    assert dash.viewport_height == DASHBOARD_HEIGHT == 900
    assert len(dash.panels) == 6
    assert sum(1 for c in dash.kpi_cards if c.badge_color == "red") == 1
    assert len(dash.footnotes) >= 2

    rendered, err = render_dashboard(dash, seed=2026)
    assert err is None and rendered is not None
    w, h = _assert_crisp_png(rendered.png, min_w=1400, min_h=880)
    assert (w, h) == (1440, 900)

    # Multi-hop QA across all 5 dashboard QA types
    qas = generate_dashboard_qa(
        dash,
        seed=2026,
        qa_types=[
            "footnote_restatement",
            "red_kpi_minus_table",
            "dual_axis_peak_bar",
            "cross_panel_waterfall_table",
            "table_extraction",
        ],
        max_questions=5,
    )
    assert len(qas) == 5
    by_type = {q.qa_type: q for q in qas}

    # Every question records explicit non-empty evidence_panels
    for q in qas:
        assert len(q.evidence_panels) >= 1
        assert q.metadata["evidence_panels"] == list(q.evidence_panels)

    # Footnote restatement MUST mathematically flip the answer!
    fn_qa = by_type["footnote_restatement"]
    raw_val = float(fn_qa.metadata["raw_value"])
    restated_val = float(fn_qa.reference)
    assert fn_qa.metadata["footnote_flipped_answer"] is True
    assert abs(restated_val - raw_val) >= 5.0
    assert "footnotes_panel" in fn_qa.evidence_panels

    # Restated value PASSES numeric_answer.v1; raw un-restated value FAILS!
    pass_dec = numeric_answer_verifier(
        PredictionRecord(
            task="dash:fn:pass",
            family="dashboard_footnote_restatement",
            language="en",
            script="Latn",
            answer=str(restated_val),
            kind="number",
            reference=fn_qa.reference,
            metadata=fn_qa.metadata,
        )
    )
    fail_dec = numeric_answer_verifier(
        PredictionRecord(
            task="dash:fn:raw",
            family="dashboard_footnote_restatement",
            language="en",
            script="Latn",
            answer=str(raw_val),
            kind="number",
            reference=fn_qa.reference,
            metadata=fn_qa.metadata,
        )
    )
    assert pass_dec.status is Status.PASSED and pass_dec.score == 1.0
    assert fail_dec.status is Status.FAILED

    # Table extraction grades 1.0 via table_qa.v1
    tbl_qa = by_type["table_extraction"]
    assert tbl_qa.verifier_id == "table_qa.v1"
    tbl_dec = table_qa_verifier(
        PredictionRecord(
            task="dash:tbl:ok",
            family="dashboard_table",
            language="en",
            script="Latn",
            answer=json.dumps(tbl_qa.reference),
            kind="table",
            reference=tbl_qa.reference,
            metadata=tbl_qa.metadata,
        )
    )
    assert tbl_dec.status is Status.PASSED and tbl_dec.score == 1.0

    # VQA critic passes cleanly on real 6-panel dashboard!
    full_gt = {
        **rendered.ground_truth,
        "tasks": [
            {
                "qa_type": q.qa_type,
                "reference": q.reference,
                "verifier_id": q.verifier_id,
                "kind": q.kind,
                "evidence_panels": list(q.evidence_panels),
                "metadata": dict(q.metadata),
            }
            for q in qas
        ],
    }
    assert critique_vqa(full_gt) == []
    assert check_vqa_quality(full_gt).passed is True

    # End-to-end materialize_visual(domain="dashboard") + generate_multimodal_rows
    mat = materialize_visual({"domain": "dashboard"}, seed=77, split="test")
    assert mat.quality["passed"] is True
    assert mat.metadata["panel_count"] == 6
    assert mat.ground_truth["critic_issues"] == []

    rows, stats = generate_multimodal_rows(
        SynthSpec(modality="multimodal_vqa", domain="dashboard", count=1, seed=77)
    )
    assert stats.accepted == 1 and len(rows) >= 2


def test_vqa_critic_catches_all_defect_categories() -> None:
    bad_gt = {
        "domain": "dashboard",
        "panels": [
            {"panel_id": "p1", "visible": True, "occluded": True, "bbox": [0, 0, 200, 200]},
            {"panel_id": "p2", "visible": True, "occluded": False, "bbox": [210, 0, 410, 200]},
        ],
        "evidence_panels": ["p1", "missing_panel"],
        "label_boxes": [
            {"panel_id": "p2", "bbox": [10, 10, 60, 25]},
            {"panel_id": "p2", "bbox": [40, 15, 90, 30]},
        ],
        "min_text_px": 8.0,
        "tasks": [
            {
                "verifier_id": "mcq_vqa.v1",
                "kind": "choice",
                "reference": "A",
                "options": {"A": "100", "B": "100", "C": "500", "D": "120"},
            }
        ],
        "interactive_elements": [
            {"gt_id": "dup_btn"},
            {"gt_id": "dup_btn"},
        ],
        "grounding_targets": [
            {"gt_id": "occl_btn", "occluded": True, "center_hit": False, "clickable": False},
        ],
        "footnotes": [
            {"raw_value": 50.0, "adjustment_op": "add", "adjustment_amount": 10.0, "restated_value": 99.0}
        ],
    }
    issues = critique_vqa(bad_gt)
    joined = " | ".join(issues)
    assert "dashboard_panel_count_lt_4" in joined
    assert "occluded_evidence_panel:p1" in joined
    assert "missing_evidence_panel:missing_panel" in joined
    assert "label_collision:p2:0_1" in joined
    assert "min_text_height_below_10px" in joined
    assert "mcq_duplicate_option" in joined
    assert "mcq_distractor_out_of_range" in joined
    assert "duplicate_gt_id:dup_btn" in joined
    assert "occluded_grounding_target:occl_btn" in joined
    assert "grounding_target_center_miss:occl_btn" in joined
    assert "footnote_math_mismatch:0" in joined


# ---------------------------------------------------------------------------
# 4. SaaS UI Component Kit (5 Skins, 1440x900 & 375x812) & Real Occlusion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skin", SAAS_SKINS)
def test_saas_ui_five_skins_desktop_and_unique_gt_ids(
    live_chromium: str,
    skin: str,
) -> None:
    screen = build_saas_screen_spec(
        skin=skin,  # type: ignore[arg-type]
        seed=404,
        split="train",
        viewport_preset="desktop_1440",
    )
    rendered_ui, err = render_ui_screen(
        screen,
        seed=404,
        task_types=("fields", "grounding", "table_qa"),
    )
    assert err is None and rendered_ui is not None
    assert (rendered_ui.image_width, rendered_ui.image_height) == (1440, 900)
    _assert_crisp_png(rendered_ui.png, min_w=1400, min_h=880)

    # Every interactive element must have a unique data-gt-id!
    interactive = rendered_ui.grounding["interactive_elements"]
    assert len(interactive) >= 10
    gt_ids = [el["gt_id"] for el in interactive]
    assert len(gt_ids) == len(set(gt_ids))

    # Disabled & aria-disabled buttons must be excluded from clickable grounding GT!
    disabled_ids = set(rendered_ui.grounding["excluded_disabled_ids"])
    assert len(disabled_ids) == 2
    clickable_ids = {el["gt_id"] for el in rendered_ui.grounding["clickable_targets"]}
    assert clickable_ids.isdisjoint(disabled_ids)

    by_kind = {t.task_kind: t for t in rendered_ui.tasks}
    assert set(by_kind) == {"fields", "grounding", "table_qa"}
    g_task = by_kind["grounding"]
    assert g_task.verifier_id == "bbox_grounding.v1"
    assert g_task.metadata["target_gt_id"] in clickable_ids
    assert g_task.metadata["target_gt_id"] not in disabled_ids

    # Center of target bbox MUST pass bbox_grounding_verifier
    x1, y1, x2, y2 = g_task.reference
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    g_dec = bbox_grounding_verifier(
        PredictionRecord(
            task=f"ui:{skin}:g",
            family="ui_grounding",
            language="en",
            script="Latn",
            answer=json.dumps([cx, cy]),
            kind="bbox",
            reference=g_task.reference,
            metadata=g_task.metadata,
        )
    )
    assert g_dec.status is Status.PASSED and g_dec.score == 1.0


def test_saas_ui_mobile_375x812_and_real_elementfrompoint_occlusion(
    live_chromium: str,
) -> None:
    # 1. 375x812 mobile kit renders cleanly
    mobile_screen = build_saas_screen_spec(
        skin="payments_dashboard",
        seed=55,
        split="test",
        viewport_preset="mobile_375",
    )
    rendered_mob, err_mob = render_ui_screen(
        mobile_screen,
        seed=55,
        task_types=("fields", "grounding"),
    )
    assert err_mob is None and rendered_mob is not None
    assert (rendered_mob.image_width, rendered_mob.image_height) == (375, 812)

    # 2. Real stacking occlusion via open dropdown menu covering underlying action button
    occl_screen = build_saas_screen_spec(
        skin="cloud_console",
        seed=66,
        split="train",
        viewport_preset="desktop_1440",
        overlays=("dropdown", "toast"),
    )
    rendered_occl, err_occl = render_ui_screen(
        occl_screen,
        seed=66,
        task_types=("grounding",),
    )
    assert err_occl is None and rendered_occl is not None

    # First action button (btn_launch_instance) sits directly beneath dropdown_menu -> MUST be occluded!
    excluded_occl = set(rendered_occl.grounding["excluded_occluded_ids"])
    assert "btn_launch_instance" in excluded_occl
    occl_by_id = {e["gt_id"]: e for e in rendered_occl.grounding["occluded_targets"]}
    assert occl_by_id["btn_launch_instance"]["occluded"] is True
    assert occl_by_id["btn_launch_instance"]["clickable"] is False
    assert occl_by_id["btn_launch_instance"]["occluding_element_id"] is not None

    # Clickable grounding GT MUST exclude occluded and disabled controls!
    clickable_ids = {e["gt_id"] for e in rendered_occl.grounding["clickable_targets"]}
    assert "btn_launch_instance" not in clickable_ids
    g_task = rendered_occl.tasks[0]
    assert g_task.metadata["target_gt_id"] not in excluded_occl
    assert "btn_launch_instance" in g_task.metadata["excluded_occluded_ids"]

    # 3. Direct DOM_GT_READBACK_JS real <dialog open> occlusion test
    dialog_html = """<!doctype html>
    <html><head><style>
      body { margin: 0; padding: 40px; }
      #covered { position: fixed; left: 120px; top: 120px; width: 140px; height: 40px; }
      #clear { position: fixed; left: 500px; top: 120px; width: 140px; height: 40px; }
      dialog { position: fixed; left: 80px; top: 80px; width: 260px; height: 140px; margin: 0; z-index: 99; }
    </style></head><body>
      <button id="covered" data-gt="btn_covered" data-gt-id="btn_covered" data-gt-role="button">Covered</button>
      <button id="clear" data-gt="btn_clear" data-gt-id="btn_clear" data-gt-role="button">Clear</button>
      <dialog open data-gt="dlg_overlay" data-gt-id="dlg_overlay" data-gt-role="dialog">Blocking Modal</dialog>
    </body></html>"""
    page = render_page(dialog_html, width=800, height=400, readback=DOM_GT_READBACK_JS)
    assert page.finished and page.readback is not None
    g_info = extract_ui_grounding_targets(page.readback, image_width=800, image_height=400)
    assert "btn_covered" in g_info["excluded_occluded_ids"]
    assert {e["gt_id"] for e in g_info["clickable_targets"]} == {"btn_clear"}
    covered_el = next(e for e in g_info["occluded_targets"] if e["gt_id"] == "btn_covered")
    assert covered_el["occluding_element_id"] == "dlg_overlay"


# ---------------------------------------------------------------------------
# 5. bbox_grounding.v1 & table_qa.v1 Verifier Unit Tests (+ INV-2 Checks)
# ---------------------------------------------------------------------------


def test_bbox_grounding_verifier_points_boxes_and_inv2_safety() -> None:
    assert VQA_VERIFIER_REGISTRY["bbox_grounding.v1"] is bbox_grounding_verifier
    gt_box = [137.0, 243.0, 297.0, 313.0]

    def _run(ans: str) -> object:
        return bbox_grounding_verifier(
            PredictionRecord(
                task="bg:1",
                family="ui_grounding",
                language="en",
                script="Latn",
                answer=ans,
                kind="bbox",
                reference=gt_box,
            )
        )

    # Point inside -> PASSED, 1.0
    d_pt_hit = _run(json.dumps({"x": 200, "y": 270}))
    assert d_pt_hit.status is Status.PASSED and d_pt_hit.score == 1.0

    # Point outside -> FAILED, 0.0
    d_pt_miss = _run("[10, 10]")
    assert d_pt_miss.status is Status.FAILED and d_pt_miss.score == 0.0

    # BBox IoU >= 0.5 -> PASSED, score == IoU
    d_box_hit = _run("```json\n[150, 243, 297, 313]\n```")
    assert d_box_hit.status is Status.PASSED
    assert d_box_hit.score is not None and d_box_hit.score >= 0.5

    # BBox IoU < 0.5 -> FAILED, score == IoU
    d_box_miss = _run(json.dumps({"x1": 270, "y1": 290, "x2": 450, "y2": 400}))
    assert d_box_miss.status is Status.FAILED
    assert d_box_miss.score is not None and 0.0 <= d_box_miss.score < 0.5

    # Strict INV-2 check: GT coordinates must NEVER leak into provenance or details!
    for dec in (d_pt_hit, d_pt_miss, d_box_hit, d_box_miss):
        blob = json.dumps({"provenance": dec.provenance, "failure_detail": dec.failure_detail})
        for coord in ("137", "243", "297", "313"):
            assert coord not in blob, f"INV-2 leak of GT coordinate {coord} in {blob}"


def test_table_qa_verifier_cells_rows_tolerances_and_inv2_safety() -> None:
    assert VQA_VERIFIER_REGISTRY["table_qa.v1"] is table_qa_verifier
    ref_cells = [
        {"row": "Americas", "col": "Revenue", "value": "$48,250.00", "type": "currency"},
        {"row": "EMEA", "col": "Revenue", "value": "$31,900.00", "type": "currency"},
        {"row": "Americas", "col": "Close Date", "value": "2026-09-30", "type": "date"},
        {"row": "EMEA", "col": "Active", "value": True, "type": "bool"},
    ]

    # Exact match with currency/date/bool normalization via _compare_document_field
    good_pred = [
        {"row": "americas", "col": "revenue", "value": 48250.0},
        {"row": "EMEA", "col": "Revenue", "value": "USD 31,900"},
        {"row": "Americas", "col": "Close Date", "value": "Sep 30, 2026"},
        {"row": "EMEA", "col": "Active", "value": "yes"},
    ]
    d_ok = table_qa_verifier(
        PredictionRecord(
            task="tq:ok",
            family="table_qa",
            language="en",
            script="Latn",
            answer=json.dumps(good_pred),
            kind="table",
            reference=ref_cells,
            metadata={"abs_tol": 0.01},
        )
    )
    assert d_ok.status is Status.PASSED and d_ok.score == 1.0
    assert d_ok.provenance["details"]["matched_cells"] == 4
    assert all(d_ok.provenance["details"]["field_matches"].values())

    # Partial match: 2 of 4 -> score 0.5, fails at default 1.0, passes at threshold 0.5
    partial_pred = [
        {"row": "Americas", "col": "Revenue", "value": 48250.0},
        {"row": "EMEA", "col": "Revenue", "value": 99999.0},
        {"row": "Americas", "col": "Close Date", "value": "2026-09-30"},
        {"row": "EMEA", "col": "Active", "value": False},
    ]
    d_part_fail = table_qa_verifier(
        PredictionRecord(
            task="tq:part",
            family="table_qa",
            language="en",
            script="Latn",
            answer=json.dumps(partial_pred),
            kind="table",
            reference=ref_cells,
        )
    )
    assert d_part_fail.status is Status.FAILED
    assert d_part_fail.score == pytest.approx(0.5)
    assert d_part_fail.provenance["details"]["cell_match_ratio"] == pytest.approx(0.5)

    d_part_pass = table_qa_verifier(
        PredictionRecord(
            task="tq:part_pass",
            family="table_qa",
            language="en",
            script="Latn",
            answer=json.dumps(partial_pred),
            kind="table",
            reference=ref_cells,
            metadata={"pass_threshold": 0.5},
        )
    )
    assert d_part_pass.status is Status.PASSED

    # Row-dict format also works seamlessly
    row_ref = [
        {"Region": "APAC", "Q1": 120.5, "Q2": 140.0},
        {"Region": "LATAM", "Q1": 85.0, "Q2": 92.5},
    ]
    d_rows = table_qa_verifier(
        PredictionRecord(
            task="tq:rows",
            family="table_qa",
            language="en",
            script="Latn",
            answer=json.dumps(row_ref),
            kind="table",
            reference=row_ref,
        )
    )
    assert d_rows.status is Status.PASSED and d_rows.score == 1.0

    # Strict INV-2 check: reference values must NEVER appear in provenance or failure details!
    blob = json.dumps({"provenance": d_part_fail.provenance, "failure_detail": d_part_fail.failure_detail})
    for secret in ("48250", "48,250", "31900", "31,900", "2026-09-30"):
        assert secret not in blob, f"INV-2 leak of GT cell value {secret} in {blob}"


# ---------------------------------------------------------------------------
# 8. Round-1 Audit Regression Tests (P1-10, P1-11, P2-16, P2-17, P2-18)
# ---------------------------------------------------------------------------


def test_p1_10_dual_axis_arithmetic_and_count_use_secondary_label_unit_and_span() -> None:
    """P1-10: Right-axis series in dual_axis difference/sum/ratio/count must use right axis label/unit/span."""
    from fi.alk.synth.multimodal.charts import ChartSeries, ChartSpec
    from fi.alk.synth.multimodal.qa import make_arithmetic_qa, make_count_qa

    chart = ChartSpec(
        chart_type="dual_axis",
        title="Users vs Margin Rate",
        x_label="Quarter",
        y_label="Users",
        unit="K",
        categories=("Q1", "Q2", "Q3", "Q4", "Q5"),
        series=(
            ChartSeries(name="Users (Bars)", values=(2000.0, 4500.0, 6200.0, 8100.0, 9500.0)),
            ChartSeries(name="Margin Rate (Line)", values=(10.0, 15.0, 22.0, 29.0, 36.0)),
        ),
        data_labels_shown=False,
        palette_id="corporate_blue",
        layout_variant="clean_grid",
        topic="finance",
        secondary_y_label="Margin Rate",
        secondary_unit="%",
        secondary_series_indices=(1,),
    )

    seen_ops: set[str] = set()
    for seed in range(60):
        for op in ("difference", "sum", "ratio"):
            qa = make_arithmetic_qa(chart, random.Random(seed), op=op)  # type: ignore[arg-type]
            if qa is not None and qa.metadata.get("axis") == "right":
                seen_ops.add(op)
                assert "Margin Rate" in qa.prompt
                assert "Users" not in qa.prompt.split("',", 1)[1]
                if op in ("difference", "sum"):
                    assert "(in %)" in qa.prompt
                    assert qa.metadata["unit"] == "%"
                    # Secondary span is 26, NOT primary span 7500!
                    assert qa.metadata["abs_tol"] < 15.0
        c_qa = make_count_qa(chart, random.Random(seed))
        if c_qa is not None and c_qa.metadata.get("axis") == "right":
            seen_ops.add("count")
            assert "Margin Rate" in c_qa.prompt
            assert "%" in c_qa.prompt
            assert c_qa.metadata["unit"] == "%"
            assert " K" not in c_qa.prompt
    assert seen_ops == {"difference", "sum", "ratio", "count"}


def test_p1_11_dual_axis_three_bar_series_omits_labels_and_qa_grades_unlabelled() -> None:
    """P1-11: >=3 primary bar series on dual_axis render 0 bar labels; QA must grade as unlabelled."""
    from fi.alk.synth.multimodal.charts import (
        ChartSeries,
        ChartSpec,
        dual_axis_bar_labels_shown,
    )
    from fi.alk.synth.multimodal.qa import make_value_readoff_qa

    chart = ChartSpec(
        chart_type="dual_axis",
        title="Multi-Bar Dual Axis",
        x_label="Quarter",
        y_label="Revenue",
        unit="$M",
        categories=("Q1", "Q2", "Q3", "Q4"),
        series=(
            ChartSeries(name="North", values=(100.0, 140.0, 180.0, 220.0)),
            ChartSeries(name="South", values=(90.0, 120.0, 150.0, 190.0)),
            ChartSeries(name="West", values=(80.0, 110.0, 140.0, 170.0)),
            ChartSeries(name="Margin", values=(12.0, 18.0, 25.0, 15.0)),
        ),
        data_labels_shown=True,
        palette_id="corporate_blue",
        layout_variant="clean_grid",
        topic="finance",
        secondary_y_label="Margin",
        secondary_unit="%",
        secondary_series_indices=(3,),
    )
    assert dual_axis_bar_labels_shown(chart) is False
    svg = render_chart_svg(chart)
    assert 'class="val-label-inv"' not in svg

    peak_qa = make_dual_axis_peak_bar_qa(chart, random.Random(0))
    assert peak_qa is not None
    assert peak_qa.metadata["data_labels_shown"] is False
    assert peak_qa.metadata["rel_tol"] == pytest.approx(0.05)

    checked_bar = False
    for seed in range(40):
        ro = make_value_readoff_qa(chart, random.Random(seed))
        if ro is not None and ro.metadata.get("axis") == "left":
            checked_bar = True
            assert ro.metadata["data_labels_shown"] is False
            assert ro.metadata["rel_tol"] == pytest.approx(0.05)
    assert checked_bar is True


def test_p2_16_dual_axis_detects_line_marker_vs_bar_label_collision() -> None:
    """P2-16: detect_colliding_value_labels must catch line/bar overlaps on dual_axis charts."""
    from fi.alk.synth.multimodal.charts import (
        ChartSeries,
        ChartSpec,
        detect_colliding_value_labels,
    )

    # Construct a dual_axis chart where the secondary line marker sits right near the top of the bar
    # where the inverted bar value label is drawn.
    chart = ChartSpec(
        chart_type="dual_axis",
        title="Collision Check",
        x_label="Month",
        y_label="Volume",
        unit="K",
        categories=("Jan", "Feb", "Mar", "Apr"),
        series=(
            ChartSeries(name="Volume", values=(80.0, 80.0, 80.0, 80.0)),
            ChartSeries(name="Rate", values=(74.0, 74.0, 74.0, 74.0)),
        ),
        data_labels_shown=True,
        palette_id="corporate_blue",
        layout_variant="clean_grid",
        topic="ops",
        secondary_y_label="Rate",
        secondary_unit="%",
        secondary_series_indices=(1,),
    )
    # Also scan natural seeds to verify dual_axis collision detection actively fires.
    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=1,
        extra={"data_labels_shown": True},
    )
    natural_hits = 0
    for s in range(40):
        c = generate_chart_spec(spec, seed=s, split="train", chart_type="dual_axis")
        if detect_colliding_value_labels(c):
            natural_hits += 1
    assert natural_hits >= 5, f"expected dual_axis collision detection to catch overlaps; got {natural_hits}/40"

    # When a dual_axis line point is flagged colliding, make_dual_axis_readoff_qa widens rel_tol to 0.05!
    colliding_chart = None
    for s in range(60):
        c = generate_chart_spec(spec, seed=s, split="train", chart_type="dual_axis")
        col = detect_colliding_value_labels(c)
        sec_idx = c.secondary_series_indices[0]
        if any(si == sec_idx for si, _ci in col):
            colliding_chart = (c, col, sec_idx)
            break
    assert colliding_chart is not None
    c_hit, col_set, sec_idx = colliding_chart
    widened = False
    for rseed in range(30):
        ro = make_dual_axis_readoff_qa(c_hit, random.Random(rseed))
        assert ro is not None
        ci = c_hit.categories.index(ro.metadata["category"])
        if (sec_idx, ci) in col_set:
            widened = True
            assert ro.metadata["rel_tol"] == pytest.approx(0.05)
            assert ro.metadata["data_labels_shown"] is False
            assert ro.metadata.get("label_collided") is True
            break
    assert widened is True
    assert isinstance(detect_colliding_value_labels(chart), frozenset)


def test_p2_17_and_p2_18_waterfall_qa_restricted_and_dual_axis_pool_shuffles() -> None:
    """P2-17: Waterfall restricts QA to bridge + delta readoff; P2-18: dual_axis tail pool shuffles."""
    from fi.alk.synth.multimodal.qa import make_arithmetic_qa, make_count_qa

    spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=77,
        extra={"data_labels_shown": True},
    )
    wf = generate_chart_spec(spec, seed=77, split="train", chart_type="waterfall")
    assert make_extremum_qa(wf, random.Random(1), mode="argmax") is None
    assert make_extremum_qa(wf, random.Random(1), mode="argmin") is None
    assert make_count_qa(wf, random.Random(1)) is None
    assert make_arithmetic_qa(wf, random.Random(1), op="difference") is None
    for s in range(15):
        qas = generate_chart_qa(wf, seed=s, max_questions=5)
        assert qas
        assert {q.qa_type for q in qas}.issubset({"waterfall_bridge", "value_readoff"})

    # P2-18: Across seeds, the 3rd/4th numeric QA types on dual_axis must actually vary!
    da = generate_chart_spec(spec, seed=19, split="train", chart_type="dual_axis")
    tail_types: set[str] = set()
    for s in range(30):
        qas = generate_chart_qa(da, seed=s, max_questions=4)
        for q in qas:
            if q.qa_type not in ("dual_axis_readoff", "dual_axis_peak_bar"):
                tail_types.add(q.qa_type)
    assert len(tail_types) >= 3, f"expected shuffled dual_axis tail QA types, got {tail_types}"
