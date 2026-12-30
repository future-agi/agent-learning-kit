"""Regression & alignment tests for Lane C (P0-1, P1-5, RC-2, RC-3).

Covers:
1. 6-panel 1440x900 BI dashboard first-class reachability & zero hidden unprompted tasks
2. Multi-task charts and dashboards where ALL required tasks appear in prompt with {"answers": {...}}
3. SaaS UI grounding with custom target_label, modal/dropdown/toast overlays, disabled lookalikes,
   desktop (1440x900) & mobile (375x812) viewports, bbox_grounding.v1, and ZERO fields-JSON append
4. VQA critic rejection of hidden unprompted tasks and mismatched fields contracts
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fi.alk.harness.browser_door import find_chromium
from fi.alk.harness.materialized_runner import grade_materialized_response
from fi.alk.synth.multimodal.critic import check_vqa_quality, critique_vqa
from fi.alk.synth.multimodal.factory import materialize_visual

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


# ---------------------------------------------------------------------------
# 1. 6-Panel 1440x900 BI Dashboard Reachability & Zero Hidden Tasks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        {"domain": "dashboard"},
        {"domain": "bi_dashboard"},
        {"domain": "charts", "chart_type": "dashboard"},
        {"domain": "charts", "layout_variant": "six_panel"},
        {"domain": "charts", "panels": 6},
    ],
)
def test_six_panel_dashboard_first_class_reachable_zero_hidden_tasks(
    live_chromium: str,
    spec: dict[str, object],
) -> None:
    res = materialize_visual(
        {**spec, "prompt": "Review the executive financial dashboard carefully."},
        seed=2026,
        split="train",
    )
    assert res.quality["passed"] is True
    assert res.metadata["is_dashboard"] is True
    assert res.metadata["panel_count"] == 6
    assert res.metadata["canvas_width"] == 1440
    assert res.metadata["canvas_height"] == 900
    assert res.metadata["has_footnote"] is True
    assert len(res.metadata["series_names"]) >= 2
    assert set(res.metadata["panel_types"]) == {
        "kpi",
        "dual_axis",
        "waterfall",
        "table",
        "heatmap",
        "timeseries",
    }

    required_tasks = [t for t in res.ground_truth["tasks"] if t.get("required", True)]
    assert len(required_tasks) == 1
    assert all(t["prompt"] in res.prompt for t in required_tasks)
    assert critique_vqa(res.ground_truth, prompt=res.prompt) == []

    # Answering the single required task grades 1.0 PASSED via materialized_runner
    grade = grade_materialized_response(
        {"scenario_key": "dash_single", "verifier_id": res.verifier_id},
        res.ground_truth,
        answer=str(required_tasks[0]["expected"]),
    )
    assert grade.graded is True
    assert grade.passed is True
    assert grade.score == pytest.approx(1.0)


def test_multitask_dashboard_lists_all_tasks_and_grades_answers_json(
    live_chromium: str,
) -> None:
    res = materialize_visual(
        {
            "domain": "dashboard",
            "qa_types": ["footnote_restatement", "red_kpi_minus_table", "table_extraction"],
            "prompt": "Executive audit of Q3 dashboard panels.",
        },
        seed=303,
        split="test",
    )
    assert res.quality["passed"] is True
    assert res.metadata["panel_count"] == 6
    assert res.metadata["canvas_width"] == 1440
    assert res.metadata["canvas_height"] == 900
    assert res.metadata["has_footnote"] is True

    tasks = res.ground_truth["tasks"]
    assert len(tasks) == 3
    assert '"answers"' in res.prompt
    for task in tasks:
        assert task["required"] is True
        assert task["task_id"] in res.prompt
        assert task["prompt"] in res.prompt
    assert critique_vqa(res.ground_truth, prompt=res.prompt) == []

    answers_payload = {"answers": {t["task_id"]: t["expected"] for t in tasks}}
    grade = grade_materialized_response(
        {"scenario_key": "dash_multi", "verifier_id": res.verifier_id},
        res.ground_truth,
        answer=json.dumps(answers_payload),
    )
    assert grade.graded is True
    assert grade.passed is True
    assert grade.score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 2. Multi-Task Charts: ALL Required Tasks Prompted with {"answers": {...}}
# ---------------------------------------------------------------------------


def test_multitask_charts_prompt_all_required_tasks_with_answers_contract(
    live_chromium: str,
) -> None:
    # Single-question default chart spawns zero hidden tasks
    single = materialize_visual(
        {"domain": "charts", "chart_type": "dual_axis"},
        seed=41,
        split="train",
    )
    assert single.quality["passed"] is True
    assert single.metadata["is_dashboard"] is False
    assert single.metadata["panel_count"] == 1
    assert single.metadata["has_footnote"] is False
    assert single.metadata["canvas_width"] > 0
    assert single.metadata["canvas_height"] > 0
    assert len(single.metadata["series_names"]) >= 2
    assert len(single.ground_truth["tasks"]) == 1
    assert single.ground_truth["tasks"][0]["prompt"] in single.prompt

    # Multi-task chart lists ALL required tasks with exact {"answers": {...}} contract
    multi = materialize_visual(
        {
            "domain": "charts",
            "chart_type": "dual_axis",
            "qa_types": ["dual_axis_readoff", "argmax"],
            "prompt": "Inspect this dual-axis chart carefully.",
        },
        seed=42,
        split="train",
    )
    assert multi.quality["passed"] is True
    tasks = multi.ground_truth["tasks"]
    assert len(tasks) == 2
    assert '"answers"' in multi.prompt
    for t in tasks:
        assert t["required"] is True
        assert t["task_id"] in multi.prompt
        assert t["prompt"] in multi.prompt
    assert critique_vqa(multi.ground_truth, prompt=multi.prompt) == []

    # Grading via materialized_runner with {"answers": {...}} passes 2/2!
    ans_json = json.dumps({"answers": {t["task_id"]: t["expected"] for t in tasks}})
    grade = grade_materialized_response(
        {"scenario_key": "chart_multi", "verifier_id": multi.verifier_id},
        multi.ground_truth,
        answer=ans_json,
    )
    assert grade.graded is True
    assert grade.passed is True
    assert grade.score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 3. SaaS UI Grounding: Custom Target, Overlays, Disabled Lookalikes & No Fields Leak
# ---------------------------------------------------------------------------


def test_saas_ui_grounding_confirm_export_modal_and_disabled_lookalike(
    live_chromium: str,
) -> None:
    res = materialize_visual(
        {
            "domain": "ui",
            "screen_type": "admin_console",
            "task_type": "grounding",
            "viewport": "desktop",
            "overlays": ["modal"],
            "disabled_lookalike": True,
            "target_label": "Confirm Export",
            "prompt": "Click the enabled 'Confirm Export' button inside the authorization modal.",
        },
        seed=101,
        split="test",
    )
    assert res.quality["passed"] is True
    assert res.verifier_id == "bbox_grounding.v1"

    # Exactly ONE grounding task — zero hidden layout, mcq, or fields tasks!
    tasks = res.ground_truth["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["task_kind"] == "grounding"
    assert tasks[0]["verifier_id"] == "bbox_grounding.v1"
    assert tasks[0]["metadata"]["target_label"] == "Confirm Export"
    assert tasks[0]["prompt"] in res.prompt

    # CRITICAL S7 FIX: ZERO fields-JSON contract or settings keys appended!
    assert "Return a single JSON object with exact keys:" not in res.prompt
    assert "admin_email" not in res.prompt
    assert "mfa_required" not in res.prompt
    assert "primary_metric" not in res.prompt

    # INV-2 (P0-2): Public metadata omits grounding_targets & disabled_lookalikes bboxes;
    # exact bboxes live strictly inside private ground_truth.
    assert res.metadata["viewport_width"] == 1440
    assert res.metadata["viewport_height"] == 900
    assert "modal" in res.metadata["overlays_rendered"]
    assert "grounding_targets" not in res.metadata
    assert "disabled_lookalikes" not in res.metadata
    targets = res.ground_truth["grounding_targets"]
    confirm_targets = [t for t in targets if t["label"] == "Confirm Export"]
    assert len(confirm_targets) == 1
    assert confirm_targets[0]["clickable"] is True
    assert confirm_targets[0]["occluded"] is False
    assert confirm_targets[0]["disabled"] is False
    assert confirm_targets[0]["center_hit"] is True

    # Disabled lookalikes exist in private ground_truth and are excluded from grounding_targets
    disabled_lookalikes = res.ground_truth["disabled_targets"]
    assert len(disabled_lookalikes) >= 1
    disabled_ids = {d["gt_id"] for d in disabled_lookalikes}
    clickable_ids = {t["gt_id"] for t in targets}
    assert clickable_ids.isdisjoint(disabled_ids)

    # Center click point on Confirm Export bbox grades 1.0 PASSED (both {"x", "y"} and {"x1", ...})
    x1, y1, x2, y2 = tasks[0]["expected"]
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    grade = grade_materialized_response(
        {"scenario_key": "ui_confirm_export", "verifier_id": res.verifier_id},
        res.ground_truth,
        answer=json.dumps({"x": cx, "y": cy}),
    )
    assert grade.graded is True
    assert grade.passed is True
    assert grade.score == pytest.approx(1.0)
    assert critique_vqa(res.ground_truth, prompt=res.prompt) == []


def test_saas_ui_grounding_mobile_375x812_dropdown_toast_and_revoke_api_key(
    live_chromium: str,
) -> None:
    res = materialize_visual(
        {
            "domain": "ui",
            "skin": "billing",
            "ui_task_types": ["grounding"],
            "viewport": "mobile",
            "overlays": ["dropdown", "toast"],
            "disabled_lookalike": True,
            "target_label": "Revoke API Key",
            "prompt": "Select 'Revoke API Key' from the open action menu.",
        },
        seed=202,
        split="train",
    )
    assert res.quality["passed"] is True
    assert res.verifier_id == "bbox_grounding.v1"
    assert res.metadata["viewport_width"] == 375
    assert res.metadata["viewport_height"] == 812
    assert set(res.metadata["overlays_rendered"]) >= {"dropdown", "toast"}
    assert len(res.ground_truth["tasks"]) == 1
    assert "Return a single JSON object with exact keys:" not in res.prompt

    assert "grounding_targets" not in res.metadata
    assert "disabled_lookalikes" not in res.metadata
    targets = res.ground_truth["grounding_targets"]
    revoke_hits = [t for t in targets if t["label"] == "Revoke API Key"]
    assert len(revoke_hits) == 1
    assert revoke_hits[0]["clickable"] is True
    assert revoke_hits[0]["occluded"] is False
    assert res.ground_truth["tasks"][0]["metadata"]["target_label"] == "Revoke API Key"
    assert len(res.ground_truth["disabled_targets"]) >= 1
    assert critique_vqa(res.ground_truth, prompt=res.prompt) == []


def test_default_multitask_ui_includes_all_required_tasks_in_prompt(
    live_chromium: str,
) -> None:
    res = materialize_visual(
        {
            "domain": "ui",
            "screen_type": "settings",
            "prompt": "Audit this security settings console.",
        },
        seed=55,
        split="train",
    )
    assert res.quality["passed"] is True
    tasks = res.ground_truth["tasks"]
    assert len(tasks) == 3
    assert '"answers"' in res.prompt
    for t in tasks:
        assert t["task_id"] in res.prompt
        assert t["prompt"] in res.prompt
    assert critique_vqa(res.ground_truth, prompt=res.prompt) == []

    ans_json = json.dumps({"answers": {t["task_id"]: t["expected"] for t in tasks}})
    grade = grade_materialized_response(
        {"scenario_key": "ui_multi_all", "verifier_id": res.verifier_id},
        res.ground_truth,
        answer=ans_json,
    )
    assert grade.graded is True
    assert grade.passed is True
    assert grade.score == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 4. Critic Verification: Reject Hidden Unprompted Tasks & Fields Contract Leak
# ---------------------------------------------------------------------------


def test_critic_rejects_hidden_unprompted_tasks_and_fields_contract_on_grounding() -> None:
    gt_hidden = {
        "tasks": [
            {
                "task_id": "q0_readoff",
                "prompt": "What is Revenue in Mar?",
                "verifier_id": "numeric_answer.v1",
                "required": True,
            },
            {
                "task_id": "q1_argmax",
                "prompt": "Which month has the highest Margin?",
                "verifier_id": "mcq_vqa.v1",
                "required": True,
            },
        ]
    }
    # Prompt only shows tasks[0] -> critic MUST flag unprompted_required_task:q1_argmax!
    issues = critique_vqa(gt_hidden, prompt="What is Revenue in Mar?")
    joined = " | ".join(issues)
    assert "unprompted_required_task:q1_argmax" in joined
    assert "multitask_prompt_missing_answers_contract" in joined
    assert check_vqa_quality(gt_hidden, prompt="What is Revenue in Mar?").passed is False

    # Prompt showing both tasks + answers contract + task_ids passes cleanly
    good_prompt = (
        'Return {"answers": {"q0_readoff": "<answer>", "q1_argmax": "<answer>"}}\n'
        "Task 1 (q0_readoff):\nWhat is Revenue in Mar?\n"
        "Task 2 (q1_argmax):\nWhich month has the highest Margin?"
    )
    assert critique_vqa(gt_hidden, prompt=good_prompt) == []
    assert check_vqa_quality(gt_hidden, prompt=good_prompt).passed is True

    # Non-fields grounding task with appended fields-JSON contract MUST be rejected
    gt_grounding = {
        "tasks": [
            {
                "task_id": "task_0_grounding",
                "task_kind": "grounding",
                "prompt": "Click Confirm Export.",
                "verifier_id": "bbox_grounding.v1",
                "required": True,
            }
        ]
    }
    bad_grounding_prompt = (
        "Click Confirm Export.\n\nReturn a single JSON object with exact keys: admin_email, mfa_required."
    )
    g_issues = critique_vqa(gt_grounding, prompt=bad_grounding_prompt)
    assert "non_fields_task_has_fields_contract" in g_issues


def test_p1_5_ui_target_label_renders_uniquely_without_duplicate_enabled_controls(
    live_chromium: str,
) -> None:
    """P1-5: Existing skin action matching target_label is deduplicated so only ONE enabled control matches."""
    # "Create Funnel" already exists in analytics skin profile.actions[1]; requesting it as target_label
    # (both on toolbar and inside a modal) MUST yield strictly ONE enabled clickable control!
    for overlays in ([], ["modal"]):
        res = materialize_visual(
            {
                "domain": "ui",
                "skin": "analytics",
                "task_type": "grounding",
                "overlays": overlays,
                "target_label": "Create Funnel",
            },
            seed=303,
            split="test",
        )
        assert res.quality["passed"] is True
        assert "grounding_targets" not in res.metadata
        assert "disabled_lookalikes" not in res.metadata
        clickable = res.ground_truth["grounding_targets"]
        hits = [
            c
            for c in clickable
            if str(c.get("label") or "").strip().casefold() == "create funnel"
        ]
        assert len(hits) == 1, f"overlays={overlays} rendered duplicate enabled targets: {hits}"


def test_p2_7_panels_guard_and_p2_10_modal_occlusion_html_escape(
    live_chromium: str,
) -> None:
    """P2-7: panels>=4 never hijacks ui/custom_html into dashboard; P2-10: modal_occlusion escapes HTML."""
    from fi.alk.synth.multimodal.factory import _apply_html_visual_mutations

    # P2-7: domain="ui" with panels=6 stays UI, never hijacked to dashboard
    res_ui = materialize_visual(
        {
            "domain": "ui",
            "skin": "billing",
            "task_type": "grounding",
            "panels": 6,
            "target_label": "Download Invoice",
        },
        seed=404,
        split="train",
    )
    assert res_ui.metadata["domain"] == "ui"

    # P2-7: custom_html with panels=6 stays custom_html, never hijacked to dashboard
    res_html = materialize_visual(
        {
            "domain": "charts",
            "panels": 6,
            "custom_html": "<html><body><div data-gt='title'>Custom Report</div></body></html>",
            "prompt": "Read the report title.",
        },
        seed=405,
        split="train",
    )
    assert res_html.metadata.get("domain") != "dashboard"

    # P2-10: Untrusted title/message strings in modal_occlusion are HTML-escaped
    mutated_html, applied = _apply_html_visual_mutations(
        "<html><head></head><body><p>Chart</p></body></html>",
        mutations=[
            {
                "op": "modal_occlusion",
                "title": '<img src=x onerror="alert(1)">',
                "message": "<script>evil()</script>",
            }
        ],
        is_chart=True,
    )
    assert len(applied) == 1
    assert "<script>evil()</script>" not in mutated_html
    assert '<img src=x onerror="alert(1)">' not in mutated_html
    assert "&lt;script&gt;evil()&lt;/script&gt;" in mutated_html
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in mutated_html


def test_r2_p1_2_ui_target_label_deduplicates_nav_items_and_filter_chips(
    live_chromium: str,
) -> None:
    """R2-P1-2: target_label colliding with a nav_item ('Dashboards') or filter_chip ('Alerting') renders uniquely."""
    for target_lbl in ("Dashboards", "Alerting"):
        res = materialize_visual(
            {
                "domain": "ui",
                "skin": "metrics",
                "task_type": "grounding",
                "target_label": target_lbl,
            },
            seed=412,
            split="test",
        )
        assert res.quality["passed"] is True
        clickable = res.ground_truth["grounding_targets"]
        hits = [
            c
            for c in clickable
            if str(c.get("label") or "").strip().casefold() == target_lbl.casefold()
        ]
        assert len(hits) == 1, f"target_label={target_lbl!r} collided with nav/chip controls: {hits}"


# ---------------------------------------------------------------------------
# 5. Wave-2 Lane 1 Regression Tests (P0-1, P0-2 Mobile+Prompt, P1 S6 Variety)
# ---------------------------------------------------------------------------


def test_wave2_p0_1_mcq_json_answer_grades_passed_via_materialized_runner() -> None:
    """P0-1 end-to-end: S7 agent output {'answer': 'B'} grades PASSED via materialized_runner."""
    gt = {
        "verifier_id": "mcq_vqa.v1",
        "primary_reference": "B",
        "reference": "B",
        "tasks": [
            {
                "task_id": "task_0_mcq",
                "task_kind": "mcq",
                "family": "ui_action_mcq",
                "reference": "B",
                "expected": "B",
                "kind": "choice",
                "verifier_id": "mcq_vqa.v1",
                "required": True,
            }
        ],
    }
    for payload in ('{"answer": "B"}', '{"choice": "B"}', '{"option": "B"}', "B"):
        grade = grade_materialized_response(
            {"scenario_key": "s7_mcq_live", "verifier_id": "mcq_vqa.v1"},
            gt,
            answer=payload,
        )
        assert grade.graded is True
        assert grade.passed is True, f"Expected PASS for {payload!r}, got {grade}"
        assert grade.score == pytest.approx(1.0)

    bad = grade_materialized_response(
        {"scenario_key": "s7_mcq_live", "verifier_id": "mcq_vqa.v1"},
        gt,
        answer='{"answer": "A"}',
    )
    assert bad.graded is True and bad.passed is False


def test_wave2_p0_2_ui_grounding_prompt_contract_and_native_mobile_375x812_layout(
    live_chromium: str,
) -> None:
    """P0-2: Grounding prompt specifies WxH pixels + pixel-space JSON; mobile renders at 1:1 375x812."""
    from fi.alk.synth.multimodal.ui import build_saas_screen_spec, render_ui_screen

    mobile_spec = build_saas_screen_spec(
        skin="billing",
        seed=202,
        split="test",
        viewport_preset="mobile_375",
        overlays=("toast",),
        disabled_lookalike=True,
        target_label="Upgrade Plan",
    )
    assert 'name="viewport"' in mobile_spec.html
    rendered, err = render_ui_screen(mobile_spec, seed=202, task_types=("grounding",))
    assert err is None and rendered is not None
    assert (rendered.image_width, rendered.image_height) == (375, 812)

    # Native 1:1 mobile viewport (NOT shrunk 981x2123 desktop canvas!)
    vp = rendered.readback["viewport"]
    assert int(round(float(vp["width"]))) == 375
    assert int(round(float(vp["height"]))) == 812

    g_task = rendered.tasks[0]
    assert "375x812 pixels" in g_task.prompt
    assert "(0..375, 0..812)" in g_task.prompt
    assert '"bbox": [x1, y1, x2, y2]' in g_task.prompt
    assert "0-1000" in g_task.prompt

    # Touch-friendly mobile button height (was 12px before viewport meta fix, now >= 36px!)
    x1, y1, x2, y2 = g_task.reference
    assert (y2 - y1) >= 36, f"Mobile button too small: height={y2 - y1}px, bbox={g_task.reference}"
    assert (x2 - x1) >= 80


def test_wave2_p1_s6_dashboard_qa_brief_alignment_and_seed_diversity(
    live_chromium: str,
) -> None:
    """P1 (S6): Dashboard QA matches brief intent across all panels and varies across seeds."""
    from fi.alk.harness.corpora.verdict import PredictionRecord, resolve_verifier
    from fi.alk.harness.terminal_verdict import Status
    from fi.alk.synth.multimodal.dashboard import generate_dashboard_spec, render_dashboard
    from fi.alk.synth.multimodal.qa import ALL_DASHBOARD_QA_TYPES, generate_dashboard_qa

    dash = generate_dashboard_spec(seed=2026, split="train")

    # 1. Brief-specific routing selects genuinely distinct, brief-matched question types
    brief_expectations = [
        (
            "Inspect the dual-axis revenue vs operating margin secondary scale attribution.",
            {"dual_axis_peak_bar", "dual_axis_secondary_readoff"},
        ),
        (
            "Analyze the Quarterly EBITDA waterfall bridge step delta and net variance.",
            {"waterfall_bridge_step", "cross_panel_waterfall_table"},
        ),
        (
            "Check the regional retention heatmap matrix for cohort retention values.",
            {"heatmap_cell_lookup"},
        ),
        (
            "Inspect the platform latency time-series release event markers.",
            {"timeseries_event_value"},
        ),
        (
            "Identify the APAC carve-out footnote restatement for March revenue.",
            {"footnote_restatement"},
        ),
        (
            "Audit the one-time EMEA rebate footnote restatement in the regional table.",
            {"table_footnote_restatement"},
        ),
        (
            "Reconcile the red KPI delta badge alert against regional table performance.",
            {"red_kpi_minus_table"},
        ),
        (
            "Evaluate regional breakdown table growth spread across regions.",
            {"regional_growth_spread"},
        ),
    ]
    for brief_text, expected_primary in brief_expectations:
        qas = generate_dashboard_qa(dash, seed=77, max_questions=2, brief=brief_text)
        assert len(qas) == 2
        assert qas[0].qa_type in expected_primary, (
            f"Brief {brief_text!r} selected {qas[0].qa_type!r}, expected one of {expected_primary}"
        )
        # Determinism check
        qas_repeat = generate_dashboard_qa(dash, seed=77, max_questions=2, brief=brief_text)
        assert [(q.qa_type, q.prompt, q.reference) for q in qas] == [
            (q.qa_type, q.prompt, q.reference) for q in qas_repeat
        ]

    # 2. Seed diversity: 10 distinct seeds without brief/qa_types yield diverse pairs (>= 6 distinct types)
    seen_types: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    for s in range(101, 111):
        d_s = generate_dashboard_spec(seed=s, split="train")
        qas_s = generate_dashboard_qa(d_s, seed=s ^ 0x3A4B5C6D, max_questions=2)
        assert len(qas_s) == 2
        seen_types.update(q.qa_type for q in qas_s)
        seen_pairs.add((qas_s[0].qa_type, qas_s[1].qa_type))
    assert len(seen_types) >= 6, f"Expected >=6 distinct dashboard QA types across 10 seeds, got {seen_types}"
    assert len(seen_pairs) >= 5, f"Expected varied question pairs across 10 seeds, got {seen_pairs}"

    # 3. Every single template in ALL_DASHBOARD_QA_TYPES grades 1.0 and passes critique_vqa cleanly
    rendered, err = render_dashboard(dash, seed=2026)
    assert err is None and rendered is not None
    all_qas = generate_dashboard_qa(
        dash,
        seed=2026,
        qa_types=list(ALL_DASHBOARD_QA_TYPES),
        max_questions=len(ALL_DASHBOARD_QA_TYPES),
    )
    assert {q.qa_type for q in all_qas} == set(ALL_DASHBOARD_QA_TYPES)
    for qa in all_qas:
        verifier = resolve_verifier(qa.verifier_id)
        ans_str = json.dumps(qa.reference) if qa.kind == "table" else str(qa.reference)
        dec = verifier(
            PredictionRecord(
                task=f"dash:{qa.qa_type}",
                family=f"dashboard_{qa.qa_type}",
                language="en",
                script="Latn",
                answer=ans_str,
                kind=qa.kind,
                reference=qa.reference,
                metadata=qa.metadata,
            )
        )
        assert dec.status is Status.PASSED and dec.score == pytest.approx(1.0), (
            f"QA {qa.qa_type} failed self-grade: {dec}"
        )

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
            for q in all_qas
        ],
    }
    assert critique_vqa(full_gt) == []


def test_wave2_p1_3_materialize_visual_dashboard_wires_brief_and_spec(
    live_chromium: str,
) -> None:
    """W2-P1-3: Production materialize_visual passes brief & spec into generate_dashboard_qa."""
    cases = [
        (
            "Inspect the dual-axis revenue vs operating margin secondary scale attribution.",
            {"dual_axis_peak_bar", "dual_axis_secondary_readoff"},
        ),
        (
            "Analyze the Quarterly EBITDA waterfall bridge step delta and closing variance.",
            {"waterfall_bridge_step", "cross_panel_waterfall_table"},
        ),
        (
            "Look up regional cohort retention inside the heatmap matrix panel.",
            {"heatmap_cell_lookup"},
        ),
    ]
    for prompt_text, expected_types in cases:
        res = materialize_visual(
            {
                "domain": "dashboard",
                "panels": 6,
                "max_questions": 1,
                "prompt": prompt_text,
            },
            seed=505,
            split="train",
        )
        assert res.quality["passed"] is True
        tasks = res.ground_truth["tasks"]
        assert len(tasks) == 1
        assert tasks[0]["qa_type"] in expected_types, (
            f"materialize_visual for {prompt_text!r} selected {tasks[0]['qa_type']!r}, "
            f"expected one of {expected_types}"
        )
        assert critique_vqa(res.ground_truth, prompt=res.prompt) == []


# ---------------------------------------------------------------------------
# 6. Wave-3 Lane 3 Regression Tests (P1-N6: Overlay-Aware UI MCQs)
# ---------------------------------------------------------------------------


def test_wave3_p1_n6_overlay_aware_ui_mcq_templates(
    live_chromium: str,
) -> None:
    """P1-N6: SaaS UI mcq_vqa.v1 scenarios with overlays/disabled_lookalike prioritize overlay MCQs."""
    from fi.alk.synth.multimodal.ui import OVERLAY_UI_MCQ_TEMPLATE_IDS, _question_leaks_answer

    assert set(OVERLAY_UI_MCQ_TEMPLATE_IDS) == {
        "modal_primary_action_mcq",
        "dropdown_active_option_mcq",
        "toast_message_action_mcq",
        "disabled_vs_enabled_control_mcq",
    }

    cases = [
        # S7 #5: Desktop Issue Tracker Modal MCQ (test split)
        (
            {
                "domain": "ui",
                "skin": "issue_tracker",
                "task_type": "mcq",
                "viewport": "desktop",
                "overlays": ["modal"],
                "disabled_lookalike": True,
                "prompt": "Inspect the open modal dialog and answer the question below.",
            },
            "test",
            "modal_primary_action_mcq",
        ),
        # S7 #7: Mobile Admin Modal MCQ (train split)
        (
            {
                "domain": "ui",
                "skin": "admin_console",
                "task_type": "mcq",
                "viewport": "mobile",
                "overlays": ["modal"],
                "target_label": "Confirm Export",
            },
            "train",
            "modal_primary_action_mcq",
        ),
        # S7 #9: Mobile Issue Tracker Dropdown MCQ (test split)
        (
            {
                "domain": "ui",
                "skin": "issue_tracker",
                "task_type": "mcq",
                "viewport": "mobile",
                "overlays": ["dropdown"],
                "prompt": "Select the topmost menu option in the expanded dropdown menu.",
            },
            "test",
            "dropdown_active_option_mcq",
        ),
        # Toast overlay MCQ (default toast message)
        (
            {
                "domain": "ui",
                "skin": "billing",
                "task_type": "mcq",
                "viewport": "desktop",
                "overlays": ["toast"],
            },
            "train",
            "toast_message_action_mcq",
        ),
        # Disabled lookalike vs enabled toolbar control MCQ
        (
            {
                "domain": "ui",
                "skin": "settings",
                "task_type": "mcq",
                "viewport": "desktop",
                "overlays": [],
                "disabled_lookalike": True,
            },
            "test",
            "disabled_vs_enabled_control_mcq",
        ),
        # Multi-overlay cue routing: prompt asks about disabled lookalike even when toast is shown
        (
            {
                "domain": "ui",
                "skin": "cloud_console",
                "task_type": "mcq",
                "viewport": "desktop",
                "overlays": ["toast"],
                "disabled_lookalike": True,
                "prompt": "Identify which toolbar button is a disabled lookalike control.",
            },
            "train",
            "disabled_vs_enabled_control_mcq",
        ),
    ]

    for idx, (spec, split, expected_tid) in enumerate(cases):
        res = materialize_visual(spec, seed=910 + idx, split=split)
        assert res.quality["passed"] is True, f"case {idx} failed quality: {res.quality}"
        assert res.verifier_id == "mcq_vqa.v1"
        tasks = res.ground_truth["tasks"]
        assert len(tasks) == 1
        mcq = tasks[0]
        meta = mcq["metadata"]
        assert meta["mcq_template_id"] == expected_tid, (
            f"case {idx}: expected {expected_tid!r}, got {meta['mcq_template_id']!r}"
        )
        assert meta["overlay_mcq_active"] is True

        # Zero answer leakage in the generated MCQ question stem (paragraph immediately before A) options)
        options_map = meta["options"]
        correct_letter = str(mcq["expected"])
        correct_text = str(options_map[correct_letter])
        blocks = [b.strip() for b in mcq["prompt"].split("\n\n") if b.strip()]
        opt_idx = next(i for i, b in enumerate(blocks) if b.startswith("A) "))
        q_stem = blocks[opt_idx - 1]
        assert not _question_leaks_answer(q_stem, correct_text), (
            f"case {idx}: question leaked answer {correct_text!r} in {q_stem!r}"
        )

        # Verify overlay-specific ground-truth invariants
        if expected_tid == "modal_primary_action_mcq" and spec.get("target_label"):
            assert correct_text == spec["target_label"]
        if expected_tid == "disabled_vs_enabled_control_mcq":
            disabled_labels = {
                str(d["label"]).strip().casefold()
                for d in res.ground_truth["disabled_targets"]
            }
            assert correct_text.casefold() in disabled_labels
            distractor_texts = [v for k, v in options_map.items() if k != correct_letter]
            assert all(d.casefold() not in disabled_labels for d in distractor_texts), (
                f"disabled_vs_enabled_control_mcq included another disabled control as distractor: {options_map}"
            )

        # Grades 1.0 PASSED cleanly via materialized_runner
        grade = grade_materialized_response(
            {"scenario_key": f"s7_overlay_mcq_{idx}", "verifier_id": "mcq_vqa.v1"},
            res.ground_truth,
            answer=json.dumps({"answer": correct_letter}),
        )
        assert grade.graded is True
        assert grade.passed is True
        assert grade.score == pytest.approx(1.0)
        assert critique_vqa(res.ground_truth, prompt=res.prompt) == []


def test_w3_p1_2_and_p2_8_ui_mcq_strips_custom_questions_non_dd_distractors_and_occluded_check(
    live_chromium: str,
) -> None:
    """W3-P1-2 + W3-P2-8: Strip conflicting custom '?' sentences, use non-dropdown distractors, skip occluded controls."""
    import random
    from types import SimpleNamespace

    from fi.alk.synth.multimodal.ui import _build_overlay_ui_mcq_candidates

    # 1. Dropdown with conflicting custom question: '?' sentence stripped AND distractors are non-dropdown labels!
    res_dd = materialize_visual(
        {
            "domain": "ui",
            "skin": "issue_tracker",
            "task_type": "mcq",
            "viewport": "desktop",
            "overlays": ["dropdown"],
            "prompt": "Focus on the open menu. Which option appears in the open dropdown?",
        },
        seed=42,
        split="train",
    )
    assert res_dd.quality["passed"] is True
    assert "Which option appears in the open dropdown?" not in res_dd.prompt
    assert "Focus on the open menu." in res_dd.prompt
    dd_task = res_dd.ground_truth["tasks"][0]
    dd_opts = dd_task["metadata"]["options"]
    dd_correct = str(dd_opts[str(dd_task["expected"])])
    menu_labels = {
        str(el["label"]).strip().casefold()
        for el in res_dd.ground_truth.get("grounding_targets", ())
        if el.get("role") == "menu_item"
    }
    dd_distractors = [v for k, v in dd_opts.items() if k != str(dd_task["expected"])]
    assert dd_correct.casefold() in menu_labels
    assert all(d.casefold() not in menu_labels for d in dd_distractors), (
        f"Expected non-dropdown distractors, got {dd_opts} (menu_labels={menu_labels})"
    )

    # 2. Modal with inverted custom question -> stripped completely!
    res_modal = materialize_visual(
        {
            "domain": "ui",
            "skin": "issue_tracker",
            "task_type": "mcq",
            "viewport": "desktop",
            "overlays": ["modal"],
            "prompt": "Which control is currently blocked by the modal?",
        },
        seed=42,
        split="train",
    )
    assert res_modal.quality["passed"] is True
    assert "blocked by the modal" not in res_modal.prompt
    assert res_modal.prompt.count("?") == 1

    # 3. Disabled lookalike with inverted custom question -> stripped completely!
    res_dis = materialize_visual(
        {
            "domain": "ui",
            "skin": "issue_tracker",
            "task_type": "mcq",
            "viewport": "desktop",
            "overlays": [],
            "disabled_lookalike": True,
            "prompt": "Which enabled button is clickable?",
        },
        seed=42,
        split="train",
    )
    assert res_dis.quality["passed"] is True
    assert "Which enabled button is clickable?" not in res_dis.prompt
    assert res_dis.prompt.count("?") == 1

    # 4. W3-P2-8: _build_overlay_ui_mcq_candidates ignores occluded readback elements.
    screen = SimpleNamespace(
        overlays=("modal", "dropdown"),
        disabled_lookalike=True,
        actions=(
            SimpleNamespace(key="btn_disabled_lookalike", label="Covered Disabled", disabled=True, aria_disabled=False),
            SimpleNamespace(key="btn_save", label="Save", disabled=False, aria_disabled=False),
            SimpleNamespace(key="btn_export", label="Export", disabled=False, aria_disabled=False),
            SimpleNamespace(key="btn_delete", label="Delete", disabled=False, aria_disabled=False),
        ),
    )
    fake_readback = {
        "elements": [
            {"key": "modal_confirm", "role": "dialog_button", "innerText": "Confirm Action", "visible": True, "occluded": False, "rect": {"y": 400}},
            {"key": "modal_cancel", "role": "dialog_button", "innerText": "Cancel", "visible": True, "occluded": False, "rect": {"y": 400}},
            {"key": "dropdown_opt_0", "role": "menu_item", "innerText": "Hidden Menu Item", "visible": True, "occluded": True, "rect": {"y": 450}},
            {"key": "btn_disabled_lookalike", "role": "button", "innerText": "Covered Disabled", "visible": True, "occluded": True, "disabled": True, "rect": {"y": 460}},
        ]
    }
    cands = _build_overlay_ui_mcq_candidates(
        screen,
        readback=fake_readback,
        btn_labels=["Save", "Export", "Delete", "Assign"],
        is_test=False,
        rng=random.Random(42),
    )
    assert "modal_primary_action_mcq" in cands
    assert "dropdown_active_option_mcq" not in cands
    assert "disabled_vs_enabled_control_mcq" not in cands






