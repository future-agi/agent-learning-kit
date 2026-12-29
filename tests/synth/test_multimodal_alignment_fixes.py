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


