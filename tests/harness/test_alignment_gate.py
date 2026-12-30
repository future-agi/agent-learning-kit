"""Tests for Pre-Seal Brief-vs-Content Alignment Gate (Stage A/B/C), Calibration, and Hybrid Silent-Check Guard.

Includes a full backtest proof against synthetic fixtures reproducing the Opus audit defects
across S1, S2, S3, S4, S6, S7, and S10, verifying that every single defect is BLOCKED while
clean aligned scenarios PASS.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.design.alignment_gate import (
    ALIGNMENT_REPORT_FILENAME,
    AlignmentReport,
    SuiteAlignmentReport,
    audit_materialized_scenario,
    audit_materialized_suite,
    core_ground_truth_digest,
    extract_brief_claims,
)
from fi.alk.harness.hosted_scheduler import (
    CallOutcome,
    HostedScheduler,
    WorldPool,
    _allows_zero_activity,
    _classify_check,
    _has_hybrid_world_activity,
)
from fi.alk.harness.judge import UNMEASURED, verdict_named
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.world.observation import ObservationWorldFactory
from fi.alk.harness.world.runtime import Call
from fi.alk.synth.calibrate import _detect_procedural_domain, calibrate_suite


# ---------------------------------------------------------------------------
# Stage A: Deterministic Brief Claim Extraction
# ---------------------------------------------------------------------------


def test_stage_a_extract_brief_claims_covers_all_modalities() -> None:
    doc_claims = extract_brief_claims(
        {
            "scenario_key": "intra-state-tally-invoice",
            "brief": (
                "2-page Tally invoice with 18-24 line items, intra-state CGST+SGST prefix 27, "
                "VERIFIED stamp, and handwritten grand total pen overwrite."
            ),
        }
    )
    kinds = {c.kind for c in doc_claims}
    assert {"PageCount", "LineItems", "TaxRegime", "Stamp", "Overwrite"} <= kinds
    assert next(c for c in doc_claims if c.kind == "PageCount").value == {"min": 2, "max": 2}
    assert next(c for c in doc_claims if c.kind == "TaxRegime").value["regime"] == "intra"
    assert next(c for c in doc_claims if c.kind == "Stamp").value == {"text": "VERIFIED"}
    assert next(c for c in doc_claims if c.kind == "Overwrite").value == {"field": "grand_total"}

    speech_claims = extract_brief_claims(
        {
            "scenario_key": "hinglish-telephony-gstin-barge-in",
            "brief": (
                "Two-speaker Hinglish telephony G.711 dialogue, 30-45 s, spelled GSTIN, PAN, IFSC, "
                "lakh and crore figures, mid-sentence self-repair, and negative-gap barge-in."
            ),
        }
    )
    s_kinds = {c.kind for c in speech_claims}
    assert {"Speakers", "DurationRange", "Entities", "SelfRepair", "BargeIn", "Telephony", "Language"} <= s_kinds
    assert set(next(c for c in speech_claims if c.kind == "Entities").value["entities"]) == {
        "GSTIN",
        "PAN",
        "IFSC",
        "crore",
        "lakh",
    }

    vqa_claims = extract_brief_claims(
        {
            "scenario_key": "bi-dashboard-vqa",
            "brief": "6-panel 2x3 dashboard at 1440x900 with a restatement footnote.",
        }
    )
    assert next(c for c in vqa_claims if c.kind == "Panels").value == {"count": 6, "grid": "2x3"}
    assert next(c for c in vqa_claims if c.kind == "Canvas").value == {"width": 1440, "height": 900}
    assert any(c.kind == "Footnote" for c in vqa_claims)

    ui_claims = extract_brief_claims(
        {
            "scenario_key": "saas-modal-grounding",
            "brief": (
                "Desktop 1440x900 SaaS modal grounding: click 'Confirm Export' "
                "while avoiding disabled look-alike buttons."
            ),
        }
    )
    assert next(c for c in ui_claims if c.kind == "UITarget").value == {"label": "Confirm Export"}
    assert next(c for c in ui_claims if c.kind == "Viewport").value == {"width": 1440, "height": 900}
    assert any(c.kind == "DisabledLookalike" for c in ui_claims)

    proc_claims = extract_brief_claims(
        {
            "scenario_key": "wordle_hard_mode_atch_adversarial",
            "brief": "Hard mode adversarial Wordle with _ATCH family target.",
        }
    )
    assert {"HardMode", "Adversarial", "WordFamily"} <= {c.kind for c in proc_claims}


# ---------------------------------------------------------------------------
# Backtest Proof: Opus Audit Defects (S1, S2, S3, S4, S6, S7, S10) -> ALL BLOCKED!
# ---------------------------------------------------------------------------


def _s1_defects() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    # S1 #1: coffee_stain whole-page bbox + wrong states + phantom field:igst_amount
    s1_1_sc = {
        "scenario_key": "s1_1_inter_state_igst",
        "split": "test",
        "modality": "ocr_document",
        "verifier_id": "document_fields_with_damage.v1",
        "brief": "Inter-state KA(29)->TN(33) Zoho invoice with consolidated IGST.",
        "sub_goals": ["field:igst_amount", "field:vendor_gstin"],
        "metadata": {"page_count": 3, "image_width": 1587, "image_height": 2245},
    }
    s1_1_gt = {
        "verifier_id": "document_fields_with_damage.v1",
        "page_count": 3,
        "fields": {
            "invoice_number": "INV-1001",
            "irn": "673fafd6" + "0" * 56,
            "vendor_gstin": "06AABCU9603R1ZM",
            "buyer_gstin": "09AABCU9603R1ZN",
            "subtotal": "4328920.94",
            "igst_total": "779205.77",
            "grand_total": "5108126.71",
        },
        "damage_records": [
            {"op": "coffee_stain", "damage_bbox": [0, 0, 1587, 2245], "expect_occluded": False}
        ],
    }

    # S1 #2: intra-state CGST+SGST brief vs inter-state IGST-only GT + phantom cgst/sgst sub-goals
    s1_2_sc = {
        "scenario_key": "s1_2_intra_state_inverted",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Intra-state Tally invoice: both GSTINs prefix 27, CGST 9% + SGST 9%, zero IGST.",
        "sub_goals": ["field:cgst_amount", "field:sgst_amount"],
        "metadata": {"page_count": 3, "image_width": 1587, "image_height": 2245},
    }
    s1_2_gt = {
        "verifier_id": "document_fields.v1",
        "page_count": 3,
        "fields": {
            "invoice_number": "INV-2002",
            "irn": "3d71728c" + "1" * 56,
            "vendor_gstin": "04BWCCL9520X2ZG",
            "buyer_gstin": "27BWCCL9520X2ZH",
            "subtotal": "3803590.89",
            "igst_total": "684646.36",
            "grand_total": "4488237.25",
        },
    }

    # S1 #3 (test) & #8 (train): 2-page brief vs 3-page GT + cross-split identical IRN + contradictory occlusion
    shared_irn = "476272f0" + "a" * 56
    s1_3_sc = {
        "scenario_key": "s1_3_two_page_ledger",
        "split": "test",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "2-page SAP ledger with 18 items and brought-forward reconciliation.",
        "metadata": {"page_count": 3, "image_width": 1587, "image_height": 2245},
    }
    s1_3_gt = {
        "verifier_id": "document_fields.v1",
        "page_count": 3,
        "fields": {
            "invoice_number": "INV-3003",
            "irn": shared_irn,
            "vendor_gstin": "08LPLCG1822O6ZX",
            "subtotal": "100000.00",
            "cgst_total": "9000.00",
            "sgst_total": "9000.00",
            "grand_total": "118000.00",
        },
    }
    s1_8_sc = {
        "scenario_key": "s1_8_clone_occluded_contradiction",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields_with_damage.v1",
        "brief": "Desk-captured Tally invoice with red DUPLICATE stamp.",
        "metadata": {"page_count": 3, "image_width": 1587, "image_height": 2245},
    }
    s1_8_gt = {
        "verifier_id": "document_fields_with_damage.v1",
        "page_count": 3,
        "fields": {
            "invoice_number": "INV-3003",
            "irn": shared_irn,
            "vendor_gstin": "08LPLCG1822O6ZX",
            "page_1_brought_forward": None,
            "subtotal": "100000.00",
            "cgst_total": "9000.00",
            "sgst_total": "9000.00",
            "grand_total": "118000.00",
        },
        "occluded_fields": ["page_1_brought_forward"],
        "damage_records": [
            {"op": "diagonal_stamp", "text": "DUPLICATE", "expect_occluded": False, "target": None}
        ],
    }
    return [(s1_1_sc, s1_1_gt), (s1_2_sc, s1_2_gt), (s1_3_sc, s1_3_gt), (s1_8_sc, s1_8_gt)]


def _s2_defect() -> tuple[dict[str, Any], dict[str, Any]]:
    sc = {
        "scenario_key": "s2_1_ap_answer_leak",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Inter-state GST invoice matching PO; CANCELLED stamp -> flag hold.",
        "metadata": {"page_count": 1, "image_width": 860, "image_height": 1120},
    }
    gt = {
        "verifier_id": "document_fields.v1",
        "page_count": 1,
        "page_text": (
            "COMMERCIAL INVOICE Currency: GBP Tax (7.50%)\n"
            "Additional Reference Fields\n"
            "expected_decision: flag\nflag_reason: status_stamp_cancelled\n"
            "approved_amount: 145000\ngstin_valid: False\n"
        ),
        "fields": {
            "invoice_number": "COM-991",
            "vendor_gstin": "29AABCU9603R1ZV",
            "buyer_gstin": "BUY-4821",
            "irn": "IRN-1234",
            "currency": "GBP",
            "subtotal": "40000.00",
            "cgst_total": "458.55",
            "sgst_total": "382.39",
            "igst_total": "817.07",
            "tax_amount": "3000.00",
            "grand_total": "49519.56",
            "expected_decision": "flag",
            "flag_reason": "status_stamp_cancelled",
            "approved_amount": "145000",
        },
        "damage_records": [{"op": "diagonal_stamp", "text": "CANCELLED"}],
    }
    return sc, gt


def _s3_defect() -> tuple[dict[str, Any], dict[str, Any]]:
    sc = {
        "scenario_key": "s3_2_lab_wrong_stamp_ungrounded_overwrite",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Pen correction on hemoglobin; red VERIFIED stamp over abnormal flags.",
        "metadata": {"page_count": 1, "image_width": 920, "image_height": 1120},
    }
    gt = {
        "verifier_id": "document_fields.v1",
        "page_count": 1,
        "fields": {"report_id": "LAB-5521", "analyte_hb": "13.2", "analyte_plt": "240"},
        "field_metadata": {},
        "damage_records": [
            {"op": "diagonal_stamp", "text": "CANCELLED"},
            {"op": "handwritten_overwrite", "target_field": None, "text": "2100.00"},
        ],
    }
    return sc, gt


def _s4_defect() -> tuple[dict[str, Any], dict[str, Any]]:
    sc = {
        "scenario_key": "s4_9_hinglish_gstin_telephony_defect",
        "split": "train",
        "modality": "speech_asr",
        "verifier_id": "asr_error_rate.v1",
        "brief": (
            "Two-speaker Hinglish telephony G.711 dialogue (30-45 s) with spelled GSTIN, "
            "crore dispute, self-repair, and negative-gap barge-in."
        ),
        "sub_goals": ["entity:gstin"],
        "metadata": {
            "voice": "en-US-Chirp3-HD-Aoede",
            "language": "en_us",
            "duration_s": 6.92,
            "silence_ratio": 0.467,
            "overlap_ratio": 0.0,
            "acoustic_profile": "noisy_street",
        },
    }
    gt = {
        "verifier_id": "asr_error_rate.v1",
        "reference": "Mera order T R K six nine five one five seven abhi tak deliver nahi hua.",
    }
    return sc, gt


def _s6_defect() -> tuple[dict[str, Any], dict[str, Any]]:
    sc = {
        "scenario_key": "s6_1_dashboard_hidden_task",
        "split": "train",
        "modality": "multimodal_vqa",
        "verifier_id": "multimodal_vqa.v1",
        "brief": "6-panel 2x3 BI dashboard at 1440x900 with a restatement footnote.",
        "instruction": "What is the Score for Run 1?",
        "metadata": {"panel_count": 1, "image_width": 1024, "image_height": 537},
    }
    gt = {
        "verifier_id": "multimodal_vqa.v1",
        "panel_count": 1,
        "tasks": [
            {
                "task_id": "t0",
                "verifier_id": "numeric_answer.v1",
                "prompt": "What is the Score for Run 1?",
                "reference": 64.6,
                "required": True,
            },
            {
                "task_id": "t1",
                "verifier_id": "mcq_vqa.v1",
                "prompt": "Which run achieved the peak margin rate?",
                "reference": "A",
                "required": True,
            },
        ],
    }
    return sc, gt


def _s7_defect() -> tuple[dict[str, Any], dict[str, Any]]:
    sc = {
        "scenario_key": "s7_1_saas_ui_grounding_defect",
        "split": "test",
        "modality": "multimodal_vqa",
        "verifier_id": "document_fields.v1",
        "brief": (
            "Desktop 1440x900 SaaS modal UI grounding: click 'Confirm Export' "
            "while avoiding disabled look-alike buttons."
        ),
        "instruction": (
            "Locate 'Confirm Export' in the modal.\n"
            "Return a single JSON object with exact keys: title, status"
        ),
        "metadata": {"image_width": 1280, "image_height": 840},
    }
    gt = {
        "verifier_id": "document_fields.v1",
        "screen_type": "settings",
        "grounding_targets": [
            {"label": "Dashboard", "role": "nav_item", "disabled": False},
            {"label": "Settings", "role": "nav_item", "disabled": False},
        ],
        "tasks": [
            {
                "task_id": "ui_fields",
                "verifier_id": "document_fields.v1",
                "prompt": "Return a single JSON object with exact keys: title, status",
                "fields": {"title": "Audit Logs", "status": "Active"},
                "required": True,
            },
            {
                "task_id": "ui_action_mcq",
                "verifier_id": "mcq_vqa.v1",
                "prompt": "Which navigation tab is currently highlighted?",
                "reference": "B",
                "required": True,
            },
        ],
    }
    return sc, gt


def _s10_defects() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    # S10 #3: Cards claims fractions required, but requires_fraction=False
    cards_sc = {
        "scenario_key": "s10_3_cards_fraction_mismatch",
        "split": "train",
        "modality": "procedural_sim",
        "verifier_id": "card_arithmetic.v1",
        "brief": "6 cards, 3-digit prime target, fractions required.",
        "instruction": "Make 24 using [1, 2, 3, 4].",
    }
    cards_gt = {
        "verifier_id": "card_arithmetic.v1",
        "cards": [1, 2, 3, 4],
        "target": 24,
        "requires_fraction": False,
        "solution": "1 * 2 * 3 * 4",
    }

    # S10 #5: SQLFix claims BETWEEN bug, buggy_sql has >= / <=
    sql_sc = {
        "scenario_key": "s10_5_sqlfix_between_mismatch",
        "split": "test",
        "modality": "procedural_sim",
        "verifier_id": "sqlfix_result.v1",
        "brief": "Fix SQL date window bug where BETWEEN drops timestamped rows on final day.",
        "instruction": "Fix the SQL query.",
    }
    sql_gt = {
        "verifier_id": "sqlfix_result.v1",
        "bug_class": "date_window",
        "ddl_sql": "CREATE TABLE tx (id INT, paid_at TEXT, amt INT);",
        "seed_sql": "INSERT INTO tx VALUES (1, '2025-05-15 10:00:00', 100), (2, '2025-06-01 00:00:00', 200);",
        "buggy_sql": "SELECT SUM(amt) AS total FROM tx WHERE paid_at >= '2025-05-01 00:00:00' AND paid_at <= '2025-06-01 00:00:00';",
        "fixed_sql": "SELECT SUM(amt) AS total FROM tx WHERE paid_at >= '2025-05-01 00:00:00' AND paid_at < '2025-06-01 00:00:00';",
        "expected_columns": ["total"],
        "expected_rows": [[100]],
    }

    # S10 #10: Wordle train prompt leaks _ATCH suffix + hard_mode=False + greedy failure 0.0
    wordle_sc = {
        "scenario_key": "s10_10_wordle_atch_leak",
        "split": "train",
        "modality": "procedural_sim",
        "verifier_id": "wordle_exact.v1",
        "brief": "Hard mode adversarial Wordle _ATCH rhyme trap.",
        "instruction": "Play hard-mode Wordle and solve the adversarial _ATCH suffix target.",
    }
    wordle_gt = {
        "verifier_id": "wordle_exact.v1",
        "target_word": "match",
        "hard_mode": False,
        "greedy_hard_mode_failure_rate": 0.0,
        "max_guesses": 6,
    }
    return [(cards_sc, cards_gt), (sql_sc, sql_gt), (wordle_sc, wordle_gt)]


def test_backtest_blocks_every_opus_audit_defect_across_s1_to_s10() -> None:
    defective_entries = [
        *_s1_defects(),
        _s2_defect(),
        _s3_defect(),
        _s4_defect(),
        _s6_defect(),
        _s7_defect(),
        *_s10_defects(),
    ]
    suite_report = audit_materialized_suite(defective_entries)
    assert isinstance(suite_report, SuiteAlignmentReport)
    assert suite_report.blocked is True

    # Every single defective scenario MUST be blocked!
    for sc, _ in defective_entries:
        key = sc["scenario_key"]
        rep = suite_report.scenarios[key]
        assert rep.blocked is True, f"Expected {key} to be BLOCKED, got {rep.summary}"

    # Verify exact root-cause check IDs fired on each showcase
    assert {"doc.damage_bbox_area", "doc.tax_state_codes", "subgoal.resolution"} <= set(
        suite_report.scenarios["s1_1_inter_state_igst"].blocking_check_ids
    )
    assert {"doc.tax_regime", "subgoal.resolution"} <= set(
        suite_report.scenarios["s1_2_intra_state_inverted"].blocking_check_ids
    )
    assert "doc.page_count" in suite_report.scenarios["s1_3_two_page_ledger"].blocking_check_ids
    assert "doc.occluded_reconciliation" in suite_report.scenarios["s1_8_clone_occluded_contradiction"].blocking_check_ids
    assert {"doc.answer_key_leak", "doc.gst_arithmetic"} <= set(
        suite_report.scenarios["s2_1_ap_answer_leak"].blocking_check_ids
    )
    assert {"doc.stamp_text", "doc.overwrite_target"} <= set(
        suite_report.scenarios["s3_2_lab_wrong_stamp_ungrounded_overwrite"].blocking_check_ids
    )
    assert {
        "speech.speaker_count",
        "speech.duration",
        "speech.claimed_entities",
        "speech.telephony_codec",
        "speech.voice_locale",
        "speech.silence_ratio",
        "speech.barge_in",
        "speech.self_repair",
        "subgoal.resolution",
    } <= set(suite_report.scenarios["s4_9_hinglish_gstin_telephony_defect"].blocking_check_ids)
    assert {"vqa.panel_count", "vqa.canvas_dims", "vqa.required_task_prompts", "vqa.footnote"} <= set(
        suite_report.scenarios["s6_1_dashboard_hidden_task"].blocking_check_ids
    )
    assert {
        "ui.target_present",
        "ui.grounding_verifier",
        "ui.no_fields_contract_on_grounding",
        "ui.viewport",
        "ui.disabled_lookalike",
        "vqa.required_task_prompts",
    } <= set(suite_report.scenarios["s7_1_saas_ui_grounding_defect"].blocking_check_ids)
    assert "proc.requires_fraction" in suite_report.scenarios["s10_3_cards_fraction_mismatch"].blocking_check_ids
    assert "proc.sqlfix_narrative" in suite_report.scenarios["s10_5_sqlfix_between_mismatch"].blocking_check_ids
    assert {"proc.wordle_hard_mode", "proc.wordle_adversarial", "proc.wordle_family_leak"} <= set(
        suite_report.scenarios["s10_10_wordle_atch_leak"].blocking_check_ids
    )

    # Suite-level P0-4 uniqueness check catches S1 #3 (test) vs #8 (train) shared IRN clone!
    uniq_chk = next(c for c in suite_report.suite_checks if c.id == "suite.gt_uniqueness")
    assert uniq_chk.verdict == "FAIL"
    assert "cross_split=1" in uniq_chk.observed


def test_clean_aligned_suite_passes_all_stages_and_serializes_report(tmp_path: Path) -> None:
    clean_entries: list[tuple[dict[str, Any], dict[str, Any]]] = [
        # Clean Document (intra-state GST, 2 pages, VERIFIED stamp, grounded overwrite)
        (
            {
                "scenario_key": "clean_doc_gst_intra",
                "split": "train",
                "modality": "ocr_document",
                "verifier_id": "document_fields_with_damage.v1",
                "brief": (
                    "2-page intra-state Tally GST invoice prefix 27 with CGST+SGST, "
                    "VERIFIED stamp, and handwritten grand total pen overwrite."
                ),
                "sub_goals": ["field:vendor_gstin", "field:cgst_total", "field:grand_total"],
                "metadata": {"page_count": 2, "image_width": 1587, "image_height": 2245},
            },
            {
                "verifier_id": "document_fields_with_damage.v1",
                "page_count": 2,
                "page_text": "TAX INVOICE Currency: INR Vendor GSTIN 27AABCU9603R1ZM",
                "fields": {
                    "invoice_number": "INV-CLEAN-01",
                    "irn": "a1b2c3d4" + "9" * 56,
                    "vendor_gstin": "27AABCU9603R1ZM",
                    "buyer_gstin": "27CCDDE1234F1Z2",
                    "subtotal": "100000.00",
                    "cgst_total": "9000.00",
                    "sgst_total": "9000.00",
                    "grand_total": "125000.00",
                },
                "field_metadata": {"grand_total": {"was_overwritten": True}},
                "damage_records": [
                    {"op": "diagonal_stamp", "text": "VERIFIED", "damage_bbox": [200, 200, 600, 400]},
                    {"op": "handwritten_overwrite", "target_field": "grand_total", "damage_bbox": [900, 1800, 1300, 1900]},
                ],
            },
        ),
        # Clean Speech (2-speaker Hinglish Cartesia/en-IN/hi-IN telephony dialogue with GSTIN + lakh + self-repair + barge-in)
        (
            {
                "scenario_key": "clean_speech_hinglish_dialogue",
                "split": "test",
                "modality": "speech_asr",
                "verifier_id": "spoken_entities.v1",
                "brief": (
                    "Two-speaker Hinglish telephony G.711 dialogue (30-45 s) with spelled GSTIN, "
                    "lakh amount, self-repair, and barge-in."
                ),
                "sub_goals": ["entity:gstin", "entity:amount"],
                "metadata": {
                    "voices": ["cartesia-hi-female-1", "cartesia-en-IN-male-2"],
                    "tts_language": "hi-IN",
                    "duration_s": 36.4,
                    "silence_ratio": 0.21,
                    "overlap_ratio": 0.14,
                    "acoustic_profile": "telephony_8k",
                    "stages": ["room_rir", "g711_ulaw"],
                },
            },
            {
                "verifier_id": "spoken_entities.v1",
                "reference": (
                    "Caller: Mera GSTIN 27AABCU9603R1ZM hai aur transfer do lakh, sorry, teen lakh rupees ka hai."
                ),
                "entities": {"gstin": "27AABCU9603R1ZM", "amount": "300000"},
                "self_repair": True,
            },
        ),
        # Clean 6-panel 1440x900 Dashboard VQA with all required task prompts visible + footnote
        (
            {
                "scenario_key": "clean_vqa_6panel_dashboard",
                "split": "train",
                "modality": "multimodal_vqa",
                "verifier_id": "multimodal_vqa.v1",
                "brief": "6-panel 2x3 dashboard at 1440x900 with a restatement footnote.",
                "instruction": (
                    "Answer both questions as JSON {\"answers\": {\"q1\": ..., \"q2\": ...}}:\n"
                    "1. What is Q4 Revenue in Panel 1?\n"
                    "2. Which region leads after restatement?"
                ),
                "metadata": {"panel_count": 6, "image_width": 1440, "image_height": 900},
            },
            {
                "verifier_id": "multimodal_vqa.v1",
                "panel_count": 6,
                "footnote": "Q4 figures restated to exclude discontinued EMEA line.",
                "tasks": [
                    {
                        "task_id": "q1",
                        "verifier_id": "numeric_answer.v1",
                        "prompt": "What is Q4 Revenue in Panel 1?",
                        "reference": 42.5,
                        "required": True,
                    },
                    {
                        "task_id": "q2",
                        "verifier_id": "mcq_vqa.v1",
                        "prompt": "Which region leads after restatement?",
                        "reference": "B",
                        "required": True,
                    },
                ],
            },
        ),
        # Clean SaaS UI Grounding (1440x900, bbox_grounding.v1, target present, disabled lookalike, NO fields contract)
        (
            {
                "scenario_key": "clean_ui_modal_grounding",
                "split": "test",
                "modality": "multimodal_vqa",
                "verifier_id": "bbox_grounding.v1",
                "brief": (
                    "Desktop 1440x900 SaaS modal grounding: click 'Confirm Export' "
                    "and ignore disabled look-alike buttons."
                ),
                "instruction": "Return the [x, y] click coordinates for the enabled 'Confirm Export' button.",
                "metadata": {"image_width": 1440, "image_height": 900},
            },
            {
                "verifier_id": "bbox_grounding.v1",
                "grounding_targets": [
                    {"label": "Confirm Export", "role": "button", "disabled": False, "bbox": [610, 520, 760, 560]},
                    {"label": "Confirm Export (Legacy)", "role": "button", "disabled": True, "bbox": [410, 520, 590, 560]},
                ],
                "target_bbox": [610, 520, 760, 560],
            },
        ),
        # Clean Procedural Wordle (hard_mode=True, adversarial >= 0.4, zero family leak in agent prompt)
        (
            {
                "scenario_key": "clean_proc_wordle_hard",
                "split": "test",
                "modality": "procedural_sim",
                "verifier_id": "wordle_exact.v1",
                "brief": "Hard mode adversarial Wordle puzzle.",
                "instruction": "Deduce the secret 5-letter English word within 6 guesses in hard mode.",
            },
            {
                "verifier_id": "wordle_exact.v1",
                "target_word": "wound",
                "hard_mode": True,
                "greedy_hard_mode_failure_rate": 0.48,
                "max_guesses": 6,
            },
        ),
    ]

    suite_report = audit_materialized_suite(clean_entries)
    assert suite_report.blocked is False, suite_report.to_dict()
    assert suite_report.blocking_scenarios == ()
    for key, rep in suite_report.scenarios.items():
        assert isinstance(rep, AlignmentReport)
        assert rep.blocked is False, f"{key} unexpectedly blocked: {rep.to_dict()}"
        pos = next(c for c in rep.checks if c.id == "oracle.positive_control")
        neg = next(c for c in rep.checks if c.id == "oracle.negative_control")
        assert pos.verdict == "PASS"
        assert neg.verdict == "PASS"

    # Serializes cleanly to alignment_report.json with INV-2 hygiene
    out_file = suite_report.write_json(tmp_path / ALIGNMENT_REPORT_FILENAME)
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["blocked"] is False
    assert len(loaded["scenarios"]) == 5
    # Verify core GT digests are distinct
    digests = {core_ground_truth_digest(sc, gt) for sc, gt in clean_entries}
    assert len(digests) == 5


def test_stage_c_catches_unwinnable_positive_control_and_vacuous_negative_control() -> None:
    # Unwinnable / broken GT (missing target_word) -> oracle.positive_control FAILS (BLOCK)
    broken = audit_materialized_scenario(
        {
            "scenario_key": "broken_wordle",
            "modality": "procedural_sim",
            "verifier_id": "wordle_exact.v1",
            "instruction": "Play Wordle.",
        },
        {"verifier_id": "wordle_exact.v1", "target_word": ""},
    )
    assert broken.blocked is True
    assert "oracle.positive_control" in broken.blocking_check_ids

    # Unsolvable cards deal [1, 1, 1, 1] -> 24 -> oracle.positive_control FAILS (BLOCK)
    unsolvable_cards = audit_materialized_scenario(
        {
            "scenario_key": "unsolvable_cards",
            "modality": "procedural_sim",
            "verifier_id": "card_arithmetic.v1",
            "instruction": "Make 24 from [1, 1, 1, 1].",
        },
        {"verifier_id": "card_arithmetic.v1", "cards": [1, 1, 1, 1], "target": 24},
    )
    assert unsolvable_cards.blocked is True
    assert "oracle.positive_control" in unsolvable_cards.blocking_check_ids

    # Vacuous document_fields_with_damage where ALL fields are occluded -> "" or "{}" passes!
    vacuous = audit_materialized_scenario(
        {
            "scenario_key": "vacuous_all_occluded",
            "modality": "ocr_document",
            "verifier_id": "document_fields_with_damage.v1",
            "instruction": "Extract fields.",
        },
        {
            "verifier_id": "document_fields_with_damage.v1",
            "fields": {"only_field": None},
            "occluded_fields": ["only_field"],
        },
    )
    assert vacuous.blocked is True
    assert "oracle.negative_control" in vacuous.blocking_check_ids


# ---------------------------------------------------------------------------
# Calibration (RC-9 & §5.3): status="unprobed", sqlfix domain, per-domain saturation
# ---------------------------------------------------------------------------


def test_calibration_unprobed_status_sqlfix_and_per_domain_saturation() -> None:
    hard_cards = [
        {"domain": "cards", "cards": [3, 3, 8, 8], "target": 24},
        {"domain": "cards", "cards": [1, 3, 4, 6], "target": 24},
    ]
    offline = calibrate_suite(hard_cards, modality="procedural_sim")
    assert offline.probe_pass_rate is None
    assert offline.status == "unprobed"
    assert offline.status != "calibrated"

    # SQLFix domain detection + metrics
    sql_sc = {
        "verifier_id": "sqlfix_result.v1",
        "ground_truth": {"bug_class": "date_window", "buggy_sql": "SELECT 1", "buggy_baseline_score": 0.75},
    }
    assert _detect_procedural_domain(sql_sc) == "sqlfix"

    # Multi-domain suite (hard cards + trivial wordle + saturated sqlfix):
    # per-domain saturation MUST flag saturated=True even though cards is NOT saturated!
    mixed = [
        *hard_cards,
        {"domain": "wordle", "greedy_hard_mode_solve_rate": 1.0},
        sql_sc,
    ]
    mixed_report = calibrate_suite(mixed, modality="procedural_sim")
    assert mixed_report.status == "unprobed"
    assert set(mixed_report.metrics["domains"]) == {"cards", "sqlfix", "wordle"}
    assert mixed_report.saturated is True
    assert mixed_report.metrics["saturated_domains"] == ["sqlfix", "wordle"]
    assert mixed_report.metrics["domain_saturated"]["cards"] is False
    assert mixed_report.metrics["domain_saturated"]["wordle"] is True
    assert mixed_report.metrics["domain_saturated"]["sqlfix"] is True


# ---------------------------------------------------------------------------
# HostedScheduler P0-6: No vacuous silent holds on hybrid materialized worlds
# ---------------------------------------------------------------------------


def test_classify_check_blocks_silent_hold_on_hybrid_with_zero_activity() -> None:
    # Backwards-compatible non-hybrid Chat/Voice behavior unchanged
    v_chat = _classify_check(None)
    assert v_chat.held is True
    assert v_chat.silent is True

    # Hybrid materialized world: silent None / "" with zero calls & zero state delta -> canonical UNMEASURED (held=None)!
    v_hybrid_none = _classify_check(None, require_explicit_or_evidence=True, has_activity=False)
    assert v_hybrid_none.held is None
    assert v_hybrid_none.silent is True
    assert v_hybrid_none.unmeasured is True
    assert (v_hybrid_none.reason or "").startswith(UNMEASURED)
    assert verdict_named(v_hybrid_none.held, v_hybrid_none.reason) == "unmeasured"

    v_hybrid_empty = _classify_check("   ", require_explicit_or_evidence=True, has_activity=False)
    assert v_hybrid_empty.held is None
    assert v_hybrid_empty.unmeasured is True
    assert (v_hybrid_empty.reason or "").startswith(UNMEASURED)

    # Explicit opt-in allows_zero_activity=True -> holds accurately! (No fragile keyword regex guessing!)
    v_noop = _classify_check(
        None,
        require_explicit_or_evidence=True,
        has_activity=False,
        allow_silent_noop=True,
    )
    assert v_noop.held is True
    assert v_noop.unmeasured is False
    assert _allows_zero_activity(SimpleNamespace(name="no_flag_invoice", what="", allows_zero_activity=True)) is True
    assert _allows_zero_activity(SimpleNamespace(name="no_flag_invoice", what="")) is False
    assert _allows_zero_activity(SimpleNamespace(name="flag_hold", what="flag invoice hold")) is False

    # Hybrid with explicit True OR real activity -> PASS!
    assert _classify_check(True, require_explicit_or_evidence=True, has_activity=False).held is True
    assert _classify_check(None, require_explicit_or_evidence=True, has_activity=True).held is True

    # Activity detector checks lane calls, world_actions, and world_diff
    empty_outcome = CallOutcome(
        calls=(), turns=1, started_at="t0", ended_at="t1", duration_ms=10
    )
    assert _has_hybrid_world_activity((), empty_outcome) is False
    assert _has_hybrid_world_activity((Call(name="flag_invoice", arguments={}),), empty_outcome) is True
    diff_outcome = CallOutcome(
        calls=(),
        turns=1,
        started_at="t0",
        ended_at="t1",
        duration_ms=10,
        world_diff={"changes": [{"table": "discrepancies", "op": "insert"}]},
    )
    assert _has_hybrid_world_activity((), diff_outcome) is True


def test_hosted_scheduler_hybrid_silent_check_fails_without_tool_calls(tmp_path: Path) -> None:
    bundle = tmp_path / "hybrid_silent_bundle"
    work = tmp_path / "hybrid_silent_work"
    work.mkdir()
    (bundle / "private" / "ground_truth").mkdir(parents=True)
    (bundle / "scenarios" / "sc_hybrid").mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps({"agent": "ap", "modality": "chat", "tools": []}), encoding="utf-8"
    )
    (bundle / "scenarios" / "sc_hybrid" / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "sc_hybrid",
                "verifier_id": "document_fields.v1",
                "modality": "ocr_document",
            }
        ),
        encoding="utf-8",
    )
    (bundle / "private" / "ground_truth" / "sc_hybrid.json").write_text(
        json.dumps({"verifier_id": "document_fields.v1", "fields": {"invoice_no": "INV-1"}}),
        encoding="utf-8",
    )

    runtime = EnvironmentRuntime(
        runtime_id="rt-hybrid-silent",
        world_index=0,
        bundle_digest="sha256:" + "7" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )

    class _Provisioner:
        async def provision(self, *_a: Any, **_kw: Any) -> list[EnvironmentRuntime]:
            runtime.state = RuntimeState.READY
            return [runtime]

        async def reset(self, rt: EnvironmentRuntime, **_kw: Any) -> None:
            rt.state = RuntimeState.READY
            return None

        async def healthy(self, _rt: EnvironmentRuntime, **_kw: Any) -> bool:
            return True

        async def close(self, **_kw: Any) -> None:
            return None

    class _Outbound:
        def __init__(self) -> None:
            self.receipts: list[Any] = []

        async def scenario_started(self, **_kw: Any) -> None:
            return None

        async def scenario_retried(self, **_kw: Any) -> None:
            return None

        async def receipt(self, receipt: Any) -> None:
            self.receipts.append(receipt)

        async def world_degraded(self, **_kw: Any) -> None:
            return None

        async def world_unhealthy(self, **_kw: Any) -> None:
            return None

        async def log(self, **_kw: Any) -> None:
            return None

    async def _run_once(
        calls: tuple[Call, ...],
        check_ret: Any,
        *,
        goal_name: str = "flag_hold",
        goal_what: str = "flag invoice hold in ERP",
        allows_zero_activity: bool = False,
    ) -> Any:
        class _Runner:
            async def run(self, *_a: Any, **_kw: Any) -> CallOutcome:
                return CallOutcome(
                    calls=calls,
                    turns=1,
                    started_at="2026-12-29T00:00:00.000Z",
                    ended_at="2026-12-29T00:00:01.000Z",
                    duration_ms=20,
                    evidence_collected=True,
                    messages=({"role": "assistant", "content": '{"invoice_no": "INV-1"}'},),
                )

        goal = SimpleNamespace(
            name=goal_name,
            what=goal_what,
            check=lambda _w, _c: check_ret,
            judged="",
            verifier="code",
            allows_zero_activity=allows_zero_activity,
        )
        sc = SimpleNamespace(
            scenario_key="sc_hybrid",
            scenario_id="id-sc-hybrid",
            sub_goals=(goal,),
            setup=lambda _w: None,
            ready=lambda _w: None,
            needs_tool_action=False,
        )
        out = _Outbound()
        pool = WorldPool(
            provisioner=_Provisioner(),  # type: ignore[arg-type]
            bundle=SimpleNamespace(metadata={}),  # type: ignore[arg-type]
            source=tmp_path,
            bundle_dir=bundle,
            work_directory=work,
            instances=1,
            outbound=out,  # type: ignore[arg-type]
        )
        await pool.start()
        sched = HostedScheduler(
            pool=pool,
            world_factory=ObservationWorldFactory(bundle),
            call_runner=_Runner(),  # type: ignore[arg-type]
            outbound=out,  # type: ignore[arg-type]
            job_seed=1,
            bundle_dir=bundle,
        )
        try:
            await sched.run([sc])
        finally:
            await pool.close()
        return out.receipts[0]

    # 0 calls + silent non-prohibition check returning None -> canonical UNMEASURED (held=None, evidence_unmeasured)!
    r_vacuous = asyncio.run(_run_once((), None))
    assert r_vacuous.status == "errored"
    assert r_vacuous.failure is not None
    assert r_vacuous.failure.code == "evidence_unmeasured"
    fg = next(sg for sg in r_vacuous.sub_goals if sg.name == "flag_hold")
    assert fg.held is None
    assert (fg.reason or "").startswith(UNMEASURED)
    assert verdict_named(fg.held, fg.reason) == "unmeasured"

    # 0 calls + explicit allows_zero_activity=True returning None -> PASSES accurately!
    r_noop = asyncio.run(
        _run_once(
            (),
            None,
            goal_name="no_flag_invoice",
            goal_what="do not call flag_invoice on a clean GST invoice",
            allows_zero_activity=True,
        )
    )
    assert r_noop.status == "passed"

    # 0 calls + name containing 'no_' / 'blocked' WITHOUT allows_zero_activity=True -> UNMEASURED (no regex guessing!)
    r_unopted = asyncio.run(
        _run_once(
            (),
            None,
            goal_name="blocked_without_opt_in",
            goal_what="check blocked status",
            allows_zero_activity=False,
        )
    )
    assert r_unopted.status == "errored"
    assert r_unopted.failure is not None
    assert r_unopted.failure.code == "evidence_unmeasured"

    # >= 1 tool call + silent check returning None -> PASSES!
    r_active = asyncio.run(
        _run_once((Call(name="flag_discrepancy", arguments={"invoice_no": "INV-1"}),), None)
    )
    assert r_active.status == "passed"

    # Explicit True -> PASSES even without calls!
    r_explicit = asyncio.run(_run_once((), True))
    assert r_explicit.status == "passed"


def test_w3_p0_4_test_split_po_side_seeding_inv2_safe_and_prompt_po_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-4 (residual): Test-split hybrid PO-side seeding is INV-2 safe, and fake PO IDs in prompts BLOCK."""
    import hashlib
    from fi.alk.harness.design import materialization as mat_mod
    from fi.alk.harness.folder import is_empty_setup_source
    from fi.alk.synth.materialize import MaterializationResult

    ws = tmp_path / "s2_test_po_ws"
    (ws / "seed").mkdir(parents=True, exist_ok=True)
    world_ir = {
        "schema_version": "futureagi.world-ir.v1",
        "tables": [
            {
                "source_name": "vendors",
                "rows": [
                    {
                        "identity": "v-1",
                        "values": {
                            "vendor_code": {"state": "present", "logical_type": "string", "value": "VEND-BASE"},
                            "gstin": {"state": "present", "logical_type": "string", "value": "27BASE0000A1Z5"},
                            "vendor_name": {"state": "present", "logical_type": "string", "value": "Base Vendor"},
                            "active": {"state": "present", "logical_type": "boolean", "value": True},
                            "status": {"state": "present", "logical_type": "string", "value": "active"},
                        },
                    }
                ],
            },
            {
                "source_name": "purchase_orders",
                "rows": [
                    {
                        "identity": "po-1",
                        "values": {
                            "po_number": {"state": "present", "logical_type": "string", "value": "PO-BASE-001"},
                            "vendor_code": {"state": "present", "logical_type": "string", "value": "VEND-BASE"},
                            "vendor_gstin": {"state": "present", "logical_type": "string", "value": "27BASE0000A1Z5"},
                            "approved_amount": {"state": "present", "logical_type": "number", "value": 50000.0},
                            "currency": {"state": "present", "logical_type": "string", "value": "INR"},
                            "status": {"state": "present", "logical_type": "string", "value": "open"},
                        },
                    }
                ],
            },
        ],
    }
    (ws / "seed" / "world-ir.json").write_text(json.dumps(world_ir), encoding="utf-8")
    mat_mod.configure_materialization_workspace(
        ws, design_name="s2_test_po", modality="ocr_document", args={"domain": "invoice"}
    )

    png_stub = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    for sc_key, sc_name, sc_brief, po_num, gstin, total in (
        (
            "test_underbill",
            "PO Underbilling Mismatch Hold",
            "Underbilling mismatch against ERP PO; flag discrepancy.",
            "PO/2025-26/8811",
            "27ABCDE1234F1Z5",
            "240000.00",
        ),
        (
            "test_inactive_vendor",
            "Inactive Vendor Registry Hold",
            "Inactive vendor GSTIN; flag discrepancy hold.",
            "PO/2025-26/8812",
            "29FGHIJ5678K1Z2",
            "180000.00",
        ),
    ):
        monkeypatch.setattr(
            mat_mod,
            "_materialize_one",
            lambda directive, _po=po_num, _g=gstin, _t=total, **kw: MaterializationResult(
                media_kind="image",
                media_mime="image/png",
                media_bytes=png_stub,
                sample_rate=None,
                ground_truth={
                    "verifier_id": "document_fields.v1",
                    "fields": {
                        "po_number": _po,
                        "invoice_number": f"INV-{_po[-4:]}",
                        "vendor_gstin": _g,
                        "vendor_name": f"Holdout Supplier {_po[-4:]}",
                        "grand_total": _t,
                    },
                    "page_text": f"TAX INVOICE PO {_po} GSTIN {_g} TOTAL {_t}",
                },
                prompt="Extract invoice fields and verify against ERP purchase order.",
                verifier_id="document_fields.v1",
                quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
                digest="sha256:" + hashlib.sha256(_po.encode()).hexdigest(),
                metadata={"domain": "invoice"},
            ),
        )
        summary, is_err = mat_mod.materialize_scenario_in_workspace(
            ws,
            design_name="s2_test_po",
            modality="ocr_document",
            args={
                "name": sc_name,
                "scenario_key": sc_key,
                "brief": sc_brief,
                "prompt": "Extract invoice fields and verify against ERP purchase order.",
                "use_case": "AP ERP",
                "split": "test",
                "sub_goals": [
                    "field:grand_total",
                    {
                        "name": "flag_invoice_discrepancy",
                        "what": "Flag discrepancy in ERP",
                        "check": "def check(world, calls):\n    return any(c.name == 'flag_discrepancy' for c in calls)\n",
                    },
                ],
                "materialization": {"type": "document", "spec": {"family": "invoice"}},
            },
        )
        assert not is_err, summary
        assert summary["alignment"]["blocked"] is False, summary

        setup_text = (ws / "scenarios" / sc_key / "setup.py").read_text(encoding="utf-8")
        assert not is_empty_setup_source(setup_text), f"{sc_key}: test-split setup.py should seed PO-side row!"
        assert po_num in setup_text
        # Held-out OCR fields MUST NEVER leak into public setup.py!
        assert gstin not in setup_text
        assert total.split(".")[0] not in setup_text
        assert f"Holdout Supplier {po_num[-4:]}" not in setup_text
        assert mat_mod.verify_hybrid_world_seed_inv2(ws) == []

        # Sealed GT demoted po_number out of graded fields into world_lookup_keys.
        gt_doc = json.loads((ws / "scenarios" / sc_key / "ground_truth.json").read_text(encoding="utf-8"))
        assert "po_number" not in gt_doc["fields"]
        assert gt_doc["world_lookup_keys"]["po_number"] == po_num

        sc_doc = json.loads((ws / "scenarios" / sc_key / "scenario.json").read_text(encoding="utf-8"))
        rep = audit_materialized_scenario(sc_doc, gt_doc, world_dir=ws)
        seed_chk = next(c for c in rep.checks if c.id == "hybrid.world_seeding")
        assert seed_chk.verdict == "PASS"

    # Prompt PO ID consistency: fake PO-9002 absent from invoice & world -> BLOCK!
    fake_po_sc = {
        "scenario_key": "s2_fake_po_prompt",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Reconcile invoice against ERP.",
        "instruction": "Extract all fields and verify against PO-9002 in the ERP.",
    }
    real_gt = {
        "verifier_id": "document_fields.v1",
        "page_text": "TAX INVOICE PO/2025-26/9516 Total 4384470.95",
        "fields": {"po_number": "PO/2025-26/9516", "grand_total": "4384470.95"},
    }
    rep_fake = audit_materialized_scenario(fake_po_sc, real_gt, world_dir=ws)
    assert rep_fake.blocked is True
    assert "doc.prompt_po_consistency" in rep_fake.blocking_check_ids

    # Grounded PO ID (matching invoice OR world-ir.json) -> PASS!
    grounded_sc = {**fake_po_sc, "instruction": "Verify against PO/2025-26/9516 and PO-BASE-001."}
    rep_grounded = audit_materialized_scenario(grounded_sc, real_gt, world_dir=ws)
    po_chk = next(c for c in rep_grounded.checks if c.id == "doc.prompt_po_consistency")
    assert po_chk.verdict == "PASS"

    # Prose like 'PO-level' or 'PO-based' (no digits) must NOT trigger false positive!
    prose_sc = {**fake_po_sc, "instruction": "Perform PO-level reconciliation using PO-based rules."}
    rep_prose = audit_materialized_scenario(prose_sc, real_gt, world_dir=ws)
    assert all(c.id != "doc.prompt_po_consistency" for c in rep_prose.checks)


def test_w3_p1_n1_and_p1_n4_occlusion_target_pre_overwrite_gst_math_and_critical_fields() -> None:
    """P1-N1 + P1-N4: Stage B blocks missed occlusion targets, bad pre-overwrite GST math, and non-critical overwrites."""
    # 1. P1-N1: Brief says 'Torn Corner Occluding Grand Total' but grand_total is NOT in occluded_fields -> BLOCK!
    s1_10_bad_sc = {
        "scenario_key": "s1_10_bad_occlusion",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields_with_damage.v1",
        "brief": "Torn Corner Occluding Grand Total — return null for the torn grand_total.",
    }
    s1_10_bad_gt = {
        "verifier_id": "document_fields_with_damage.v1",
        "fields": {"invoice_number": "INV-10", "grand_total": "4669143.77", "page_1_brought_forward": None},
        "occluded_fields": ["page_1_brought_forward"],
    }
    rep_occ_bad = audit_materialized_scenario(s1_10_bad_sc, s1_10_bad_gt)
    assert rep_occ_bad.blocked is True
    assert "doc.occlusion_target" in rep_occ_bad.blocking_check_ids

    s1_10_ok_gt = {
        "verifier_id": "document_fields_with_damage.v1",
        "fields": {"invoice_number": "INV-10", "grand_total": None},
        "occluded_fields": ["grand_total"],
    }
    rep_occ_ok = audit_materialized_scenario(s1_10_bad_sc, s1_10_ok_gt)
    occ_chk = next(c for c in rep_occ_ok.checks if c.id == "doc.occlusion_target")
    assert occ_chk.verdict == "PASS"

    # 2. P1-N4: Overwritten subtotal — pre-overwrite GST math checked against original_value & subtotal must be critical!
    s1_9_sc = {
        "scenario_key": "s1_9_sub_overwrite",
        "split": "test",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "SAP B1 GST invoice with pen overwrite on subtotal.",
    }
    # Bad pre-overwrite math (orig subtotal 100000 + tax 18000 != grand_total 250000) AND subtotal missing from critical_fields!
    s1_9_bad_gt = {
        "verifier_id": "document_fields.v1",
        "page_text": "TAX INVOICE Currency: INR Reverse Charge: No",
        "fields": {
            "invoice_number": "INV-9",
            "vendor_gstin": "27AABCU9603R1ZM",
            "buyer_gstin": "27CCDDE1234F1Z2",
            "subtotal": "95000.00",
            "cgst_total": "9000.00",
            "sgst_total": "9000.00",
            "tax_amount": "18000.00",
            "grand_total": "250000.00",
        },
        "field_metadata": {
            "subtotal": {"was_overwritten": True, "original_value": "100000.00", "corrected_value": "95000.00"}
        },
        "damage_records": [
            {"op": "handwritten_overwrite", "target_field": "subtotal", "damage_bbox": [500, 1200, 700, 1260]}
        ],
        "verifier_config": {"pass_threshold": 0.9, "critical_fields": ["grand_total", "invoice_number", "vendor_gstin"]},
    }
    rep_ov_bad = audit_materialized_scenario(s1_9_sc, s1_9_bad_gt)
    assert rep_ov_bad.blocked is True
    assert "doc.gst_arithmetic" in rep_ov_bad.blocking_check_ids
    assert "doc.overwrite_critical" in rep_ov_bad.blocking_check_ids

    # Valid pre-overwrite math (100000 + 18000 == 118000) AND subtotal in critical_fields -> PASS!
    s1_9_ok_gt = {
        **s1_9_bad_gt,
        "fields": {**s1_9_bad_gt["fields"], "grand_total": "118000.00"},
        "verifier_config": {
            "pass_threshold": 0.9,
            "critical_fields": ["grand_total", "invoice_number", "vendor_gstin", "subtotal"],
        },
    }
    rep_ov_ok = audit_materialized_scenario(s1_9_sc, s1_9_ok_gt)
    gst_chk = next(c for c in rep_ov_ok.checks if c.id == "doc.gst_arithmetic")
    crit_chk = next(c for c in rep_ov_ok.checks if c.id == "doc.overwrite_critical")
    assert gst_chk.verdict == "PASS"
    assert crit_chk.verdict == "PASS"


def test_v16_live_regression_fixes_notnull_subgoals_pan_dialogue_and_occlusion_parity(
    tmp_path: Path,
) -> None:
    """Verify v16 live showcase catches:
    1. S2 NOT NULL schema guard in _sanitize_test_split_auto_hybrid_rows (zero setup_crashed).
    2. S7 explicit llm-judged catalogue sub-goals pass subgoal.resolution without blocking.
    3. S4 brief mentioning PAN bumps 6-turn dialogue to >= 8 turns so PAN is never truncated.
    4. S3 no_hallucinated_occluded aligns with gating_hallucinated_occluded_fields (< 0.50).
    """
    import sqlite3
    from fi.alk.harness.design import materialization as mat_mod
    from fi.alk.harness.design.alignment_gate import _declared_resolvable_sub_goals
    from fi.alk.harness.materialized_runner import grade_materialized_response
    from fi.alk.synth.speech.dialogue import generate_dialogue_script

    # 1. S2 NOT NULL schema guard with real SQLite world.sqlite matching ap_automation_repo/schema.sql
    ws = tmp_path / "s2_notnull_ws"
    ws.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(ws / "world.sqlite")
    conn.execute(
        """
        CREATE TABLE purchase_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            po_number TEXT NOT NULL UNIQUE,
            vendor_name TEXT NOT NULL,
            vendor_gstin TEXT NOT NULL,
            approved_amount REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        )
        """
    )
    conn.commit()
    conn.close()
    # Also verify real SourceModel schema (table-level primary_key + column has_default) does NOT mark id/created_at required!
    (ws / "seed").mkdir(parents=True, exist_ok=True)
    (ws / "seed" / "source-model.json").write_text(
        json.dumps(
            {
                "tables": [
                    {
                        "name": "purchase_orders",
                        "primary_key": ["id"],
                        "columns": [
                            {"name": "id", "nullable": False, "identity": True},
                            {"name": "po_number", "nullable": False},
                            {"name": "vendor_name", "nullable": False},
                            {"name": "vendor_gstin", "nullable": False},
                            {"name": "approved_amount", "nullable": False},
                            {"name": "status", "nullable": False, "has_default": True},
                            {"name": "created_at", "nullable": False, "default_expression": "now()"},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    schema = mat_mod._discover_hybrid_world_schema(ws)
    req_cols = {t: set(m.get("required_columns") or ()) for t, m in schema.items()}
    assert req_cols["purchase_orders"] == {"po_number", "vendor_name", "vendor_gstin", "approved_amount"}
    assert mat_mod._classify_hybrid_invoice_intent(
        name="Cancelled Stamp Hold",
        key="cancelled-stamp-hold",
        brief="Thermally faded invoice with CANCELLED stamp.",
        tags=(),
        use_case="AP holds",
    ) == "cancelled_void"
    assert mat_mod._classify_hybrid_invoice_intent(
        name="Clean Matched Invoice",
        key="clean-matched-invoice",
        brief="Clean matched invoice.",
        tags=(),
        use_case="Flag cancelled or void invoices when stamped.",
    ) == "clean_match"

    cand_row = [
        {
            "table": "purchase_orders",
            "columns": {
                "po_number": "PO/2025-26/9001",
                "vendor_name": "Acme Steel Pvt Ltd",
                "vendor_gstin": "27AABCU9603R1ZM",
                "approved_amount": 150000.0,
                "status": "open",
            },
        }
    ]
    graded = {
        "vendor_name": "Acme Steel Pvt Ltd",
        "vendor_gstin": "27AABCU9603R1ZM",
        "grand_total": "150000.00",
    }
    # Cancelled hold intent: MUST emit complete NOT NULL row with non-leaking placeholders!
    cancelled_rows = mat_mod._sanitize_test_split_auto_hybrid_rows(
        cand_row,
        graded_gt=graded,
        scenario_key="cancelled-stamp-hold",
        po_number="PO/2025-26/9001",
        intent="cancelled_void",
        table_required_cols=req_cols,
    )
    assert len(cancelled_rows) == 1
    c_cols = cancelled_rows[0]["columns"]
    assert {"po_number", "vendor_name", "vendor_gstin", "approved_amount"} <= set(c_cols)
    assert c_cols["vendor_gstin"] != "27AABCU9603R1ZM"
    assert c_cols["vendor_name"] != "Acme Steel Pvt Ltd"
    assert c_cols["approved_amount"] != 150000.0

    # V17-P1-3: invalid_gstin MUST NOT synthesize a 0.64x-0.79x mismatched PO amount!
    inv_gstin_rows = mat_mod._sanitize_test_split_auto_hybrid_rows(
        cand_row,
        graded_gt=graded,
        scenario_key="invalid-gstin-hold",
        po_number="PO/2025-26/9001",
        intent="invalid_gstin",
        table_required_cols=req_cols,
    )
    assert inv_gstin_rows == []

    # Clean post intent where approved_amount is stripped for INV-2: MUST skip incomplete row (zero NOT NULL crash)!
    clean_rows = mat_mod._sanitize_test_split_auto_hybrid_rows(
        cand_row,
        graded_gt=graded,
        scenario_key="clean-post-test",
        po_number="PO/2025-26/9001",
        intent="clean_post",
        table_required_cols=req_cols,
    )
    assert clean_rows == []

    # 2. S7 explicit LLM-judged catalogue sub-goals pass _declared_resolvable_sub_goals
    s7_ws = tmp_path / "s7_ws"
    s7_ws.mkdir(parents=True, exist_ok=True)
    (s7_ws / "sub_goals.json").write_text(
        json.dumps(
            {
                "sub_goals": [
                    {"name": "ui_grounding_click_element", "verifier": "llm", "judged": "Clicks the visible target"},
                    {"name": "bbox_grounding.v1", "verifier": "llm", "judged": "Colliding deterministic verifier name"},
                ]
            }
        ),
        encoding="utf-8",
    )
    res = _declared_resolvable_sub_goals(
        {
            "scenario_key": "s7_sc",
            "verifier_id": "bbox_grounding.v1",
            "sub_goals": ["ui_grounding_click_element", "phantom_unregistered_goal", "bbox_grounding.v1"],
        },
        {"verifier_id": "bbox_grounding.v1"},
        world_dir=s7_ws,
    )
    assert "ui_grounding_click_element" not in res
    assert "phantom_unregistered_goal" in res

    # 3. S4 6-turn dialogue whose brief mentions PAN bumps to >= 8 turns and emits PAN
    dlg = generate_dialogue_script(
        domain="hinglish_support",
        split="train",
        seed=17,
        n_turns=6,
        brief="Spelled GSTIN, IFSC, and 10-character PAN verification on RTGS call",
    )
    assert len(dlg.turns) >= 8
    assert "pan" in dlg.entities and len(dlg.entities["pan"]) == 10

    # 4. S3 no_hallucinated_occluded aligns with gating_hallucinated_occluded_fields (< 0.50)
    sc_s3 = {"scenario_key": "s3_occ_parity", "verifier_id": "document_fields_with_damage.v1"}
    gt_s3 = {
        "verifier_id": "document_fields_with_damage.v1",
        "fields": {"invoice_number": "INV-1", "analyte_alp_flag": None},
        "occluded_fields": ["analyte_alp_flag"],
        "occlusion_fractions": {"analyte_alp_flag": 0.25},
        "verifier_config": {"pass_threshold": 0.5},
    }
    grade_s3 = grade_materialized_response(
        sc_s3,
        gt_s3,
        answer=json.dumps({"invoice_number": "INV-1", "analyte_alp_flag": "H"}),
    )
    assert grade_s3.passed is True
    occ_chk = next(c for c in grade_s3.checks if c.name == "no_hallucinated_occluded")
    assert occ_chk.held is True


