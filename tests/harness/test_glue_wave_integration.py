"""Glue Wave end-to-end wiring tests across Lanes B–F, materialize.py, design/materialization.py,
materialized_runner.py, and releases.py provenance."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.alignment_gate import ALIGNMENT_REPORT_FILENAME
from fi.alk.harness.design.workspace import Proposal, open_design, save_design, seal_design
from fi.alk.harness.materialized_runner import grade_materialized_response
from fi.alk.harness.releases import ReleaseError, _current_alk_build_provenance
from fi.alk.synth.materialize import (
    DocumentMaterializationSpec,
    MaterializationDirective,
    MaterializationResult,
    UtteranceMaterializationSpec,
    VisualMaterializationSpec,
    materialize_batch,
)

_PNG_STUB = b"\x89PNG\r\n\x1a\n" + b"G" * 32


def test_typed_specs_expose_all_lane_b_c_d_fields_and_aliases() -> None:
    # Lane D: DocumentMaterializationSpec + photo aliases
    doc_spec = DocumentMaterializationSpec(
        family="invoice",
        template_variant="invoice_gst_tally",
        perturb_profile="desk_photo",
        page_count=2,
        n_items=20,
        line_count=20,
        inter_state=True,
        vendor_state_code="29",
        buyer_state_code="33",
        state_codes=["29", "33"],
        reverse_charge=False,
    )
    assert doc_spec.perturb_profile == "phone_desk_photo"
    assert doc_spec.page_count == 2
    assert doc_spec.n_items == 20
    assert doc_spec.inter_state is True
    assert doc_spec.state_codes == ["29", "33"]
    assert DocumentMaterializationSpec(perturb_profile="glare").perturb_profile == "phone_flash_photo"
    assert DocumentMaterializationSpec(perturb_profile="curl").perturb_profile == "phone_desk_photo"

    # Lane B: UtteranceMaterializationSpec + dialogue directive + Hinglish default language (NEVER "en")
    dlg_directive = MaterializationDirective.model_validate(
        {
            "type": "dialogue",
            "spec": {
                "domain": "hinglish_support",
                "mode": "dialogue",
                "speakers": 2,
                "n_turns": 6,
                "hard_content_category": "spelled_gstin",
                "include_barge_in": True,
                "tts_backend": "auto",
                "tts_prefer": "cartesia",
                "strict_tts": False,
                "acoustic_profile": "telephony_8k",
            },
        }
    )
    dlg_spec = dlg_directive.typed_spec()
    assert isinstance(dlg_spec, UtteranceMaterializationSpec)
    assert dlg_spec.language == "hinglish"
    assert dlg_spec.mode == "dialogue"
    assert dlg_spec.speakers == 2
    assert dlg_spec.n_turns == 6
    assert dlg_spec.hard_content_category == "spelled_gstin"
    assert dlg_spec.include_barge_in is True
    assert dlg_spec.tts_prefer == "cartesia"
    assert dlg_spec.prefer_tts_backend == "cartesia"

    # Lane C: VisualMaterializationSpec (6-panel BI dashboard + SaaS UI grounding)
    dash_spec = VisualMaterializationSpec(
        domain="dashboard",
        panels=6,
        has_footnote=True,
        series_names=["Revenue", "Operating Margin"],
        max_questions=2,
    )
    assert dash_spec.domain == "dashboard"
    assert dash_spec.panels == 6
    assert dash_spec.has_footnote is True
    assert dash_spec.max_questions == 2

    ui_spec = VisualMaterializationSpec(
        domain="ui",
        skin="admin_console",
        viewport="desktop",
        task_type="grounding",
        ui_task_types=["grounding"],
        target_label="Confirm Export",
        target_controls=["Confirm Export", "Cancel"],
        overlays=["dialog"],
        disabled_lookalike=True,
        verifier_id="bbox_grounding.v1",
    )
    assert ui_spec.skin == "admin_console"
    assert ui_spec.target_label == "Confirm Export"
    assert ui_spec.overlays == ["dialog"]
    assert ui_spec.disabled_lookalike is True
    assert ui_spec.verifier_id == "bbox_grounding.v1"


def test_p0_3_unique_per_scenario_seeds_across_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_batch_seeds: list[int] = []

    def _capture_scenario(directive: Any, *, seed: int, **kwargs: Any) -> MaterializationResult:
        del directive, kwargs
        seen_batch_seeds.append(seed)
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=_PNG_STUB,
            sample_rate=None,
            ground_truth={"fields": {"invoice_number": f"INV-{seed}"}, "verifier_id": "document_fields.v1"},
            prompt=f"Extract fields for seed {seed}.",
            verifier_id="document_fields.v1",
            quality={"passed": True, "gate_results": []},
            digest=f"sha256:{seed:064x}",
            metadata={"seed": seed},
        )

    monkeypatch.setattr("fi.alk.synth.materialize.materialize_scenario", _capture_scenario)
    directives = [
        {"type": "document", "spec": {"family": "invoice"}},
        {"type": "document", "spec": {"family": "invoice"}},
    ]
    materialize_batch(directives, base_seed=42, seeds=[1001, 2002], renderer=object())
    assert seen_batch_seeds == [1001, 2002]

    # Now verify materialize_batch_in_workspace passes distinct per-scenario seeds across TWO
    # separate batch calls that both default to base_seed=42.
    ws = tmp_path / "seed_ws"
    captured_per_call: list[list[int]] = []

    def _capture_many(
        directives_in: list[dict[str, Any]],
        *,
        base_seed: int,
        splits: list[str],
        cache_dir: Path | None,
        seeds: list[int] | None = None,
    ) -> list[MaterializationResult]:
        del base_seed, splits, cache_dir
        assert seeds is not None and len(seeds) == len(directives_in)
        captured_per_call.append(list(seeds))
        return [
            MaterializationResult(
                media_kind="image",
                media_mime="image/png",
                media_bytes=_PNG_STUB + str(s).encode(),
                sample_rate=None,
                ground_truth={
                    "fields": {"invoice_number": f"INV-{s}", "grand_total": f"{1000 + idx}.00"},
                    "verifier_id": "document_fields.v1",
                },
                prompt=f"Audit invoice batch item seed {s}.",
                verifier_id="document_fields.v1",
                quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
                digest=f"sha256:{s:064x}",
                metadata={"seed": s},
            )
            for idx, s in enumerate(seeds)
        ]

    monkeypatch.setattr(mat_mod, "_materialize_many", _capture_many)
    for batch_idx in (0, 1):
        payload, is_err = mat_mod.materialize_batch_in_workspace(
            ws,
            design_name="gst_suite",
            modality="ocr_document",
            args={
                "base_seed": 42,
                "scenarios": [
                    {
                        "name": f"Invoice Batch {batch_idx} Item 0",
                        "scenario_key": f"inv_b{batch_idx}_0",
                        "brief": f"Unique invoice brief {batch_idx}-0.",
                        "prompt": f"Extract invoice fields for scenario b{batch_idx}-0.",
                        "use_case": "Extraction",
                        "split": "train" if batch_idx == 0 else "test",
                        "sub_goals": ["field:invoice_number"],
                        "materialization": {"type": "document", "spec": {"family": "invoice"}},
                    }
                ],
            },
        )
        assert is_err is False, payload
    assert len(captured_per_call) == 2
    assert captured_per_call[0][0] != captured_per_call[1][0]


def test_p0_5_decision_keys_never_merged_into_field_overrides() -> None:
    parsed = mat_mod._parse_scenario_request(
        "ap_erp",
        "ocr_document",
        {
            "name": "AP Discrepancy Invoice",
            "brief": "Checks PO mismatch.",
            "use_case": "AP",
            "split": "train",
            "scenario_facts": {
                "po_number": "PO-8821",
                "vendor_gstin": "29AABCU9603R1ZV",
                "expected_decision": "FLAG_HOLD",
                "flag_reason": "po_amount_mismatch",
                "approved_amount": 145000,
                "gstin_valid": True,
                "has_handwritten_override": False,
                "should_post": False,
            },
            "materialization": {
                "type": "document",
                "spec": {"family": "invoice"},
            },
        },
    )
    ov = parsed["directive"]["spec"].get("field_overrides") or {}
    assert ov["po_number"] == "PO-8821"
    assert ov["vendor_gstin"] == "29AABCU9603R1ZV"
    for forbidden in (
        "expected_decision",
        "flag_reason",
        "approved_amount",
        "gstin_valid",
        "has_handwritten_override",
        "should_post",
    ):
        assert forbidden not in ov
    # Full facts remain intact for world_bindings / private GT!
    assert parsed["scenario_facts"]["expected_decision"] == "FLAG_HOLD"


def test_p0_6_hybrid_world_preserves_tool_specs(tmp_path: Path) -> None:
    ws = tmp_path / "hybrid_ws"
    tool_specs = [
        {
            "name": "post_invoice",
            "description": "Post verified invoice to ERP.",
            "parameters": {"type": "object", "properties": {"po_number": {"type": "string"}}},
        }
    ]
    mat_mod.ensure_materialization_world(
        ws,
        "ap_hybrid",
        world_bindings={"tool_specs": tool_specs},
    )
    tools_disk = json.loads((ws / "tools.json").read_text(encoding="utf-8"))
    assert len(tools_disk) == 1
    assert tools_disk[0]["name"] == "post_invoice"
    manifest_disk = json.loads((ws / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest_disk["tool_specs"]) == 1
    assert manifest_disk["tool_specs"][0]["name"] == "post_invoice"

    # Re-running ensure_materialization_world without world_bindings MUST preserve existing tools.json!
    mat_mod.ensure_materialization_world(ws, "ap_hybrid")
    tools_after = json.loads((ws / "tools.json").read_text(encoding="utf-8"))
    assert len(tools_after) == 1 and tools_after[0]["name"] == "post_invoice"


def test_p0_2_p0_4_p0_7_alignment_gate_blocks_seal_and_verifies_oracle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "align_ws"
    # Scenario with a phantom sub-goal `field:igst_amount` (real GT key is `igst_total`)
    # and hidden required task prompt!
    bad_gt = {
        "fields": {"invoice_number": "INV-501", "igst_total": "180.00"},
        "tasks": [
            {
                "task_id": "t0",
                "prompt": "What is the revenue in Q1?",
                "reference": "100",
                "verifier_id": "numeric_answer.v1",
                "required": True,
            },
            {
                "task_id": "t1",
                "prompt": "What is the hidden Q2 margin?",
                "reference": "25",
                "verifier_id": "numeric_answer.v1",
                "required": True,
            },
        ],
        "verifier_id": "multimodal_vqa.v1",
    }
    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda directive, **kw: MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=_PNG_STUB,
            sample_rate=None,
            ground_truth=bad_gt,
            prompt="What is the revenue in Q1?",
            verifier_id="multimodal_vqa.v1",
            quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
            digest="sha256:" + "a" * 64,
            metadata={"domain": "charts"},
        ),
    )
    summary, is_err = mat_mod.materialize_scenario_in_workspace(
        ws,
        design_name="vqa_align",
        modality="multimodal_vqa",
        args={
            "name": "Hidden Task Chart",
            "scenario_key": "hidden_task_chart",
            "brief": "Chart with hidden second task.",
            "prompt": "What is the revenue in Q1?",
            "use_case": "Charts",
            "split": "train",
            "sub_goals": ["field:igst_amount"],
            "materialization": {"type": "visual", "spec": {"domain": "charts"}},
        },
    )
    assert is_err is False
    # alignment_report.json written alongside scenario.json (INV-2 safe!)
    report_path = ws / "scenarios" / "hidden_task_chart" / ALIGNMENT_REPORT_FILENAME
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["blocked"] is True
    assert "vqa.required_task_prompts" in report["blocking_check_ids"]
    assert "subgoal.resolution" in report["blocking_check_ids"]
    assert summary["alignment"]["blocked"] is True

    # Finalizing/sealing MUST refuse with design_alignment_failed!
    with pytest.raises(ReleaseError) as exc_info:
        mat_mod.finalize_materialized_workspace(ws, modality="multimodal_vqa")
    assert exc_info.value.code == "design_alignment_failed"
    assert "vqa.required_task_prompts" in exc_info.value.detail


def test_rc13_wordle_family_hint_blocked_on_train_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "wordle_ws"
    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda directive, **kw: MaterializationResult(
            media_kind="none",
            media_mime=None,
            media_bytes=None,
            sample_rate=None,
            ground_truth={"target_word": "watch", "max_guesses": 6, "hard_mode": True},
            prompt="Solve this adversarial _ATCH suffix Wordle puzzle in 6 guesses.",
            verifier_id="wordle_exact.v1",
            quality={"passed": True, "gate_results": []},
            digest="sha256:" + "b" * 64,
            metadata={"domain": "wordle"},
        ),
    )
    with pytest.raises(ValueError, match="RC-13 Wordle leak"):
        mat_mod.materialize_scenario_in_workspace(
            ws,
            design_name="wordle_suite",
            modality="procedural_sim",
            args={
                "name": "Wordle Train Leak",
                "scenario_key": "wordle_train_leak",
                "brief": "Adversarial hard mode puzzle.",
                "prompt": "Solve this adversarial _ATCH suffix Wordle puzzle in 6 guesses.",
                "use_case": "Wordle",
                "split": "train",
                "sub_goals": ["solved"],
                "materialization": {"type": "procedural_task", "spec": {"domain": "wordle"}},
            },
        )


def test_materialized_runner_single_task_bbox_grounding_array_not_sliced() -> None:
    scenario_doc = {
        "scenario_key": "ui_click_1",
        "verifier_id": "bbox_grounding.v1",
    }
    ground_truth = {
        "verifier_id": "bbox_grounding.v1",
        "tasks": [
            {
                "task_id": "ground_confirm",
                "verifier_id": "bbox_grounding.v1",
                "prompt": "Click 'Confirm Export'.",
                "target_bbox": [100, 200, 260, 244],
                "required": True,
            }
        ],
    }
    # Click point [x, y] inside bbox MUST pass (never sliced to 180!)
    grade_pt = grade_materialized_response(scenario_doc, ground_truth, answer="[180, 222]")
    assert grade_pt.graded is True
    assert grade_pt.passed is True
    assert grade_pt.score == pytest.approx(1.0)

    # Bounding box [x1, y1, x2, y2] MUST pass (never sliced to 100!)
    grade_box = grade_materialized_response(
        scenario_doc, ground_truth, answer="[100, 200, 260, 244]"
    )
    assert grade_box.graded is True
    assert grade_box.passed is True
    assert grade_box.score == pytest.approx(1.0)


def test_rc15_suite_json_provenance_records_alk_build_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    out = tmp_path / "sealed"
    design = open_design(
        ws,
        name="prov_env",
        requirements="Clean baseline invoice extraction.",
        modality="ocr_document",
    )
    save_design(
        ws,
        design.model_copy(
            update={
                "proposal": Proposal(
                    one_liner="Provenance test",
                    summary="Verify RC-15 alk_git_rev & alk_build_id in suite.json.",
                    modality="ocr_document",
                    use_cases=["Extraction"],
                ),
                "stage": "suite",
            }
        ),
    )

    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda directive, **kw: MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=_PNG_STUB,
            sample_rate=None,
            ground_truth={
                "fields": {"invoice_number": "INV-9001", "grand_total": "1500.00"},
                "verifier_id": "document_fields.v1",
            },
            prompt="Extract invoice_number and grand_total.",
            verifier_id="document_fields.v1",
            quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
            digest="sha256:" + "d" * 64,
            metadata={"domain": "invoice"},
        ),
    )
    mat_mod.configure_materialization_workspace(
        ws, design_name="prov_env", modality="ocr_document", args={"domain": "invoice"}
    )
    mat_mod.materialize_scenario_in_workspace(
        ws,
        design_name="prov_env",
        modality="ocr_document",
        args={
            "name": "Clean Invoice Provenance",
            "scenario_key": "clean_inv_prov",
            "brief": "Clean baseline invoice extraction.",
            "prompt": "Extract invoice_number and grand_total.",
            "use_case": "Extraction",
            "split": "train",
            "sub_goals": ["field:invoice_number"],
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        },
    )
    _env_rel, suite = seal_design(
        ws, out, postgres_dsn="postgresql://unused@localhost/unused"
    )
    prov_info = _current_alk_build_provenance()
    assert suite.provenance.alk_git_rev == prov_info["alk_git_rev"]
    assert suite.provenance.alk_build_id == prov_info["alk_build_id"]
    assert suite.provenance.alk_build_id is not None
    raw_suite_json = json.loads((out / "suite" / "suite.json").read_text(encoding="utf-8"))
    assert raw_suite_json["provenance"]["alk_build_id"] == suite.provenance.alk_build_id
    # Also confirm real oracle positive/negative proof gates were written into proofs.json!
    proofs = json.loads((out / "suite" / "proofs.json").read_text(encoding="utf-8"))
    sc_proof = proofs["scenarios"]["clean_inv_prov"]
    assert sc_proof["holds"] is True
    assert sc_proof["solvable"] is True
    assert sc_proof["not_vacuous"] is True
    assert sc_proof["gates"]["oracle_positive_control"] is True
    assert sc_proof["gates"]["oracle_negative_control"] is True
    assert sc_proof["gates"]["alignment_passed"] is True
