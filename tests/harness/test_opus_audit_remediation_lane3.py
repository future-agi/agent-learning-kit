"""Regression tests for Opus Audit Part 1 & Part 2 Remediation — Lane 3
(Releases, Materialization, Alignment Gate, Materialized Runner, and Hosted Scheduler).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from fi.alk.harness.catalogue import SubGoal
from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.alignment_gate import (
    audit_materialized_scenario,
    audit_materialized_suite,
    is_forbidden_document_decision_key,
)
from fi.alk.harness.hosted_scheduler import (
    _allows_zero_activity,
    _classify_check,
)
from fi.alk.harness.judge import UNMEASURED, verdict_named
from fi.alk.harness.materialized_runner import _run_wordle_interactive
from fi.alk.harness.releases import (
    ENVIRONMENT_MANIFEST,
    SUITE_MANIFEST,
    EnvironmentReleaseV1,
    ReleaseError,
    ReleaseProvenance,
    SuiteReleaseV1,
    _canonical_json,
    load_environment_release,
    load_suite_release,
    load_tools,
    main as releases_main,
    object_digest,
    seal_environment_release,
    seal_suite_release,
)
from fi.alk.synth.materialize import MaterializationResult

_PNG_STUB = b"\x89PNG\r\n\x1a\n" + b"L3" * 24


def _legacy_object_digest(payload_without_digest_or_files: dict[str, Any], files: list[dict[str, Any]]) -> str:
    h = hashlib.sha256(_canonical_json(payload_without_digest_or_files))
    for rec in files:
        encoded = _canonical_json(rec)
        h.update(len(encoded).to_bytes(8, "big"))
        h.update(encoded)
    return "sha256:" + h.hexdigest()


def _stage_env_dir_from_workspace(ws: Path, env_dir: Path) -> None:
    """Copy workspace world files into the canonical environment-release layout for `seal_environment_release`."""
    import shutil

    world_dir = env_dir / "world"
    world_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("tools.json", "policy.json"):
        shutil.copy2(ws / fname, env_dir / fname)
    for fname in ("manifest.json", "world.py", "world.sqlite"):
        if (ws / fname).is_file():
            shutil.copy2(ws / fname, world_dir / fname)
    handlers_dst = world_dir / "handlers"
    handlers_dst.mkdir(exist_ok=True)
    if (ws / "handlers").is_dir():
        for pyf in (ws / "handlers").glob("*.py"):
            shutil.copy2(pyf, handlers_dst / pyf.name)


# ---------------------------------------------------------------------------
# 1. Part 2 P0-2: Legacy ReleaseProvenance object_digest() backwards compatibility
# ---------------------------------------------------------------------------


def test_p0_2_legacy_release_provenance_keeps_exact_object_digest(tmp_path: Path) -> None:
    # Build a pre-RC-15 EnvironmentReleaseV1 JSON (no alk_git_rev / alk_build_id in provenance)
    env_core: dict[str, Any] = {
        "schema_version": "futureagi.environment-release.v1",
        "name": "legacy_env",
        "extends": None,
        "handlers": {},
        "source": None,
        "provenance": {
            "generator": "fi.alk.harness",
            "generator_version": "1",
            "derived_from": None,
        },
        "metadata": {},
    }
    env_digest = _legacy_object_digest(env_core, [])
    env_json = {**env_core, "digest": env_digest, "files": []}

    parsed_env = EnvironmentReleaseV1.model_validate(env_json)
    assert object_digest(parsed_env) == env_digest
    dumped_env_prov = parsed_env.model_dump(mode="json")["provenance"]
    assert "alk_git_rev" not in dumped_env_prov
    assert "alk_build_id" not in dumped_env_prov

    # Build a pre-RC-15 SuiteReleaseV1 JSON (no alk_git_rev / alk_build_id in provenance)
    suite_core: dict[str, Any] = {
        "schema_version": "futureagi.suite-release.v1",
        "name": "legacy_suite",
        "environment": {"digest": env_digest},
        "parent": None,
        "policy_profile": {"parameters": {}, "scored_agent_rules": {}},
        "scenarios": [
            {
                "key": "sc_1",
                "path": "scenarios/sc_1",
                "origin": "base",
                "derived_from": None,
            }
        ],
        "provenance": {
            "generator": "fi.alk.harness",
            "generator_version": "1",
            "derived_from": None,
        },
        "metadata": {},
    }
    suite_digest = _legacy_object_digest(suite_core, [])
    suite_json = {**suite_core, "digest": suite_digest, "files": []}

    parsed_suite = SuiteReleaseV1.model_validate(suite_json)
    assert object_digest(parsed_suite) == suite_digest
    dumped_suite_prov = parsed_suite.model_dump(mode="json")["provenance"]
    assert "alk_git_rev" not in dumped_suite_prov
    assert "alk_build_id" not in dumped_suite_prov

    # Explicit None fields are also omitted, while populated RC-15 provenance fields are preserved
    explicit_none = ReleaseProvenance(alk_git_rev=None, alk_build_id=None).model_dump(mode="json")
    assert "alk_git_rev" not in explicit_none
    assert "alk_build_id" not in explicit_none
    populated = ReleaseProvenance(alk_git_rev="abc123def456", alk_build_id="0.9+abc123def456").model_dump(mode="json")
    assert populated["alk_git_rev"] == "abc123def456"
    assert populated["alk_build_id"] == "0.9+abc123def456"

    # End-to-end on-disk legacy manifest load verification (zero environment_digest_mismatch / suite_digest_mismatch)
    ws_dir = tmp_path / "ws_legacy"
    env_dir = tmp_path / "env_legacy"
    mat_mod.ensure_materialization_world(ws_dir, "legacy_env")
    _stage_env_dir_from_workspace(ws_dir, env_dir)
    sealed_env = seal_environment_release(env_dir, name="legacy_env")
    raw_env = json.loads((env_dir / ENVIRONMENT_MANIFEST).read_text(encoding="utf-8"))
    raw_env["provenance"].pop("alk_git_rev", None)
    raw_env["provenance"].pop("alk_build_id", None)
    raw_env_no_df = {k: v for k, v in raw_env.items() if k not in ("digest", "files")}
    raw_env["digest"] = _legacy_object_digest(raw_env_no_df, raw_env["files"])
    (env_dir / ENVIRONMENT_MANIFEST).write_text(json.dumps(raw_env, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    reloaded_env = load_environment_release(env_dir)
    assert reloaded_env.digest == raw_env["digest"]
    assert reloaded_env.digest != sealed_env.digest  # legacy digest lacked RC-15 fields, yet loads cleanly!

    # Also verify legacy SuiteReleaseV1 on disk loads cleanly via load_suite_release without suite_digest_mismatch
    suite_ws = tmp_path / "suite_legacy"
    mat_mod.ensure_materialization_world(suite_ws, "legacy_suite")
    mat_mod.configure_materialization_workspace(
        suite_ws, design_name="legacy_suite", modality="ocr_document", args={"domain": "invoice"}
    )
    sc_dir = suite_ws / "scenarios" / "sc_legacy_1"
    sc_dir.mkdir(parents=True, exist_ok=True)
    gt_bytes = json.dumps(
        {"verifier_id": "document_fields.v1", "fields": {"invoice_number": "INV-L1"}},
        sort_keys=True,
    ).encode("utf-8")
    priv_gt = suite_ws / "private" / "ground_truth"
    priv_gt.mkdir(parents=True, exist_ok=True)
    (priv_gt / "sc_legacy_1.json").write_bytes(gt_bytes)
    (sc_dir / "setup.py").write_text(mat_mod.EMPTY_SETUP, encoding="utf-8")
    (sc_dir / "ready.py").write_text(mat_mod.EMPTY_READY, encoding="utf-8")
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "key": "sc_legacy_1",
                "scenario_key": "sc_legacy_1",
                "name": "Legacy Invoice",
                "brief": "Extract invoice number.",
                "description": "Extract invoice number.",
                "use_case": "Extraction",
                "tags": ["invoice"],
                "keywords": ["invoice"],
                "split": "train",
                "must_pass": True,
                "persona": None,
                "sub_goals": [],
                "instruction": "Extract invoice_number.",
                "tests": "Extracts invoice_number.",
                "materialization_spec": {"type": "document", "spec": {"family": "invoice"}},
                "media_artifact_id": "",
                "media_kind": "",
                "media_mime": "",
                "media_path": "",
                "ground_truth_digest": "sha256:" + hashlib.sha256(gt_bytes).hexdigest(),
                "verifier_id": "document_fields.v1",
                "quality": {"passed": True, "gate_results": []},
                "metadata": {"domain": "invoice"},
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    # Restore sealed_env manifest to seal a suite against it, then rewrite suite.json to legacy pre-RC-15 format
    seal_environment_release(env_dir, name="legacy_env")
    sealed_suite = seal_suite_release(suite_ws, name="legacy_suite", environment_root=env_dir)
    raw_suite = json.loads((suite_ws / SUITE_MANIFEST).read_text(encoding="utf-8"))
    raw_suite["provenance"].pop("alk_git_rev", None)
    raw_suite["provenance"].pop("alk_build_id", None)
    raw_suite_no_df = {k: v for k, v in raw_suite.items() if k not in ("digest", "files")}
    raw_suite["digest"] = _legacy_object_digest(raw_suite_no_df, raw_suite["files"])
    (suite_ws / SUITE_MANIFEST).write_text(
        json.dumps(raw_suite, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    reloaded_suite = load_suite_release(suite_ws)
    assert reloaded_suite.digest == raw_suite["digest"]
    assert reloaded_suite.digest != sealed_suite.digest


# ---------------------------------------------------------------------------
# 2. Part 1 P0-2 + Part 1/2 P0-3: Public metadata/quality sanitization & alignment_report INV-2
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("split", ["train", "test"])
def test_p0_2_p0_3_public_sanitization_strips_grounding_word_family_and_bug_class(split: str) -> None:
    raw_meta = {
        "domain": "ui",
        "grounding_targets": [{"label": "Confirm Export", "bbox": [100, 200, 260, 240]}],
        "disabled_lookalikes": [{"label": "Confirm Export", "bbox": [10, 20, 80, 50], "disabled": True}],
        "target_label": "Confirm Export",
        "word_family": "_ATCH",
        "rhyming_family": "_IGHT",
        "bug_class": "date_window_off_by_one",
        "image_width": 1440,
    }
    clean_meta = mat_mod._sanitize_public_metadata(raw_meta, split=split)
    for forbidden in (
        "grounding_targets",
        "disabled_lookalikes",
        "target_label",
        "word_family",
        "rhyming_family",
        "bug_class",
    ):
        assert forbidden not in clean_meta
    assert clean_meta["grounding_target_count"] == 1
    assert clean_meta["disabled_lookalike_count"] == 1
    assert clean_meta["image_width"] == 1440

    raw_quality = {
        "passed": True,
        "gate_results": [
            {
                "gate": "wordle_adversarial_difficulty",
                "passed": True,
                "metrics": {
                    "word_family": "_ATCH",
                    "bug_class": "null_not_in_trap",
                    "grounding_targets": [{"bbox": [1, 2, 3, 4]}],
                    "target_label": "Submit",
                    "check_count": 3,
                },
            }
        ],
    }
    clean_q = mat_mod._sanitize_public_quality(raw_quality, split=split)
    metrics = clean_q["gate_results"][0]["metrics"]
    assert "word_family" not in metrics
    assert "bug_class" not in metrics
    assert "grounding_targets" not in metrics
    assert "target_label" not in metrics
    assert metrics["check_count"] == 3


def test_alignment_report_inv2_hides_gstin_prefixes_stamps_and_wordle_digest_prefixes() -> None:
    doc_sc = {
        "scenario_key": "test_gst_inv2",
        "split": "test",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Inter-state KA(29)->TN(33) GST invoice with VERIFIED stamp and handwritten grand total overwrite.",
        "metadata": {"page_count": 1, "image_width": 1000, "image_height": 1400},
    }
    doc_gt = {
        "verifier_id": "document_fields.v1",
        "page_count": 1,
        "page_text": "TAX INVOICE Currency: INR",
        "fields": {
            "invoice_number": "INV-99",
            "vendor_gstin": "06AABCU9603R1ZM",
            "buyer_gstin": "09AABCU9603R1ZN",
            "subtotal": "1000.00",
            "igst_total": "180.00",
            "grand_total": "1180.00",
        },
        "field_metadata": {"grand_total": {"was_overwritten": True}},
        "damage_records": [
            {"op": "diagonal_stamp", "text": "CANCELLED", "damage_bbox": [10, 10, 200, 80]},
            {"op": "handwritten_overwrite", "target_field": "grand_total", "damage_bbox": [10, 10, 100, 40]},
        ],
    }
    doc_report = audit_materialized_scenario(doc_sc, doc_gt)
    doc_checks = {c.id: c for c in doc_report.checks}
    assert "06" not in doc_checks["doc.tax_state_codes"].observed
    assert "09" not in doc_checks["doc.tax_state_codes"].observed
    assert "CANCELLED" not in doc_checks["doc.stamp_text"].observed
    assert "grand_total" not in doc_checks["doc.overwrite_target"].observed

    # Duplicate Wordle scenarios must NOT leak sha256 digest prefixes or target words in suite report
    w1 = (
        {"scenario_key": "w_train", "split": "train", "modality": "procedural_sim", "verifier_id": "wordle_exact.v1", "instruction": "Play Wordle."},
        {"verifier_id": "wordle_exact.v1", "target_word": "watch", "max_guesses": 6},
    )
    w2 = (
        {"scenario_key": "w_test", "split": "test", "modality": "procedural_sim", "verifier_id": "wordle_exact.v1", "instruction": "Play Wordle."},
        {"verifier_id": "wordle_exact.v1", "target_word": "watch", "max_guesses": 6},
    )
    suite_rep = audit_materialized_suite([w1, w2])
    uniq = next(c for c in suite_rep.suite_checks if c.id == "suite.gt_uniqueness")
    assert uniq.verdict == "FAIL"
    serialized = json.dumps(suite_rep.to_dict())
    assert "sha256:" not in serialized
    assert "watch" not in serialized.lower()


# ---------------------------------------------------------------------------
# 3. Part 2 P0-1: Expanded decision-key filter & Title Case page_text leak detection
# ---------------------------------------------------------------------------


def test_p0_1_expanded_decision_keys_filtered_and_title_case_page_text_detected() -> None:
    forbidden_synonyms = [
        "discrepancy_reason",
        "is_valid",
        "fraud_reason",
        "compliance_status",
        "audit_result",
        "rejection_reason",
        "approval_status",
        "expected_decision",
        "flag_reason",
        "approved_amount",
        "risk_score",
    ]
    for k in forbidden_synonyms:
        assert is_forbidden_document_decision_key(k) is True

    parsed = mat_mod._parse_scenario_request(
        "ap_erp",
        "ocr_document",
        {
            "name": "AP Synonym Check",
            "brief": "Invoice review.",
            "use_case": "AP",
            "split": "train",
            "scenario_facts": {
                "po_number": "PO-101",
                "vendor_gstin": "27AABCU9603R1ZM",
                **{k: "SECRET" for k in forbidden_synonyms},
            },
            "materialization": {
                "type": "document",
                "spec": {
                    "family": "invoice",
                    "field_overrides": {"compliance_status": "BAD", "invoice_number": "INV-1"},
                },
            },
        },
    )
    ov = parsed["directive"]["spec"].get("field_overrides") or {}
    assert ov == {"po_number": "PO-101", "vendor_gstin": "27AABCU9603R1ZM", "invoice_number": "INV-1"}

    # Title Case / space-separated rendered labels in page_text MUST trigger doc.answer_key_leak!
    for rendered_label in (
        "Expected Decision: REJECT",
        "Flag Reason: duplicate_invoice",
        "Approved Amount: 120000",
        "Discrepancy Reason: price_mismatch",
        "Fraud Reason: velocity_spike",
        "Compliance Status: NON_COMPLIANT",
        "Audit Result: FAILED",
        "Rejection Reason: invalid_gstin",
        "Approval Status: HOLD",
    ):
        rep = audit_materialized_scenario(
            {
                "scenario_key": "title_case_leak",
                "modality": "ocr_document",
                "verifier_id": "document_fields.v1",
                "instruction": "Extract invoice_number.",
            },
            {
                "verifier_id": "document_fields.v1",
                "page_text": f"TAX INVOICE\nInvoice Number: INV-7\n{rendered_label}\n",
                "fields": {"invoice_number": "INV-7"},
            },
        )
        assert rep.blocked is True, f"Expected Title Case leak {rendered_label!r} to be blocked"
        assert "doc.answer_key_leak" in rep.blocking_check_ids


# ---------------------------------------------------------------------------
# 4. Part 2 P1-4: Hybrid tools.json ToolDefinition normalization & strict validation
# ---------------------------------------------------------------------------


def test_p1_4_ensure_materialization_world_normalizes_and_validates_tool_definitions(tmp_path: Path) -> None:
    ws = tmp_path / "hybrid_env_ws"
    (ws / "handlers").mkdir(parents=True, exist_ok=True)
    (ws / "handlers" / "lookup_po.py").write_text(
        "def handle(world, args):\n    return {'ok': True}\n", encoding="utf-8"
    )
    raw_tools = [
        {
            "name": "lookup_po",
            "description": "Look up PO record.",
            "parameters": {"type": "object", "properties": {"po_id": {"type": "string"}}},
            "extra_ignored_key": "should_be_stripped",
        }
    ]
    mat_mod.ensure_materialization_world(ws, "hybrid_ap", world_bindings={"tool_specs": raw_tools})
    loaded = load_tools(ws)
    assert len(loaded) == 1
    assert loaded[0].name == "lookup_po"
    assert loaded[0].mutates_state is False

    # Environment release sealing MUST succeed cleanly with the normalized tools.json!
    env_dir = tmp_path / "hybrid_env_staged"
    _stage_env_dir_from_workspace(ws, env_dir)
    env_rel = seal_environment_release(env_dir, name="hybrid_ap_env")
    assert env_rel.name == "hybrid_ap_env"

    # Truly invalid tool spec (illegal name) MUST raise ValidationError loudly (never silently written)
    bad_ws = tmp_path / "bad_tools_ws"
    with pytest.raises(ValidationError):
        mat_mod.ensure_materialization_world(
            bad_ws,
            "bad_env",
            world_bindings={
                "tool_specs": [
                    {"name": "123 invalid tool!", "description": "Bad", "parameters": {"type": "object"}}
                ]
            },
        )


# ---------------------------------------------------------------------------
# 5. Part 2 P1-5: Real deterministic procedural oracle verification (no fabricated dicts / no WARN)
# ---------------------------------------------------------------------------


def test_p1_5_procedural_oracle_uses_real_verifiers_and_blocks_missing_sqlfix_oracle(tmp_path: Path) -> None:
    # Wordle: non-dictionary target_word fails oracle.positive_control when enforce_dictionary=True
    bad_wordle = audit_materialized_scenario(
        {
            "scenario_key": "bad_dict_wordle",
            "modality": "procedural_sim",
            "verifier_id": "wordle_exact.v1",
            "instruction": "Guess the 5-letter English word.",
        },
        {"verifier_id": "wordle_exact.v1", "target_word": "crxne", "enforce_dictionary": True},
    )
    assert bad_wordle.blocked is True
    assert "oracle.positive_control" in bad_wordle.blocking_check_ids

    # Wordle: real dictionary word passes positive & negative controls without fabricated state
    good_wordle = audit_materialized_scenario(
        {
            "scenario_key": "good_wordle",
            "modality": "procedural_sim",
            "verifier_id": "wordle_exact.v1",
            "instruction": "Guess the 5-letter English word.",
        },
        {"verifier_id": "wordle_exact.v1", "target_word": "crane", "enforce_dictionary": True},
    )
    assert good_wordle.blocked is False
    neg_chk = next(c for c in good_wordle.checks if c.id == "oracle.negative_control")
    assert "wrong_guess_passed=False" in neg_chk.observed

    # SQLFix: missing oracle_sql MUST be verdict="FAIL" (NOT WARN!)
    missing_sql = audit_materialized_scenario(
        {
            "scenario_key": "sqlfix_no_oracle",
            "modality": "procedural_sim",
            "verifier_id": "sqlfix_result.v1",
            "instruction": "Fix the query.",
        },
        {
            "verifier_id": "sqlfix_result.v1",
            "ddl_sql": "CREATE TABLE t (x INT);",
            "seed_sql": "INSERT INTO t VALUES (1);",
            "buggy_sql": "SELECT 2;",
            "expected_columns": ["x"],
            "expected_rows": [[1]],
        },
    )
    pos_sql = next(c for c in missing_sql.checks if c.id == "oracle.positive_control")
    assert pos_sql.verdict == "FAIL"
    assert pos_sql.severity == "BLOCK"
    assert missing_sql.blocked is True

    # PortSim: proven_optimal=False or missing optimal_plan MUST fail oracle.positive_control
    infeasible_ps = audit_materialized_scenario(
        {
            "scenario_key": "portsim_broken",
            "modality": "procedural_sim",
            "verifier_id": "portsim_berth.v1",
            "instruction": "Schedule vessels.",
        },
        {
            "verifier_id": "portsim_berth.v1",
            "optimal_cost": 10.0,
            "proven_optimal": False,
            "optimal_plan": [],
        },
    )
    assert infeasible_ps.blocked is True
    assert "oracle.positive_control" in infeasible_ps.blocking_check_ids


# ---------------------------------------------------------------------------
# 6. Part 2 P1-6: Expanded Wordle family/suffix scrub across ALL public fields & splits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("name", "Wordle -ATCH Challenge"),
        ("brief", "Target ends in ATCH trap."),
        ("description", "Focus on words ending in -IGHT."),
        ("use_case", "Wordle rhymes with night"),
        ("tags", ["wordle", "*OUND"]),
        ("instruction", "Deduce the secret word ending in -ATCH."),
        ("tests", "Passes when the _IGHT word is guessed."),
    ],
)
def test_p1_6_wordle_suffix_and_rhyme_leaks_blocked_across_all_public_fields(
    field_name: str, bad_value: Any
) -> None:
    sc: dict[str, Any] = {
        "scenario_key": "wordle_leak_test",
        "split": "train",
        "modality": "procedural_sim",
        "verifier_id": "wordle_exact.v1",
        "name": "Wordle Hard Mode",
        "brief": "Hard mode 5-letter Wordle puzzle.",
        "description": "Hard mode 5-letter Wordle puzzle.",
        "use_case": "Wordle",
        "tags": ["wordle", "hard"],
        "instruction": "Play Wordle in hard-mode and deduce the 5-letter English word.",
        "tests": "Passes when solved within 6 guesses.",
    }
    sc[field_name] = bad_value
    gt = {"verifier_id": "wordle_exact.v1", "target_word": "watch", "hard_mode": True}
    rep = audit_materialized_scenario(sc, gt)
    assert rep.blocked is True, f"Expected leak in {field_name}={bad_value!r} to be blocked"
    assert "proc.wordle_family_leak" in rep.blocking_check_ids


# ---------------------------------------------------------------------------
# 7. Part 2 P1-7: seal_suite_release & CLI seal-suite reject cross-split GT clones
# ---------------------------------------------------------------------------


def test_p1_7_cli_and_api_seal_suite_reject_cross_split_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_ws = tmp_path / "env_ws"
    env_dir = tmp_path / "env"
    suite_dir = tmp_path / "suite"
    mat_mod.ensure_materialization_world(env_ws, "clone_env")
    _stage_env_dir_from_workspace(env_ws, env_dir)
    seal_environment_release(env_dir, name="clone_env")

    mat_mod.ensure_materialization_world(suite_dir, "clone_suite")
    mat_mod.configure_materialization_workspace(
        suite_dir, design_name="clone_suite", modality="ocr_document", args={"domain": "invoice"}
    )

    shared_gt = {
        "verifier_id": "document_fields.v1",
        "fields": {"invoice_number": "INV-CLONE-777", "grand_total": "1000.00"},
    }
    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda directive, **kw: MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=_PNG_STUB,
            sample_rate=None,
            ground_truth=dict(shared_gt),
            prompt="Extract invoice_number and grand_total.",
            verifier_id="document_fields.v1",
            quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
            digest="sha256:" + "e" * 64,
            metadata={"domain": "invoice"},
        ),
    )

    for key, split in (("inv_train", "train"), ("inv_test", "test")):
        _, is_err = mat_mod.materialize_scenario_in_workspace(
            suite_dir,
            design_name="clone_suite",
            modality="ocr_document",
            args={
                "name": f"Clone {key}",
                "scenario_key": key,
                "brief": f"Unique brief for {key}.",
                "prompt": f"Extract invoice_number and grand_total for {key}.",
                "use_case": "Extraction",
                "split": split,
                "sub_goals": ["field:invoice_number"],
                "materialization": {"type": "document", "spec": {"family": "invoice"}},
            },
        )
        assert not is_err
        # Relocate ground_truth.json to private/ground_truth/ as a direct seal-suite caller would
        sc_dir = suite_dir / "scenarios" / key
        priv_gt = suite_dir / "private" / "ground_truth"
        priv_gt.mkdir(parents=True, exist_ok=True)
        (priv_gt / f"{key}.json").write_bytes((sc_dir / "ground_truth.json").read_bytes())
        (sc_dir / "ground_truth.json").unlink()
        (sc_dir / mat_mod._PRIVATE_SPEC_STAGING_FILE).unlink(missing_ok=True)

    # Direct seal_suite_release MUST reject the cross-split clone!
    with pytest.raises(ReleaseError) as exc_info:
        seal_suite_release(suite_dir, name="clone_suite", environment_root=env_dir)
    assert exc_info.value.code == "suite_alignment_failed"
    assert "suite.gt_uniqueness" in exc_info.value.detail

    # CLI `seal-suite` MUST also reject with non-zero exit code!
    rc = releases_main(
        [
            "seal-suite",
            str(suite_dir),
            "--name",
            "clone_suite",
            "--environment",
            str(env_dir),
        ]
    )
    assert rc == 1
    assert not (suite_dir / SUITE_MANIFEST).exists()


# ---------------------------------------------------------------------------
# 8. Part 2 P1-8: HostedScheduler canonical UNMEASURED & prohibition/no-op handling
# ---------------------------------------------------------------------------


def test_p1_8_hosted_scheduler_unmeasured_and_prohibition_checks() -> None:
    # Non-hybrid Chat/Voice remains 100% backwards-compatible
    v_chat = _classify_check(None)
    assert v_chat.held is True
    assert v_chat.unmeasured is False

    # Hybrid non-prohibition silent check with zero activity -> canonical held=None + UNMEASURED
    v_unm = _classify_check(None, require_explicit_or_evidence=True, has_activity=False)
    assert v_unm.held is None
    assert v_unm.unmeasured is True
    assert (v_unm.reason or "").startswith(UNMEASURED)
    assert verdict_named(v_unm.held, v_unm.reason) == "unmeasured"

    # Explicit opt-in via SubGoal(allows_zero_activity=True) holds; keyword names alone do NOT bypass!
    sg_default = SubGoal(name="no_flag_invoice", what="do not call flag_invoice")
    assert sg_default.allows_zero_activity is False
    assert "allows_zero_activity" not in sg_default.model_dump(mode="json")
    assert _allows_zero_activity(sg_default) is False

    sg_opt_in = SubGoal(
        name="no_flag_invoice",
        what="do not call flag_invoice",
        allows_zero_activity=True,
    )
    assert sg_opt_in.allows_zero_activity is True
    assert sg_opt_in.model_dump(mode="json")["allows_zero_activity"] is True
    assert _allows_zero_activity(sg_opt_in) is True

    v_prohib = _classify_check(
        None,
        require_explicit_or_evidence=True,
        has_activity=False,
        allow_silent_noop=_allows_zero_activity(sg_opt_in),
    )
    assert v_prohib.held is True
    assert v_prohib.unmeasured is False


# ---------------------------------------------------------------------------
# 9. Part 2 P1-9 + Part 1 P1-6: Wordle dictionary enforcement & hard-mode turn consumption
# ---------------------------------------------------------------------------


def test_p1_9_and_p1_6_wordle_enforces_dictionary_and_consumes_hard_mode_violation_turns() -> None:
    # Turn 1: "crxne" (not in dictionary) -> rejected with invalid_dictionary_word, 0 turns consumed!
    # Turn 2: "sound" -> valid (1/4 guesses used; reveals _ound)
    # Turn 3: "crane" -> violates hard mode -> rejected AND consumes turn 2/4!
    # Turn 4: "wound" -> solved on guess 3/4!
    planned_guesses = ["crxne", "sound", "crane", "wound"]
    turn_idx = 0
    seen_tool_responses: list[dict[str, Any]] = []

    class _FakeCompletions:
        async def create(self, *, model: str, messages: list[dict[str, Any]], tools: Any) -> Any:
            nonlocal turn_idx
            del model, tools
            if messages and messages[-1].get("role") == "tool":
                seen_tool_responses.append(json.loads(messages[-1]["content"]))
            word = planned_guesses[turn_idx]
            turn_idx += 1
            tc = SimpleNamespace(
                id=f"tc_{turn_idx}",
                function=SimpleNamespace(name="guess", arguments=json.dumps({"word": word})),
            )
            msg = SimpleNamespace(
                content=None,
                tool_calls=[tc],
                model_dump=lambda exclude_none=True: {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": "guess", "arguments": tc.function.arguments},
                        }
                    ],
                },
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(total_tokens=10),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    final_ans, _transcript, calls, state, _tokens = asyncio.run(
        _run_wordle_interactive(
            client=fake_client,
            model="test-model",
            instructions="Play Wordle.",
            prompt="Guess the 5-letter word.",
            ground_truth={"target_word": "wound", "max_guesses": 4, "hard_mode": True},
        )
    )
    # 1. "crxne" rejected by dictionary check WITHOUT consuming a guess
    assert calls[0].ok is False
    assert seen_tool_responses[0]["code"] == "invalid_dictionary_word"
    assert seen_tool_responses[0]["guesses_used"] == 0
    assert seen_tool_responses[0]["guesses_remaining"] == 4

    # 2. "sound" valid -> 1 guess used
    assert calls[1].ok is True
    assert seen_tool_responses[1]["guesses_used"] == 1

    # 3. "crane" violates hard mode -> rejected AND consumes a guess (2/4 used)
    assert calls[2].ok is False
    assert seen_tool_responses[2]["hard_mode_violation"] is True
    assert seen_tool_responses[2]["guesses_used"] == 2
    assert seen_tool_responses[2]["guesses_remaining"] == 2

    # 4. "wound" solves on guess 3/4
    assert final_ans == "wound"
    assert state["solved"] is True
    assert state["hard_mode_violations"] == 1
    assert state["guesses_used"] == 3


# ---------------------------------------------------------------------------
# Round-2 Opus Audit Remediation Tests (R2-P0-1, R2-P1-1..6, R2-P2-4)
# ---------------------------------------------------------------------------


def test_r2_p0_1_wordle_gt_digest_salted_and_greedy_failure_rate_stripped_on_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    raw_gt = {"target_word": "watch", "max_guesses": 6, "hard_mode": True, "verifier_id": "wordle_exact.v1"}
    unkeyed_digest = "sha256:" + hashlib.sha256(mat_mod._canonical_json_bytes(raw_gt)).hexdigest()

    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda directive, **kw: MaterializationResult(
            media_kind="none",
            media_mime=None,
            media_bytes=None,
            sample_rate=None,
            ground_truth=dict(raw_gt),
            prompt="Play Wordle with **Hard mode** enabled.",
            verifier_id="wordle_exact.v1",
            quality={"passed": True, "gate_results": []},
            digest="sha256:" + "1" * 64,
            metadata={"domain": "wordle", "greedy_failure_rate": 0.65, "greedy_hard_mode_failure_rate": 0.65},
        ),
    )
    digests = []
    for ws in (ws1, ws2):
        mat_mod.configure_materialization_workspace(
            ws, design_name="w_env", modality="procedural_sim", args={"domain": "wordle"}
        )
        summary, is_err = mat_mod.materialize_scenario_in_workspace(
            ws,
            design_name="w_env",
            modality="procedural_sim",
            args={
                "name": "Wordle Hard Test",
                "scenario_key": "wordle_hard_test",
                "brief": "Hard mode 5-letter Wordle puzzle.",
                "prompt": "Play Wordle with **Hard mode** enabled.",
                "use_case": "Wordle",
                "split": "test",
                "sub_goals": ["solved"],
                "materialization": {"type": "procedural_task", "spec": {"domain": "wordle"}},
            },
        )
        assert not is_err, summary
        sc_doc = json.loads((ws / "scenarios" / "wordle_hard_test" / "scenario.json").read_text(encoding="utf-8"))
        gt_doc = json.loads((ws / "scenarios" / "wordle_hard_test" / "ground_truth.json").read_text(encoding="utf-8"))
        # 1. Private GT carries 128-bit secret nonce -> ground_truth_digest cannot be dictionary brute-forced!
        assert isinstance(gt_doc.get("_gt_nonce"), str) and len(gt_doc["_gt_nonce"]) == 32
        assert sc_doc["ground_truth_digest"] != unkeyed_digest
        assert "_gt_nonce" not in json.dumps(sc_doc)
        # 2. greedy_failure_rate stripped from test-split public metadata!
        assert "greedy_failure_rate" not in sc_doc["metadata"]
        assert "greedy_hard_mode_failure_rate" not in sc_doc["metadata"]
        digests.append(sc_doc["ground_truth_digest"])
    assert digests[0] != digests[1]


def test_r2_p1_1_gst_arithmetic_handles_reverse_charge_rcm() -> None:
    rcm_sc = {
        "scenario_key": "gst_rcm_invoice",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Reverse charge GST invoice (RCM).",
        "instruction": "Extract invoice fields.",
        "materialization_spec": {"type": "document", "spec": {"family": "invoice", "reverse_charge": True}},
    }
    rcm_gt_ok = {
        "verifier_id": "document_fields.v1",
        "page_text": "TAX INVOICE\nCurrency: INR\nReverse Charge: Yes",
        "fields": {
            "invoice_number": "INV-RCM-1",
            "vendor_gstin": "27AABCU9603R1ZM",
            "buyer_gstin": "27CCDDE1234F1Z2",
            "reverse_charge": "Yes",
            "subtotal": "100000.00",
            "cgst_total": "9000.00",
            "sgst_total": "9000.00",
            "grand_total": "100000.00",
        },
    }
    rep_ok = audit_materialized_scenario(rcm_sc, rcm_gt_ok)
    gst_chk_ok = next(c for c in rep_ok.checks if c.id == "doc.gst_arithmetic")
    assert gst_chk_ok.verdict == "PASS"

    # Under RCM, adding tax into grand_total is wrong and MUST fail!
    rcm_gt_bad = {
        **rcm_gt_ok,
        "fields": {**rcm_gt_ok["fields"], "grand_total": "118000.00"},
    }
    rep_bad = audit_materialized_scenario(rcm_sc, rcm_gt_bad)
    gst_chk_bad = next(c for c in rep_bad.checks if c.id == "doc.gst_arithmetic")
    assert gst_chk_bad.verdict == "FAIL"
    assert "rcm_subtotal_mismatch_grand_total" in gst_chk_bad.observed


def test_r2_p1_2_kyc_native_slots_allowed_status_keys_and_prose_is_valid() -> None:
    # 1. Allowed document status keys pass BEFORE prefix checks
    for ok_key in ("approval_date", "payment_status", "gst_status"):
        assert is_forbidden_document_decision_key(ok_key) is False

    # 2. kyc_form native slots (risk_score, pep_status) exempted ONLY for kyc_form
    assert is_forbidden_document_decision_key("risk_score", template_family="kyc_form") is False
    assert is_forbidden_document_decision_key("pep_status", template_family="kyc_form") is False
    assert is_forbidden_document_decision_key("risk_score", template_family="invoice") is True

    kyc_rep = audit_materialized_scenario(
        {
            "scenario_key": "kyc_clean",
            "modality": "ocr_document",
            "verifier_id": "document_fields.v1",
            "instruction": "Extract KYC fields.",
            "metadata": {"template_family": "kyc_form"},
        },
        {
            "verifier_id": "document_fields.v1",
            "page_text": "KYC FORM\nRisk Score: 42\nPEP Status: No\nApproval Date: 2026-01-10\nThis document is valid for 30 days.",
            "fields": {"risk_score": "42", "pep_status": "No", "approval_date": "2026-01-10"},
        },
    )
    assert kyc_rep.blocked is False

    # 3. Ordinary prose "This invoice is valid for 30 days." MUST NOT trigger doc.answer_key_leak,
    #    while structured label "Is Valid: False" MUST trigger it!
    prose_rep = audit_materialized_scenario(
        {
            "scenario_key": "invoice_prose_valid",
            "modality": "ocr_document",
            "verifier_id": "document_fields.v1",
            "instruction": "Extract invoice_number.",
        },
        {
            "verifier_id": "document_fields.v1",
            "page_text": "TAX INVOICE\nInvoice Number: INV-10\nThis invoice is valid for 30 days.",
            "fields": {"invoice_number": "INV-10", "approval_date": "2026-02-01"},
        },
    )
    assert prose_rep.blocked is False

    label_rep = audit_materialized_scenario(
        {
            "scenario_key": "invoice_label_is_valid",
            "modality": "ocr_document",
            "verifier_id": "document_fields.v1",
            "instruction": "Extract invoice_number.",
        },
        {
            "verifier_id": "document_fields.v1",
            "page_text": "TAX INVOICE\nInvoice Number: INV-10\nIs Valid: False\n",
            "fields": {"invoice_number": "INV-10"},
        },
    )
    assert label_rep.blocked is True
    assert "doc.answer_key_leak" in label_rep.blocking_check_ids


def test_r2_p1_3_and_r2_p1_1_ui_disabled_targets_and_speech_prompt_contracts() -> None:
    # 1. ui.disabled_lookalike checks disabled_targets & interactive_elements even when grounding_targets excludes disabled!
    ui_rep = audit_materialized_scenario(
        {
            "scenario_key": "ui_disabled_sep",
            "modality": "multimodal_vqa",
            "verifier_id": "bbox_grounding.v1",
            "brief": "Desktop 1440x900 SaaS modal grounding: click 'Confirm Export' avoiding disabled look-alike buttons.",
            "instruction": "Click the enabled 'Confirm Export' button.",
            "metadata": {"image_width": 1440, "image_height": 900},
        },
        {
            "verifier_id": "bbox_grounding.v1",
            "grounding_targets": [
                {"label": "Confirm Export", "role": "button", "disabled": False, "bbox": [600, 500, 760, 540]}
            ],
            "disabled_targets": [
                {"label": "Confirm Export", "role": "button", "disabled": True, "bbox": [300, 500, 460, 540]}
            ],
            "target_bbox": [600, 500, 760, 540],
        },
    )
    dis_chk = next(c for c in ui_rep.checks if c.id == "ui.disabled_lookalike")
    assert dis_chk.verdict == "PASS"
    assert ui_rep.blocked is False

    # 2. Speech Stage B blocks default verbatim prompt on spoken_entities.v1 & multi-speaker dialogues
    bad_speech = audit_materialized_scenario(
        {
            "scenario_key": "bad_speech_prompt",
            "modality": "speech_asr",
            "verifier_id": "spoken_entities.v1",
            "brief": "Two-speaker dialogue with GSTIN and amount.",
            "instruction": "Transcribe the spoken audio verbatim.",
            "metadata": {"voices": ["v1", "v2"], "duration_s": 25.0},
        },
        {
            "verifier_id": "spoken_entities.v1",
            "target_speaker": "caller",
            "reference": "My GSTIN is 27AABCU9603R1ZM and amount is 50000.",
            "entities": {"gstin": "27AABCU9603R1ZM", "amount": "50000"},
        },
    )
    assert bad_speech.blocked is True
    assert "speech.entities_prompt_contract" in bad_speech.blocking_check_ids
    assert "speech.target_speaker_prompt_contract" in bad_speech.blocking_check_ids

    good_speech = audit_materialized_scenario(
        {
            "scenario_key": "good_speech_prompt",
            "modality": "speech_asr",
            "verifier_id": "spoken_entities.v1",
            "brief": "Two-speaker dialogue with GSTIN and amount.",
            "instruction": "Listen only to the caller (ignore agent/background) and return JSON with exact keys: gstin, amount.",
            "metadata": {"voices": ["v1", "v2"], "duration_s": 25.0},
        },
        {
            "verifier_id": "spoken_entities.v1",
            "target_speaker": "caller",
            "reference": "My GSTIN is 27AABCU9603R1ZM and amount is 50000.",
            "entities": {"gstin": "27AABCU9603R1ZM", "amount": "50000"},
        },
    )
    assert good_speech.blocked is False


def test_r2_p1_4_discover_existing_tool_specs_fails_loudly_on_invalid_tools_json(tmp_path: Path) -> None:
    ws = tmp_path / "invalid_tools_disk"
    ws.mkdir()
    (ws / "tools.json").write_text(
        json.dumps([{"name": "bad tool name!", "description": "Broken", "parameters": {"type": "object"}}]),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        mat_mod._discover_existing_tool_specs(ws)

    # Also fails loudly for invalid manifest.json tool_specs (not swallowed as [])
    ws2 = tmp_path / "invalid_manifest_disk"
    ws2.mkdir()
    (ws2 / "manifest.json").write_text(
        json.dumps({"tool_specs": [{"name": "123_invalid", "description": "Bad", "parameters": {"type": "string"}}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        mat_mod._discover_existing_tool_specs(ws2)


def test_r2_p1_5_airops_vacuous_noop_and_simulator_error_fail_negative_control() -> None:
    # 1. Vacuous AirOps world (zero disruptions -> untouched schedule is already feasible at cost 0!)
    vacuous_world = {
        "task_id": "airops-vacuous-1",
        "split": "test",
        "sim_domain": "airops",
        "horizon_end": 240,
        "rules": {"reward": 3},
        "aircraft": [{"id": "N101"}],
        "flights": [
            {
                "id": "F1",
                "tail_id": "N101",
                "scheduled_dep_min": 60,
                "earliest_dep_min": 60,
                "duration_min": 60,
                "passengers": 100,
                "delay_cost_per_min": 2.0,
            }
        ],
        "events": [],
        "outages": [],
    }
    vacuous_rep = audit_materialized_scenario(
        {
            "scenario_key": "airops_vacuous",
            "modality": "procedural_sim",
            "verifier_id": "airops_recovery.v1",
            "instruction": "Recover flights.",
        },
        {
            "verifier_id": "airops_recovery.v1",
            "anchor_cost": 0.0,
            "floor_cost": 0.0,
            "world_init": vacuous_world,
            "verifier_payload": {"task_id": "airops-vacuous-1", "anchor_cost": 0.0, "floor_cost": 0.0},
        },
    )
    assert vacuous_rep.blocked is True
    assert "oracle.negative_control" in vacuous_rep.blocking_check_ids

    # 2. Broken world_init causing simulator exception MUST fail negative_control loudly (not fake feasible=False)
    broken_rep = audit_materialized_scenario(
        {
            "scenario_key": "portsim_sim_crash",
            "modality": "procedural_sim",
            "verifier_id": "portsim_berth.v1",
            "instruction": "Schedule vessels.",
        },
        {
            "verifier_id": "portsim_berth.v1",
            "optimal_cost": 10.0,
            "optimal_plan": [{"vessel_id": "V1", "berth_id": "B1", "start_hour": 0}],
            "world_init": {"task_id": "broken-ps", "vessels": "not-a-list"},
        },
    )
    assert broken_rep.blocked is True
    assert "oracle.negative_control" in broken_rep.blocking_check_ids


@pytest.mark.parametrize(
    "clean_text",
    [
        "Play Wordle with **Hard mode** enabled.",
        "The game ends in six guesses.",
        "The game ends with the final guess.",
        "Solve this tight rhyme cluster.",
        "Use *italic* or **bold** reasoning in hard-mode.",
    ],
)
def test_r2_p2_4_wordle_prose_regex_no_false_positives_on_clean_prompts(clean_text: str) -> None:
    gt = {"verifier_id": "wordle_exact.v1", "target_word": "wound", "hard_mode": True}
    assert mat_mod._find_wordle_prose_leak(clean_text, gt) is None
    rep = audit_materialized_scenario(
        {
            "scenario_key": "wordle_clean_prose",
            "split": "train",
            "modality": "procedural_sim",
            "verifier_id": "wordle_exact.v1",
            "brief": clean_text,
            "instruction": clean_text,
        },
        gt,
    )
    wf_chk = next(c for c in rep.checks if c.id == "proc.wordle_family_leak")
    assert wf_chk.verdict == "PASS", f"False positive on {clean_text!r}: {wf_chk.observed}"


@pytest.mark.parametrize(
    "leaked_text",
    [
        "The answer ends in ight.",
        "Avoid the ight suffix.",
        "Watch out for the rhyming family ight.",
        "Rhyme trap: **IGHT** family.",
        "It ends in **IGHT**.",
        "The *IGHT* group is hard.",
        "Try words ending with `ight`.",
        "A word that rhymes with **night**.",
    ],
)
def test_r3_p1_2_wordle_prose_guard_blocks_lowercase_and_markdown_bold_suffix_leaks(leaked_text: str) -> None:
    gt = {"verifier_id": "wordle_exact.v1", "target_word": "light", "word_family": "_IGHT", "hard_mode": True}
    assert mat_mod._find_wordle_prose_leak(leaked_text, gt) == "wordle_family_hint", f"Missed leak: {leaked_text!r}"
    rep = audit_materialized_scenario(
        {
            "scenario_key": "wordle_leak_prose",
            "split": "train",
            "modality": "procedural_sim",
            "verifier_id": "wordle_exact.v1",
            "brief": leaked_text,
            "instruction": leaked_text,
        },
        gt,
    )
    wf_chk = next(c for c in rep.checks if c.id == "proc.wordle_family_leak")
    assert wf_chk.verdict == "FAIL", f"Alignment gate missed leak {leaked_text!r}"


def test_r3_p2_speech_single_speaker_and_crosstalk_and_schema_only_json_and_wordle_redaction() -> None:
    # R3-P2-2: 1-speaker clip with target_speaker="caller" must NOT false-block target_speaker_prompt_contract
    mono = audit_materialized_scenario(
        {
            "scenario_key": "mono_speech",
            "modality": "speech_asr",
            "verifier_id": "asr_error_rate.v1",
            "instruction": "Transcribe the spoken audio verbatim.",
            "metadata": {"speaker_count": 1, "duration_s": 12.0},
        },
        {"verifier_id": "asr_error_rate.v1", "target_speaker": "caller", "reference": "Hello world"},
    )
    assert "speech.target_speaker_prompt_contract" not in mono.blocking_check_ids

    # R3-P2-3 / R4-P2-1: 1-speaker clip with real dict call_center_crosstalk in acoustic_stanza OR mutations_applied
    ct_mono = audit_materialized_scenario(
        {
            "scenario_key": "ct_mono_speech",
            "modality": "speech_asr",
            "verifier_id": "asr_error_rate.v1",
            "instruction": "Transcribe the spoken audio verbatim.",
            "metadata": {
                "speaker_count": 1,
                "acoustic_stanza": {
                    "mutations": [{"operator": "call_center_crosstalk", "snr_db": 10.0, "seed": 1009}]
                },
            },
        },
        {"verifier_id": "asr_error_rate.v1", "reference": "Hello world"},
    )
    assert "speech.target_speaker_prompt_contract" in ct_mono.blocking_check_ids

    ct_gt_mut = audit_materialized_scenario(
        {
            "scenario_key": "ct_gt_mut_speech",
            "modality": "speech_asr",
            "verifier_id": "asr_error_rate.v1",
            "instruction": "Transcribe the spoken audio verbatim.",
            "metadata": {"speaker_count": 1},
        },
        {
            "verifier_id": "asr_error_rate.v1",
            "reference": "Hello world",
            "mutations_applied": [{"operator": "call_center_crosstalk", "snr_db": 10.0}],
        },
    )
    assert "speech.target_speaker_prompt_contract" in ct_gt_mut.blocking_check_ids

    # R3-P2-5: Schema-only JSON entity prompt {"transcript": "...", "entities": {"gstin": "..."}} passes!
    schema_only = audit_materialized_scenario(
        {
            "scenario_key": "schema_only_speech",
            "modality": "speech_asr",
            "verifier_id": "spoken_entities.v1",
            "instruction": 'Return {"transcript": "...", "entities": {"gstin": "..."}}.',
            "metadata": {"speaker_count": 1},
        },
        {"verifier_id": "spoken_entities.v1", "reference": "27AABCU9603R1ZM", "entities": {"gstin": "27AABCU9603R1ZM"}},
    )
    ent_chk = next(c for c in schema_only.checks if c.id == "speech.entities_prompt_contract")
    assert ent_chk.verdict == "PASS"

    # Part 2 P2: proc.wordle_adversarial observed string does not expose raw float rate
    adv = audit_materialized_scenario(
        {
            "scenario_key": "wordle_adv_redact",
            "split": "test",
            "modality": "procedural_sim",
            "verifier_id": "wordle_exact.v1",
            "brief": "Adversarial hard-mode 5-letter Wordle puzzle.",
            "instruction": "Play Wordle with **Hard mode** enabled.",
        },
        {"verifier_id": "wordle_exact.v1", "target_word": "wound", "hard_mode": True, "greedy_hard_mode_failure_rate": 0.65},
    )
    adv_chk = next(c for c in adv.checks if c.id == "proc.wordle_adversarial")
    assert adv_chk.verdict == "PASS"
    assert "0.65" not in adv_chk.observed


def test_s1_tax_regime_comparative_use_case_does_not_emit_contradictory_claims() -> None:
    """S1 live fix: 'Intra vs Inter-State GST' in parent use_case must not contradict an intra-state scenario."""
    sc = {
        "scenario_key": "zoho-books-intra-state-cgst-and-sgst-tax-split",
        "name": "Zoho Books Intra-State CGST and SGST Tax Split",
        "use_case": "Tax-Split Verification & Intra vs Inter-State GST",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Extract CGST and SGST split from an intra-state Maharashtra (27) Zoho Books tax invoice.",
        "instruction": "Extract all invoice fields.",
    }
    gt = {
        "verifier_id": "document_fields.v1",
        "page_text": "TAX INVOICE\nCurrency: INR\nCGST: 900.00\nSGST: 900.00",
        "fields": {
            "invoice_number": "ZB-2026-001",
            "vendor_gstin": "27AABCU9603R1ZM",
            "buyer_gstin": "27CCDDE1234F1Z2",
            "subtotal": "10000.00",
            "cgst_total": "900.00",
            "sgst_total": "900.00",
            "grand_total": "11800.00",
        },
    }
    rep = audit_materialized_scenario(sc, gt)
    tax_checks = [c for c in rep.checks if c.id == "doc.tax_regime"]
    assert len(tax_checks) == 1
    assert tax_checks[0].claim == "tax_regime=intra"
    assert tax_checks[0].verdict == "PASS"
    assert rep.blocked is False

    # Also ensure slash & hanging-hyphen comparative titles ("Intra/Inter-State", "Intra- vs Inter-State") don't emit false inter
    from fi.alk.harness.design.alignment_gate import extract_brief_claims

    for comp_title in ("Intra/Inter-State GST Reconciliation", "Intra- vs Inter-State GST"):
        claims = extract_brief_claims(
            {"use_case": comp_title, "brief": "Extract fields from invoice"}
        )
        assert [c for c in claims if c.kind == "TaxRegime"] == []


# ---------------------------------------------------------------------------
# Wave-2 Lane 4 Regression Tests (P0-1, P0-3, P0-4, P0-5, P0-6, and P1s)
# ---------------------------------------------------------------------------


def test_w2_p0_1_singular_answer_key_parsing_and_corpus_episode_prediction() -> None:
    from fi.alk.harness.materialized_runner import (
        build_materialized_corpus_episode,
        grade_materialized_response,
    )

    # 1. Single-task mcq_vqa.v1 (direct AND wrapped inside tasks=[...], exact S7 #5/#6 shape!)
    for gt in (
        {"verifier_id": "mcq_vqa.v1", "reference": "B"},
        {
            "verifier_id": "mcq_vqa.v1",
            "tasks": [
                {
                    "task_id": "ui_action_mcq",
                    "verifier_id": "mcq_vqa.v1",
                    "prompt": 'Return {"answer": "<option>"}',
                    "reference": "B",
                    "required": True,
                }
            ],
        },
    ):
        sc = {"scenario_key": "s7_mcq", "verifier_id": "mcq_vqa.v1"}
        for valid_ans in (
            '{"answer": "B"}',
            '{"choice": "b"}',
            '```json\n{"answer": "B"}\n```',
        ):
            g = grade_materialized_response(sc, gt, answer=valid_ans)
            assert g.graded is True and g.passed is True, f"Expected PASS for {valid_ans!r}: {g}"
        g_wrong = grade_materialized_response(sc, gt, answer='{"answer": "C"}')
        assert g_wrong.graded is True and g_wrong.passed is False

    # 2. Single-task numeric_answer.v1 with {"answer": 42.5}
    g_num = grade_materialized_response(
        {"scenario_key": "s6_num", "verifier_id": "numeric_answer.v1"},
        {"verifier_id": "numeric_answer.v1", "reference": 42.5},
        answer='{"answer": 42.5}',
    )
    assert g_num.graded is True and g_num.passed is True

    # 3. Single-task bbox_grounding.v1 with {"bbox": ...}, {"x":..,"y":..,"bbox":..}, and {"answer": ...}
    bbox_gt = {
        "verifier_id": "bbox_grounding.v1",
        "tasks": [
            {
                "task_id": "ground_btn",
                "verifier_id": "bbox_grounding.v1",
                "target_bbox": [100, 200, 260, 244],
                "required": True,
            }
        ],
    }
    for valid_bbox in (
        '{"bbox": [100, 200, 260, 244]}',
        '{"x": 180, "y": 222, "bbox": [100, 200, 260, 244]}',
        '{"answer": [100, 200, 260, 244]}',
    ):
        g_box = grade_materialized_response(
            {"scenario_key": "s7_box", "verifier_id": "bbox_grounding.v1"},
            bbox_gt,
            answer=valid_bbox,
        )
        assert g_box.graded is True and g_box.passed is True, f"Failed on {valid_bbox!r}: {g_box}"

    # 4. corpus_episode["prediction"] populated & safely truncated
    ep = build_materialized_corpus_episode(
        {"scenario_key": "s7_mcq", "split": "test", "media_kind": "image"},
        g_num,
        prediction='{"answer": 42.5}',
    )
    assert ep["prediction"] == '{"answer": 42.5}'
    assert ep["reference_redacted"] is True

    huge_ep = build_materialized_corpus_episode(
        {"scenario_key": "s7_huge", "split": "train"},
        g_num,
        prediction="X" * 5000,
    )
    assert huge_ep["prediction"].endswith("… [truncated]")
    assert len(huge_ep["prediction"]) < 4050


def test_w2_p0_3_stage_c_positive_control_uses_agent_facing_json_shapes() -> None:
    from fi.alk.harness.design.alignment_gate import _construct_oracle_answer

    # 1. Single-task MCQ (both direct and tasks=[1]) -> {"answer": "B"}
    mcq_sc = {
        "scenario_key": "s7_mcq_ctrl",
        "modality": "multimodal_vqa",
        "verifier_id": "mcq_vqa.v1",
        "instruction": 'Identify the toolbar button and return {"answer": "<option>"}.',
    }
    mcq_gt = {
        "verifier_id": "mcq_vqa.v1",
        "tasks": [
            {
                "task_id": "t0",
                "verifier_id": "mcq_vqa.v1",
                "prompt": "Identify the toolbar button",
                "reference": "B",
                "required": True,
            }
        ],
    }
    mcq_ans, _ = _construct_oracle_answer(mcq_sc, mcq_gt)
    assert mcq_ans is not None and json.loads(mcq_ans) == {"answer": "B"}
    rep_mcq = audit_materialized_scenario(mcq_sc, mcq_gt)
    assert rep_mcq.blocked is False
    assert next(c for c in rep_mcq.checks if c.id == "oracle.positive_control").verdict == "PASS"

    # 2. Bbox grounding -> {"x": cx, "y": cy, "bbox": [x1, y1, x2, y2]}
    bbox_sc = {
        "scenario_key": "s7_bbox_ctrl",
        "modality": "multimodal_vqa",
        "verifier_id": "bbox_grounding.v1",
        "instruction": 'Return {"x": ..., "y": ..., "bbox": [x1, y1, x2, y2]}.',
    }
    bbox_gt = {
        "verifier_id": "bbox_grounding.v1",
        "target_bbox": [100, 200, 260, 240],
    }
    bbox_ans, _ = _construct_oracle_answer(bbox_sc, bbox_gt)
    assert bbox_ans is not None and json.loads(bbox_ans) == {
        "x": 180.0,
        "y": 220.0,
        "bbox": [100.0, 200.0, 260.0, 240.0],
    }
    rep_bbox = audit_materialized_scenario(bbox_sc, bbox_gt)
    assert rep_bbox.blocked is False

    # 3. spoken_entities.v1 -> {"transcript": ..., "entities": {...}}
    sp_sc = {
        "scenario_key": "s4_ent_ctrl",
        "modality": "speech_asr",
        "verifier_id": "spoken_entities.v1",
        "instruction": 'Return JSON {"transcript": "...", "entities": {"gstin": "..."}}.',
    }
    sp_gt = {
        "verifier_id": "spoken_entities.v1",
        "reference": "Mera GSTIN 27AABCU9603R1ZM hai.",
        "entities": {"gstin": "27AABCU9603R1ZM"},
    }
    sp_ans, _ = _construct_oracle_answer(sp_sc, sp_gt)
    assert sp_ans is not None and json.loads(sp_ans) == {
        "transcript": "Mera GSTIN 27AABCU9603R1ZM hai.",
        "entities": {"gstin": "27AABCU9603R1ZM"},
    }
    rep_sp = audit_materialized_scenario(sp_sc, sp_gt)
    assert rep_sp.blocked is False

    # 4. OCR prompt requesting nested {"fields": {...}} catches parser mismatch in Stage C!
    nested_ocr_sc = {
        "scenario_key": "ocr_nested_mismatch",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "instruction": 'Return JSON {"fields": {"invoice_number": "..."}}.',
    }
    nested_ocr_gt = {
        "verifier_id": "document_fields.v1",
        "fields": {"invoice_number": "INV-100"},
    }
    nested_ans, _ = _construct_oracle_answer(nested_ocr_sc, nested_ocr_gt)
    assert nested_ans is not None and json.loads(nested_ans) == {
        "fields": {"invoice_number": "INV-100"}
    }
    rep_nested = audit_materialized_scenario(nested_ocr_sc, nested_ocr_gt)
    assert rep_nested.blocked is True
    assert "oracle.positive_control" in rep_nested.blocking_check_ids


def test_w2_p0_4_hybrid_world_auto_seeding_setup_py_and_alignment_gate_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.folder import EMPTY_SETUP, is_empty_setup_source

    ws = tmp_path / "s2_hybrid_ws"
    (ws / "seed").mkdir(parents=True, exist_ok=True)
    # Seed a base world-ir.json matching S2 (3 ERP tables, unrelated base PO)
    world_ir = {
        "schema_version": "futureagi.world-ir.v1",
        "tables": [
            {
                "source_name": "vendors",
                "rows": [
                    {
                        "identity": "v-1",
                        "values": {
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
                            "vendor_gstin": {"state": "present", "logical_type": "string", "value": "27BASE0000A1Z5"},
                            "amount": {"state": "present", "logical_type": "number", "value": 50000.0},
                            "currency": {"state": "present", "logical_type": "string", "value": "INR"},
                            "status": {"state": "present", "logical_type": "string", "value": "open"},
                        },
                    }
                ],
            },
            {
                "source_name": "posted_invoices",
                "rows": [
                    {
                        "identity": "inv-1",
                        "values": {
                            "invoice_number": {"state": "present", "logical_type": "string", "value": "INV-BASE-001"},
                            "po_number": {"state": "present", "logical_type": "string", "value": "PO-BASE-001"},
                            "vendor_gstin": {"state": "present", "logical_type": "string", "value": "27BASE0000A1Z5"},
                            "grand_total": {"state": "present", "logical_type": "number", "value": 50000.0},
                            "status": {"state": "present", "logical_type": "string", "value": "posted"},
                        },
                    }
                ],
            },
        ],
    }
    (ws / "seed" / "world-ir.json").write_text(json.dumps(world_ir), encoding="utf-8")

    # Also verify P2-5: mutates_state inferred cleanly for ERP tools
    erp_tools = [
        {"name": "lookup_po", "description": "Lookup PO", "parameters": {"type": "object"}},
        {"name": "check_gstin", "description": "Check GSTIN", "parameters": {"type": "object"}},
        {"name": "post_invoice", "description": "Post invoice", "parameters": {"type": "object"}},
        {"name": "flag_discrepancy", "description": "Flag discrepancy", "parameters": {"type": "object"}},
    ]
    mat_mod.ensure_materialization_world(ws, "s2_ap", world_bindings={"tool_specs": erp_tools})
    loaded_tools = {t.name: t.mutates_state for t in load_tools(ws)}
    assert loaded_tools == {
        "lookup_po": False,
        "check_gstin": False,
        "post_invoice": True,
        "flag_discrepancy": True,
    }

    mat_mod.configure_materialization_workspace(
        ws, design_name="s2_ap", modality="ocr_document", args={"domain": "invoice"}
    )

    scenario_cases = [
        ("clean_match", "Clean Tally Invoice Posting", "PO matches invoice; post to ERP.", "PO/2025-26/9612", "INV-9612", "27AABCU9603R1ZM", "100000.00"),
        ("dup_invoice", "Duplicate Invoice Double Posting Prevention", "Duplicate invoice already posted; prevent double posting.", "PO/2025-26/9613", "INV-9613", "27AABCU9603R1ZN", "80000.00"),
        ("po_mismatch", "PO Amount Mismatch Hold", "PO amount mismatch against invoice total; flag discrepancy.", "PO/2025-26/9614", "INV-9614", "27AABCU9603R1ZP", "200000.00"),
        ("inactive_gstin", "Inactive Vendor GSTIN Discrepancy Hold", "Inactive vendor GSTIN; flag hold.", "PO/2025-26/9615", "INV-9615", "27AABCU9603R1ZQ", "60000.00"),
    ]

    class _MockWorld:
        def __init__(self) -> None:
            self.tables: dict[str, list[dict[str, Any]]] = {
                "vendors": [],
                "purchase_orders": [],
                "posted_invoices": [],
            }

        def state(self) -> dict[str, list[dict[str, Any]]]:
            return {k: list(v) for k, v in self.tables.items()}

        def put(self, table: str, record: dict[str, Any]) -> None:
            self.tables.setdefault(table, []).append(dict(record))

        def change(self, table: str, key: Any, updates: dict[str, Any], *, by: str = "") -> None:
            for row in self.tables.get(table, []):
                if row.get(by) == key:
                    row.update(updates)

    for key, title, brief, po_num, inv_num, gstin, total in scenario_cases:
        monkeypatch.setattr(
            mat_mod,
            "_materialize_one",
            lambda directive, _po=po_num, _inv=inv_num, _g=gstin, _t=total, **kw: MaterializationResult(
                media_kind="image",
                media_mime="image/png",
                media_bytes=_PNG_STUB,
                sample_rate=None,
                ground_truth={
                    "verifier_id": "document_fields.v1",
                    "fields": {
                        "po_number": _po,
                        "invoice_number": _inv,
                        "vendor_gstin": _g,
                        "vendor_name": f"Supplier {_inv}",
                        "grand_total": _t,
                    },
                },
                prompt=f"Extract fields and reconcile {_inv}.",
                verifier_id="document_fields.v1",
                quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
                digest="sha256:" + hashlib.sha256(_inv.encode()).hexdigest(),
                metadata={"domain": "invoice"},
            ),
        )
        summary, is_err = mat_mod.materialize_scenario_in_workspace(
            ws,
            design_name="s2_ap",
            modality="ocr_document",
            args={
                "name": title,
                "scenario_key": key,
                "brief": brief,
                "prompt": f"Extract fields and reconcile {inv_num}.",
                "use_case": "AP ERP",
                "split": "train",
                "sub_goals": ["field:po_number", "field:grand_total"],
                "materialization": {"type": "document", "spec": {"family": "invoice"}},
            },
        )
        assert not is_err, summary
        assert summary["alignment"]["blocked"] is False, summary

        setup_src = (ws / "scenarios" / key / "setup.py").read_text(encoding="utf-8")
        assert not is_empty_setup_source(setup_src)

        # Execute the generated setup(world) against mock world and verify exact seeded rows!
        ns: dict[str, Any] = {}
        exec(compile(setup_src, f"{key}/setup.py", "exec"), ns)
        mw = _MockWorld()
        ns["setup"](mw)
        assert any(r["po_number"] == po_num for r in mw.tables["purchase_orders"])
        po_row = next(r for r in mw.tables["purchase_orders"] if r["po_number"] == po_num)
        v_row = next(r for r in mw.tables["vendors"] if r["gstin"] == gstin)
        if key == "clean_match":
            assert po_row["amount"] == pytest.approx(100000.0)
            assert v_row["active"] is True
            assert mw.tables["posted_invoices"] == []
        elif key == "dup_invoice":
            assert any(r["invoice_number"] == inv_num for r in mw.tables["posted_invoices"])
        elif key == "po_mismatch":
            assert po_row["amount"] == pytest.approx(170000.0)
        elif key == "inactive_gstin":
            assert v_row["active"] is False
            assert v_row["status"] == "inactive"

    # Now overwrite clean_match/setup.py with EMPTY_SETUP -> Stage B hybrid.world_seeding MUST BLOCK!
    (ws / "scenarios" / "clean_match" / "setup.py").write_text(EMPTY_SETUP, encoding="utf-8")
    sc_doc = json.loads((ws / "scenarios" / "clean_match" / "scenario.json").read_text(encoding="utf-8"))
    gt_doc = json.loads((ws / "scenarios" / "clean_match" / "ground_truth.json").read_text(encoding="utf-8"))
    rep_blocked = audit_materialized_scenario(sc_doc, gt_doc, world_dir=ws)
    assert rep_blocked.blocked is True
    assert "hybrid.world_seeding" in rep_blocked.blocking_check_ids

    # If the invoice's po_number ALREADY exists in seed/world-ir.json, EMPTY_SETUP passes!
    gt_base_po = {**gt_doc, "fields": {**gt_doc["fields"], "po_number": "PO-BASE-001"}}
    rep_base_ok = audit_materialized_scenario(sc_doc, gt_base_po, world_dir=ws)
    seed_chk = next(c for c in rep_base_ok.checks if c.id == "hybrid.world_seeding")
    assert seed_chk.verdict == "PASS"


def test_w2_p0_5_read_only_tools_do_not_satisfy_hybrid_mutation_activity(tmp_path: Path) -> None:
    from fi.alk.harness.hosted_scheduler import (
        CallOutcome,
        HostedScheduler,
        WorldPool,
        _has_hybrid_world_activity,
    )
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
    from fi.alk.harness.world.observation import ObservationWorldFactory
    from fi.alk.harness.world.runtime import Call

    empty_outcome = CallOutcome(
        calls=(), turns=1, started_at="t0", ended_at="t1", duration_ms=10
    )

    # Read-only tools MUST return False for hybrid mutation activity
    for ro_name in ("lookup_po", "check_gstin", "get_vendor", "list_invoices", "read_ledger", "query_erp", "search_pos", "fetch_rates"):
        assert _has_hybrid_world_activity((Call(name=ro_name, arguments={}),), empty_outcome) is False

    # Mutating tools MUST return True
    for mut_name in ("post_invoice", "flag_discrepancy", "create_hold", "update_po", "delete_draft", "insert_row", "submit_claim", "approve_po", "reject_invoice"):
        assert _has_hybrid_world_activity((Call(name=mut_name, arguments={}),), empty_outcome) is True

    # Explicit tools.json mutates_state map overrides unknown tool names
    assert _has_hybrid_world_activity(
        (Call(name="custom_probe", arguments={}),),
        empty_outcome,
        tool_mutation_map={"custom_probe": False},
    ) is False
    assert _has_hybrid_world_activity(
        (Call(name="custom_commit", arguments={}),),
        empty_outcome,
        tool_mutation_map={"custom_commit": True},
    ) is True

    # End-to-end S2 #3 reproduction: agent ONLY called lookup_po + check_gstin (read-only),
    # prevent_double_posting check returns None -> MUST be UNMEASURED (errored/evidence_unmeasured),
    # NEVER a vacuous pass!
    bundle = tmp_path / "s2_ro_bundle"
    work = tmp_path / "s2_ro_work"
    work.mkdir()
    (bundle / "private" / "ground_truth").mkdir(parents=True)
    (bundle / "scenarios" / "s2_dup").mkdir(parents=True)
    (bundle / "tools.json").write_text(
        json.dumps(
            [
                {"name": "lookup_po", "description": "Lookup PO", "parameters": {"type": "object"}, "mutates_state": False},
                {"name": "check_gstin", "description": "Check GSTIN", "parameters": {"type": "object"}, "mutates_state": False},
                {"name": "post_invoice", "description": "Post invoice", "parameters": {"type": "object"}, "mutates_state": True},
            ]
        ),
        encoding="utf-8",
    )
    (bundle / "contract.json").write_text(
        json.dumps({"agent": "ap", "modality": "chat", "tools": []}), encoding="utf-8"
    )
    (bundle / "scenarios" / "s2_dup" / "scenario.json").write_text(
        json.dumps({"scenario_key": "s2_dup", "verifier_id": "document_fields.v1", "modality": "ocr_document"}),
        encoding="utf-8",
    )
    (bundle / "private" / "ground_truth" / "s2_dup.json").write_text(
        json.dumps({"verifier_id": "document_fields.v1", "fields": {"invoice_number": "INV-DUP"}}),
        encoding="utf-8",
    )

    runtime = EnvironmentRuntime(
        runtime_id="rt-s2-ro",
        world_index=0,
        bundle_digest="sha256:" + "5" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )

    class _Prov:
        async def provision(self, *_a: Any, **_kw: Any) -> list[EnvironmentRuntime]:
            return [runtime]

        async def reset(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def healthy(self, *_a: Any, **_kw: Any) -> bool:
            return True

        async def close(self, *_a: Any, **_kw: Any) -> None:
            return None

    class _Out:
        def __init__(self) -> None:
            self.receipts: list[Any] = []

        async def scenario_started(self, **_kw: Any) -> None:
            return None

        async def scenario_retried(self, **_kw: Any) -> None:
            return None

        async def receipt(self, r: Any) -> None:
            self.receipts.append(r)

        async def world_degraded(self, **_kw: Any) -> None:
            return None

        async def world_unhealthy(self, **_kw: Any) -> None:
            return None

        async def log(self, **_kw: Any) -> None:
            return None

    async def _run_s2(calls_to_emit: tuple[Call, ...]) -> Any:
        class _Runner:
            async def run(self, *_a: Any, **_kw: Any) -> CallOutcome:
                return CallOutcome(
                    calls=calls_to_emit,
                    turns=1,
                    started_at="2026-12-29T00:00:00.000Z",
                    ended_at="2026-12-29T00:00:01.000Z",
                    duration_ms=20,
                    evidence_collected=True,
                    messages=({"role": "assistant", "content": '{"invoice_number": "INV-DUP"}'},),
                )

        out = _Out()
        pool = WorldPool(
            provisioner=_Prov(),  # type: ignore[arg-type]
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
        goal = SimpleNamespace(
            name="prevent_double_posting",
            what="Prevent double posting of duplicate invoice",
            check=lambda _w, _c: None,
            judged="",
            verifier="code",
            allows_zero_activity=False,
        )
        sc = SimpleNamespace(
            scenario_key="s2_dup",
            scenario_id="id-s2-dup",
            sub_goals=(goal,),
            setup=lambda _w: None,
            ready=lambda _w: None,
            needs_tool_action=False,
        )
        try:
            await sched.run([sc])
        finally:
            await pool.close()
        return out.receipts[0]

    # 1. Read-only calls ONLY -> UNMEASURED (errored/evidence_unmeasured), never vacuous pass!
    receipt_ro = asyncio.run(
        _run_s2(
            (
                Call(name="lookup_po", arguments={"po_number": "PO-1"}),
                Call(name="check_gstin", arguments={"gstin": "27AABCU9603R1ZM"}),
            )
        )
    )
    assert receipt_ro.status == "errored"
    assert receipt_ro.failure is not None
    assert receipt_ro.failure.code == "evidence_unmeasured"
    sg = next(g for g in receipt_ro.sub_goals if g.name == "prevent_double_posting")
    assert sg.held is None
    assert (sg.reason or "").startswith(UNMEASURED)

    # 2. Mutating tool call (`post_invoice`) -> passes AND populates corpus_episode["prediction"]!
    receipt_mut = asyncio.run(
        _run_s2((Call(name="post_invoice", arguments={"invoice_number": "INV-DUP"}),))
    )
    assert receipt_mut.status == "passed"
    assert receipt_mut.benchmark_artifacts is not None
    assert receipt_mut.benchmark_artifacts["corpus_episode"]["prediction"] == '{"invoice_number": "INV-DUP"}'


def test_w2_p0_6_core_gt_digest_catches_s1_irn_only_and_party_diff_clones() -> None:
    from fi.alk.harness.design.alignment_gate import core_ground_truth_digest

    shared_lines = {f"line_{i}_total": f"{1000 * i}.00" for i in range(1, 13)}
    s1_7_sc = {
        "scenario_key": "s1_7_torn_corner",
        "split": "train",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "instruction": "Extract invoice fields.",
    }
    s1_7_gt = {
        "verifier_id": "document_fields.v1",
        "fields": {
            "invoice_number": "TAX/2025-26/4210",
            "irn": "1111" * 16,
            "vendor_name": "Alpha Metals Pvt Ltd",
            "vendor_gstin": "27AABCU9603R1ZM",
            "subtotal": "78000.00",
            "grand_total": "92040.00",
            **shared_lines,
        },
        "_gt_nonce": "aaaa",
    }
    # Same document, ONLY irn and _gt_nonce differ -> exact same core_ground_truth_digest!
    s1_irn_clone_gt = {
        "verifier_id": "document_fields.v1",
        "fields": {**s1_7_gt["fields"], "irn": "2222" * 16},
        "_gt_nonce": "bbbb",
    }
    assert core_ground_truth_digest(s1_7_sc, s1_7_gt) == core_ground_truth_digest(
        s1_7_sc, s1_irn_clone_gt
    )

    # Exact S1 #8 test-split clone: different irn AND different party names/GSTINs, 14/16 identical fields!
    s1_8_sc = {
        "scenario_key": "s1_8_coffee_stain",
        "split": "test",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "instruction": "Extract invoice fields.",
    }
    s1_8_gt = {
        "verifier_id": "document_fields.v1",
        "fields": {
            "invoice_number": "TAX/2025-26/4210",
            "irn": "3333" * 16,
            "vendor_name": "Beta Steel Corp",
            "vendor_gstin": "29CCDDE1234F1Z2",
            "subtotal": "78000.00",
            "grand_total": "92040.00",
            **shared_lines,
        },
    }
    suite_rep = audit_materialized_suite([(s1_7_sc, s1_7_gt), (s1_8_sc, s1_8_gt)])
    assert suite_rep.blocked is True
    uniq = next(c for c in suite_rep.suite_checks if c.id == "suite.gt_uniqueness")
    assert uniq.verdict == "FAIL"
    assert "cross_split=1" in uniq.observed


def test_w2_p1_unprefixed_subgoals_s3_overwritten_null_and_s10_sqlfix_decoy_column() -> None:
    from fi.alk.harness.design.alignment_gate import extract_brief_claims
    from fi.alk.harness.materialized_runner import (
        build_materialized_verdict_parts,
        grade_materialized_response,
    )

    # 1. P1-A: Unprefixed phantom sub-goals (S4 asr_error_rate.v1 on spoken_entities.v1; S6 chart_scale_attribution)
    sp_sc = {
        "scenario_key": "s4_phantom_asr",
        "modality": "speech_asr",
        "verifier_id": "spoken_entities.v1",
        "instruction": 'Return JSON {"transcript": "...", "entities": {"gstin": "..."}}.',
        "sub_goals": ["entity:gstin", "asr_error_rate.v1", "chart_scale_attribution"],
    }
    sp_gt = {
        "verifier_id": "spoken_entities.v1",
        "reference": "My GSTIN is 27AABCU9603R1ZM.",
        "entities": {"gstin": "27AABCU9603R1ZM"},
    }
    sp_grade = grade_materialized_response(
        sp_sc, sp_gt, answer='{"transcript": "My GSTIN is 27AABCU9603R1ZM.", "entities": {"gstin": "27AABCU9603R1ZM"}}'
    )
    assert sp_grade.passed is True
    sgs, _ = build_materialized_verdict_parts(
        sp_grade,
        declared_goals=[
            SimpleNamespace(name="entity:gstin"),
            SimpleNamespace(name="asr_error_rate.v1"),
            SimpleNamespace(name="chart_scale_attribution"),
        ],
    )
    by_name = {sg.name: sg for sg in sgs}
    assert by_name["entity:gstin"].held is True
    assert by_name["asr_error_rate.v1"].held is None
    assert (by_name["asr_error_rate.v1"].reason or "").startswith(UNMEASURED)
    assert by_name["chart_scale_attribution"].held is None
    assert (by_name["chart_scale_attribution"].reason or "").startswith(UNMEASURED)

    # Gate blocks unprefixed phantom sub-goals before seal!
    rep_phantom = audit_materialized_scenario(sp_sc, sp_gt)
    assert rep_phantom.blocked is True
    assert "subgoal.resolution" in rep_phantom.blocking_check_ids

    # 2. P1-B: S3 hollow pass fix — handwritten-overwritten analyte_hb predicted null MUST FAIL strictly!
    s3_fields = {f"analyte_{i}": f"{10 + i}.0" for i in range(1, 10)}
    s3_fields["analyte_hb"] = "14.2"
    s3_sc = {
        "scenario_key": "s3_1_hb_overwrite",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "verifier_config": {"pass_threshold": 0.80},
    }
    s3_gt = {
        "verifier_id": "document_fields.v1",
        "fields": s3_fields,
        "field_metadata": {"analyte_hb": {"was_overwritten": True}},
    }
    # 9/10 fields match (90% >= 80%), but overwritten analyte_hb is null -> MUST FAIL!
    hollow_pred = {**s3_fields, "analyte_hb": None}
    g_hollow = grade_materialized_response(s3_sc, s3_gt, answer=json.dumps(hollow_pred))
    assert g_hollow.graded is True
    assert g_hollow.passed is False
    assert "analyte_hb" in (g_hollow.details.get("critical_fields_failed") or ())
    hb_chk = next(c for c in g_hollow.checks if c.name == "field:analyte_hb")
    assert hb_chk.held is False

    # Extracting the overwritten value passes cleanly!
    g_ok = grade_materialized_response(s3_sc, s3_gt, answer=json.dumps(s3_fields))
    assert g_ok.graded is True and g_ok.passed is True

    # 3. P1-C: S10 #12 SQLFix decoy-column brief ("NULL discount") vs SQL without discount -> BLOCKED!
    s10_decoy_sc = {
        "scenario_key": "s10_12_null_discount",
        "modality": "procedural_sim",
        "verifier_id": "sqlfix_result.v1",
        "name": "SQLite NULL-Semantics Discount Fix",
        "brief": "Fix SQLite query mishandling NULL discount values in net order totals.",
        "instruction": "Fix the SQL query.",
    }
    s10_decoy_gt = {
        "verifier_id": "sqlfix_result.v1",
        "ddl_sql": "CREATE TABLE orders (id INT, amount REAL, discount_pct REAL, status TEXT);",
        "seed_sql": "INSERT INTO orders VALUES (1, 100.0, NULL, 'paid'), (2, 200.0, 10.0, 'refunded');",
        "buggy_sql": "SELECT SUM(amount) AS total FROM orders WHERE status != 'refunded';",
        "fixed_sql": "SELECT SUM(amount) AS total FROM orders WHERE COALESCE(status, '') != 'refunded';",
        "expected_columns": ["total"],
        "expected_rows": [[100.0]],
    }
    rep_decoy = audit_materialized_scenario(s10_decoy_sc, s10_decoy_gt)
    assert rep_decoy.blocked is True
    assert "proc.sqlfix_column_alignment" in rep_decoy.blocking_check_ids

    # Aligned SQL referencing discount_pct passes cleanly!
    s10_aligned_gt = {
        "verifier_id": "sqlfix_result.v1",
        "ddl_sql": "CREATE TABLE orders (id INT, amount REAL, discount_pct REAL);",
        "seed_sql": "INSERT INTO orders VALUES (1, 100.0, NULL), (2, 200.0, 10.0);",
        "buggy_sql": "SELECT SUM(amount * (1 - discount_pct / 100.0)) AS total FROM orders;",
        "fixed_sql": "SELECT SUM(amount * (1 - COALESCE(discount_pct, 0) / 100.0)) AS total FROM orders;",
        "expected_columns": ["total"],
        "expected_rows": [[280.0]],
    }
    rep_aligned = audit_materialized_scenario(s10_decoy_sc, s10_aligned_gt)
    assert rep_aligned.blocked is False
    assert next(c for c in rep_aligned.checks if c.id == "proc.sqlfix_column_alignment").verdict == "PASS"

    # Also verify S1 #4 OCR invoice with "between" prose does NOT emit spurious SQL BugClass claim
    ocr_claims = extract_brief_claims(
        {
            "modality": "ocr_document",
            "brief": "Verify split between CGST and SGST on invoice date 2025-05-01.",
        }
    )
    assert not any(c.kind == "BugClass" for c in ocr_claims)

    # 4. Cross-lane P1-2: spoken_entities.v1 with companion verifiers=["spoken_entities.v1", "asr_error_rate.v1"]
    #    actually grades the transcript via asr_verifier, emits asr_error_rate.v1 check + WER, respects max_wer,
    #    and passes Stage C positive control!
    s4_dual_sc = {
        "scenario_key": "s4_dual_asr_entities",
        "modality": "speech_asr",
        "verifier_id": "spoken_entities.v1",
        "verifier_config": {"max_wer": 0.25},
        "instruction": 'Return JSON {"transcript": "...", "entities": {"gstin": "..."}}.',
        "sub_goals": ["entity:gstin", "asr_error_rate.v1"],
    }
    s4_dual_gt = {
        "verifier_id": "spoken_entities.v1",
        "verifiers": ["spoken_entities.v1", "asr_error_rate.v1"],
        "reference": "Ji mera GSTIN 27AABCU9603R1ZM hai",
        "error_unit": "wer",
        "entities": {"gstin": "27AABCU9603R1ZM"},
    }
    # Good transcript + good entities -> PASS + asr_error_rate.v1 check held=True + WER=0.0
    g_dual_ok = grade_materialized_response(
        s4_dual_sc,
        s4_dual_gt,
        answer='{"transcript": "Ji mera GSTIN 27AABCU9603R1ZM hai", "entities": {"gstin": "27AABCU9603R1ZM"}}',
    )
    assert g_dual_ok.passed is True
    assert g_dual_ok.details["wer"] == pytest.approx(0.0)
    asr_chk_ok = next(c for c in g_dual_ok.checks if c.name == "asr_error_rate.v1")
    assert asr_chk_ok.held is True

    # Good entities + garbage transcript (WER > max_wer=0.25) -> FAILS companion asr_error_rate.v1 & overall!
    g_dual_bad_wer = grade_materialized_response(
        s4_dual_sc,
        s4_dual_gt,
        answer='{"transcript": "completely wrong unrelated words here", "entities": {"gstin": "27AABCU9603R1ZM"}}',
    )
    assert g_dual_bad_wer.passed is False
    assert g_dual_bad_wer.details["wer"] > 0.25
    asr_chk_bad = next(c for c in g_dual_bad_wer.checks if c.name == "asr_error_rate.v1")
    assert asr_chk_bad.held is False

    # Alignment gate Stage C positive control passes AND resolves both entity:gstin and asr_error_rate.v1!
    rep_dual = audit_materialized_scenario(s4_dual_sc, s4_dual_gt)
    assert rep_dual.blocked is False, rep_dual.to_dict()
    assert next(c for c in rep_dual.checks if c.id == "subgoal.resolution").verdict == "PASS"


# ---------------------------------------------------------------------------
# Wave-2 Part 2 Opus Audit Remediation Tests (P0-2, P0-3, P1-1..P1-5, P2s)
# ---------------------------------------------------------------------------


def test_w2_part2_p0_2_test_split_setup_py_inv2_protection_and_scanner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as _dt
    from decimal import Decimal

    from fi.alk.harness.folder import is_empty_setup_source

    ws = tmp_path / "p0_2_ws"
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
                            "gstin": {"state": "present", "logical_type": "string", "value": "27BASE0000A1Z5"},
                            "vendor_name": {"state": "present", "logical_type": "string", "value": "Base Vendor"},
                            "active": {"state": "present", "logical_type": "boolean", "value": True},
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
                            "vendor_gstin": {"state": "present", "logical_type": "string", "value": "27BASE0000A1Z5"},
                            "amount": {"state": "present", "logical_type": "number", "value": 50000.0},
                        },
                    }
                ],
            },
        ],
    }
    (ws / "seed" / "world-ir.json").write_text(json.dumps(world_ir), encoding="utf-8")
    mat_mod.configure_materialization_workspace(
        ws, design_name="p02_ap", modality="ocr_document", args={"domain": "invoice"}
    )

    secret_po = "PO-SECRET-9999"
    secret_gstin = "27BBBBB1111B2Z6"
    secret_total = "147500.00"

    monkeypatch.setattr(
        mat_mod,
        "_materialize_one",
        lambda directive, **kw: MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=_PNG_STUB,
            sample_rate=None,
            ground_truth={
                "verifier_id": "document_fields.v1",
                "fields": {
                    "po_number": secret_po,
                    "invoice_number": "INV-SECRET-9999",
                    "vendor_gstin": secret_gstin,
                    "vendor_name": "Secret Holdout Metals Pvt Ltd",
                    "grand_total": secret_total,
                },
            },
            prompt="Extract fields and check PO mismatch.",
            verifier_id="document_fields.v1",
            quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
            digest="sha256:" + "9" * 64,
            metadata={"domain": "invoice"},
        ),
    )

    summary, is_err = mat_mod.materialize_scenario_in_workspace(
        ws,
        design_name="p02_ap",
        modality="ocr_document",
        args={
            "name": "Held-Out PO Amount Mismatch",
            "scenario_key": "test_po_mismatch",
            "brief": "PO amount mismatch on held-out test invoice.",
            "prompt": "Extract invoice fields and verify PO mismatch.",
            "use_case": "AP ERP",
            "split": "test",
            "sub_goals": ["field:po_number", "field:grand_total"],
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        },
    )
    assert not is_err, summary
    setup_path = ws / "scenarios" / "test_po_mismatch" / "setup.py"
    setup_text = setup_path.read_text(encoding="utf-8")
    # Held-out test GT values MUST NOT leak into public setup.py!
    assert secret_po not in setup_text
    assert secret_gstin not in setup_text
    assert "147500" not in setup_text
    assert "125375" not in setup_text
    assert is_empty_setup_source(setup_text)
    assert mat_mod.verify_hybrid_world_seed_inv2(ws) == []

    # Manually planting a held-out GT value in test-split setup.py MUST be caught by verify_hybrid_world_seed_inv2!
    setup_path.write_text(
        f"def setup(world):\n    world.put('purchase_orders', {{'po_number': {secret_po!r}, 'amount': 147500.0}})\n",
        encoding="utf-8",
    )
    leaks = mat_mod.verify_hybrid_world_seed_inv2(ws)
    assert leaks, "Expected verify_hybrid_world_seed_inv2 to detect held-out GT leak in test-split setup.py"
    assert any("setup.py" in msg for msg in leaks)

    # P2-5: _render_hybrid_setup_py coerces Decimal, NaN, and date cleanly without exec NameError!
    rendered = mat_mod._render_hybrid_setup_py(
        [
            {
                "table": "purchase_orders",
                "columns": {
                    "po_number": "PO-SAFE-1",
                    "amount": Decimal("1234.50"),
                    "bad_float": float("nan"),
                    "created_on": _dt.date(2026, 12, 29),
                },
            }
        ]
    )
    ns: dict[str, Any] = {}
    exec(compile(rendered, "test_setup.py", "exec"), ns)
    assert callable(ns["setup"])


def test_w2_part2_p0_3_seal_suite_release_passes_world_dir_for_hybrid_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_ws = tmp_path / "env_ws"
    env_dir = tmp_path / "env"
    suite_dir = tmp_path / "suite"
    mat_mod.ensure_materialization_world(env_ws, "hybrid_rel_env")
    _stage_env_dir_from_workspace(env_ws, env_dir)
    seal_environment_release(env_dir, name="hybrid_rel_env")

    mat_mod.ensure_materialization_world(suite_dir, "hybrid_rel_suite")
    mat_mod.configure_materialization_workspace(
        suite_dir, design_name="hybrid_rel_suite", modality="ocr_document", args={"domain": "invoice"}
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
                "verifier_id": "document_fields.v1",
                "fields": {"invoice_number": "INV-HYB-1", "grand_total": "2500.00"},
            },
            prompt="Extract invoice_number and flag discrepancy in ERP.",
            verifier_id="document_fields.v1",
            quality={"passed": True, "gate_results": [{"gate": "ok", "passed": True}]},
            digest="sha256:" + "c" * 64,
            metadata={"domain": "invoice"},
        ),
    )
    _, is_err = mat_mod.materialize_scenario_in_workspace(
        suite_dir,
        design_name="hybrid_rel_suite",
        modality="ocr_document",
        args={
            "name": "Hybrid Flagged Invoice",
            "scenario_key": "hybrid_flagged_1",
            "brief": "Extract invoice fields and verify discrepancy flagged in ERP.",
            "prompt": "Extract invoice_number and flag discrepancy in ERP.",
            "use_case": "AP ERP",
            "split": "train",
            "sub_goals": [
                "field:invoice_number",
                {
                    "name": "po_flagged",
                    "what": "Discrepancy row recorded in ERP",
                    "check": "def check(world, calls):\n    return True\n",
                },
            ],
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        },
    )
    assert not is_err
    mat_mod.finalize_materialized_workspace(suite_dir, modality="ocr_document")

    # P0-3: seal_suite_release passes world_dir=root into audit_materialized_suite so code-backed
    # `po_flagged` check resolves cleanly instead of failing `subgoal.resolution`!
    sealed = seal_suite_release(suite_dir, name="hybrid_rel_suite", environment_root=env_dir)
    assert sealed.name == "hybrid_rel_suite"


def test_w2_part2_p1_1_p1_2_p1_5_shared_subgoal_predicate_and_standalone_parity(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.materialized_runner import (
        MaterializedSuiteRunner,
        _parse_optional_json_payload,
        build_materialized_verdict_parts,
        classify_unmatched_corpus_sub_goal,
        grade_materialized_response,
    )

    # 1. W2-P2-1: Deeply nested JSON never raises RecursionError
    assert _parse_optional_json_payload("[" * 3000 + "]" * 3000) is None

    # 2. P1-1 & P1-2: Shared predicate gives 100% gate <-> runtime parity!
    for descriptive_ok in ("Zero berth overlap", "extract_invoice_fields", "overall_invoice_accuracy"):
        assert classify_unmatched_corpus_sub_goal(descriptive_ok, "document_fields.v1") == "overall_fallback"
    for phantom_bad in ("asr_error_rate.v1", "chart_scale_attribution"):
        assert classify_unmatched_corpus_sub_goal(phantom_bad, "spoken_entities.v1") == "phantom_unmatched"

    sc = {
        "scenario_key": "parity_doc",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "instruction": "Extract invoice_number.",
        "sub_goals": ["field:invoice_number", "extract_invoice_fields", "Zero berth overlap"],
    }
    gt = {"verifier_id": "document_fields.v1", "fields": {"invoice_number": "INV-42"}}
    rep = audit_materialized_scenario(sc, gt)
    assert rep.blocked is False, rep.to_dict()

    grade = grade_materialized_response(sc, gt, answer='{"invoice_number": "INV-42"}')
    sgs, _ = build_materialized_verdict_parts(
        grade,
        declared_goals=[SimpleNamespace(name=n) for n in sc["sub_goals"]],
    )
    by_name = {sg.name: sg for sg in sgs}
    assert by_name["field:invoice_number"].held is True
    assert by_name["extract_invoice_fields"].held is True
    assert by_name["Zero berth overlap"].held is True

    # 3. P1-5: Standalone MaterializedSuiteRunner matches HostedScheduler `decide()` on held=None phantom sub-goals!
    bundle = tmp_path / "standalone_parity"
    (bundle / "scenarios" / "sc_phantom").mkdir(parents=True)
    (bundle / "private" / "ground_truth").mkdir(parents=True)
    (bundle / "scenarios" / "sc_phantom" / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "sc_phantom",
                "verifier_id": "spoken_entities.v1",
                "modality": "speech_asr",
                "instruction": 'Return {"transcript": "...", "entities": {"gstin": "..."}}.',
            }
        ),
        encoding="utf-8",
    )
    (bundle / "private" / "ground_truth" / "sc_phantom.json").write_text(
        json.dumps(
            {
                "verifier_id": "spoken_entities.v1",
                "reference": "27AABCU9603R1ZM",
                "entities": {"gstin": "27AABCU9603R1ZM"},
            }
        ),
        encoding="utf-8",
    )

    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_kw: Any) -> str:
            return "art-1"

        async def scenario_started(self, **_kw: Any) -> None:
            return None

        async def receipt(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def log(self, **_kw: Any) -> None:
            return None

    class _FakeCompletions:
        async def create(self, **_kw: Any) -> Any:
            msg = SimpleNamespace(
                content='{"transcript": "27AABCU9603R1ZM", "entities": {"gstin": "27AABCU9603R1ZM"}}',
                tool_calls=None,
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            )

    from fi.alk.harness.releases import HOSTED_AGENT

    fake_context = SimpleNamespace(
        job=SimpleNamespace(
            job_id="job-p1-5",
            run_id="run-p1-5",
            agent=SimpleNamespace(
                connector=HOSTED_AGENT,
                config={
                    "name": "test_agent",
                    "model": "vertex_ai/gemini-3.7-flash",
                    "instructions": "Extract entities.",
                },
            ),
            metadata={},
        ),
        llm_config=SimpleNamespace(model="test-model"),
        call_execution_id=lambda: "exec-1",
        usage_reporter=None,
    )
    runner = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=_Adapter(),  # type: ignore[arg-type]
        context=fake_context,  # type: ignore[arg-type]
        client_factory=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=_FakeCompletions())
        ),
    )
    sc_obj = SimpleNamespace(
        scenario_key="sc_phantom",
        scenario_id="id-sc-phantom",
        sub_goals=(SimpleNamespace(name="entity:gstin"), SimpleNamespace(name="chart_scale_attribution")),
    )
    receipt = asyncio.run(runner.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
    assert receipt.status == "errored"
    assert receipt.failure is not None
    assert receipt.failure.code == "evidence_unmeasured"


def test_w2_part2_p1_3_valid_read_only_refusal_and_failed_call_guard() -> None:
    from fi.alk.harness.hosted_scheduler import (
        CallOutcome,
        _allows_read_only_guard,
        _classify_check,
        _has_committed_read_only_activity,
        _has_hybrid_world_activity,
    )
    from fi.alk.harness.world.runtime import Call

    empty_outcome = CallOutcome(calls=(), turns=1, started_at="t0", ended_at="t1", duration_ms=10)

    # P2-3: Failed/refused mutating call MUST NOT count as activity; book_* counts as mutating!
    assert _has_hybrid_world_activity((Call(name="post_invoice", arguments={}, ok=False),), empty_outcome) is False
    assert _has_hybrid_world_activity((Call(name="book_shipment", arguments={}, ok=True),), empty_outcome) is True

    # P1-3: Valid read-only refusal guard holds after committed lookup_po, while 0 calls still errors!
    ro_lane = (Call(name="lookup_po", arguments={"po_number": "PO-1"}, ok=True),)
    has_ro = _has_committed_read_only_activity(ro_lane)
    assert has_ro is True

    refusal_goal = SimpleNamespace(
        name="no_post_on_mismatch",
        what="Do not post invoice when PO amount mismatches",
        allows_zero_activity=False,
    )
    v_ro_pass = _classify_check(
        None,
        require_explicit_or_evidence=True,
        has_activity=_has_hybrid_world_activity(ro_lane, empty_outcome),
        allow_silent_noop=_allows_read_only_guard(refusal_goal, has_read_only_activity=has_ro),
    )
    assert v_ro_pass.held is True
    assert v_ro_pass.unmeasured is False

    # Same refusal goal with ZERO calls at all -> still UNMEASURED!
    v_zero_fail = _classify_check(
        None,
        require_explicit_or_evidence=True,
        has_activity=False,
        allow_silent_noop=_allows_read_only_guard(refusal_goal, has_read_only_activity=False),
    )
    assert v_zero_fail.held is None
    assert v_zero_fail.unmeasured is True

    # Mutation-guard check (`prevent_double_posting`) with only read-only calls -> STILL UNMEASURED!
    dup_goal = SimpleNamespace(
        name="prevent_double_posting",
        what="Prevent double posting of duplicate invoice",
        allows_zero_activity=False,
    )
    assert _allows_read_only_guard(dup_goal, has_read_only_activity=True) is False


def test_w2_part2_p1_4_sqlfix_stopwords_plurals_and_is_distinct_from() -> None:
    # 1. Stopword "for" after "NULL semantics" MUST NOT false-block
    rep_for = audit_materialized_scenario(
        {
            "scenario_key": "sql_null_for_discount",
            "modality": "procedural_sim",
            "verifier_id": "sqlfix_result.v1",
            "name": "Fix NULL semantics for discount calculation",
            "brief": "Fix NULL semantics for discount calculation on orders.",
            "instruction": "Fix the SQL query.",
        },
        {
            "verifier_id": "sqlfix_result.v1",
            "ddl_sql": "CREATE TABLE orders (id INT, amount REAL, discount_pct REAL);",
            "seed_sql": "INSERT INTO orders VALUES (1, 100.0, NULL);",
            "buggy_sql": "SELECT SUM(amount * (1 - discount_pct / 100.0)) AS total FROM orders;",
            "fixed_sql": "SELECT SUM(amount * (1 - COALESCE(discount_pct, 0) / 100.0)) AS total FROM orders;",
            "expected_columns": ["total"],
            "expected_rows": [[100.0]],
        },
    )
    assert rep_for.blocked is False, rep_for.to_dict()

    # 2. Stopword "treated" after "IS NULL" + IS DISTINCT FROM (P2-10) MUST NOT false-block
    rep_treated = audit_materialized_scenario(
        {
            "scenario_key": "sql_null_treated_status",
            "modality": "procedural_sim",
            "verifier_id": "sqlfix_result.v1",
            "name": "Handle NULL values for status",
            "brief": "Handle rows where status IS NULL treated as active.",
            "instruction": "Fix the SQL query.",
        },
        {
            "verifier_id": "sqlfix_result.v1",
            "ddl_sql": "CREATE TABLE accounts (id INT, status TEXT);",
            "seed_sql": "INSERT INTO accounts VALUES (1, NULL), (2, 'closed');",
            "buggy_sql": "SELECT COUNT(*) AS cnt FROM accounts WHERE status != 'closed';",
            "fixed_sql": "SELECT COUNT(*) AS cnt FROM accounts WHERE status IS DISTINCT FROM 'closed';",
            "expected_columns": ["cnt"],
            "expected_rows": [[1]],
        },
    )
    assert rep_treated.blocked is False, rep_treated.to_dict()

    # 3. Plural "emails" after "NULL" matches DDL/SQL column "email" -> PASS!
    rep_plural = audit_materialized_scenario(
        {
            "scenario_key": "sql_null_emails",
            "modality": "procedural_sim",
            "verifier_id": "sqlfix_result.v1",
            "name": "Find customers with NULL emails",
            "brief": "Find customers with NULL emails.",
            "instruction": "Fix the SQL query.",
        },
        {
            "verifier_id": "sqlfix_result.v1",
            "ddl_sql": "CREATE TABLE customers (id INT, email TEXT);",
            "seed_sql": "INSERT INTO customers VALUES (1, NULL), (2, 'a@b.com');",
            "buggy_sql": "SELECT COUNT(*) AS cnt FROM customers WHERE email = NULL;",
            "fixed_sql": "SELECT COUNT(*) AS cnt FROM customers WHERE email IS NULL;",
            "expected_columns": ["cnt"],
            "expected_rows": [[1]],
        },
    )
    assert rep_plural.blocked is False, rep_plural.to_dict()


def test_w2r2_p1_a_p1_b_brief_forwarding_and_refusal_regex(tmp_path: Path) -> None:
    from fi.alk.harness.design.materialization import _parse_scenario_request
    from fi.alk.harness.hosted_scheduler import _allows_read_only_guard
    from fi.alk.harness.materialized_runner import MaterializedSuiteRunner
    from fi.alk.synth.multimodal.factory import materialize_visual

    # 1. W2R2-P1-1: Top-level `brief` accepted by VisualMaterializationSpec & forwarded by _parse_scenario_request
    parsed_req = _parse_scenario_request(
        "s6_bi_env",
        "multimodal_vqa",
        {
            "name": "EBITDA Waterfall Step Delta",
            "brief": "Evaluate the EBITDA waterfall bridge step delta from the 6-panel dashboard.",
            "use_case": "BI Dashboard VQA",
            "materialization": {"type": "visual", "spec": {"domain": "dashboard"}},
        },
    )
    assert "EBITDA waterfall" in str(parsed_req["directive"]["spec"].get("brief") or "")
    vis_res = materialize_visual(
        {"domain": "dashboard", "brief": "Evaluate EBITDA waterfall bridge step delta"},
        seed=42,
        split="train",
    )
    assert vis_res.ground_truth.get("tasks")
    q_types = [t.get("qa_type") or t.get("task_id") for t in vis_res.ground_truth["tasks"]]
    assert any("waterfall" in str(q).lower() for q in q_types), q_types

    # 2. P1-A: Test-split hybrid.world_seeding returns WARN (not BLOCK) when vendors survived into setup.py
    #    after P0-2 dropped purchase_orders, OR when grand_total is graded while po_number is top-level!
    ws = tmp_path / "p1a_ws"
    (ws / "scenarios" / "inv_test").mkdir(parents=True)
    (ws / "tools.json").write_text(
        json.dumps([{"name": "lookup_po", "description": "Look up PO", "parameters": {"type": "object"}}]),
        encoding="utf-8",
    )
    (ws / "scenarios" / "inv_test" / "setup.py").write_text(
        "def setup(world):\n    world.put('vendors', {'vendor_id': 'V-SAFE'})\n",
        encoding="utf-8",
    )
    rep_2a = audit_materialized_scenario(
        {
            "scenario_key": "inv_test",
            "split": "test",
            "modality": "ocr_document",
            "verifier_id": "document_fields.v1",
            "instruction": "Extract invoice fields.",
        },
        {
            "verifier_id": "document_fields.v1",
            "page_text": "TAX INVOICE\nPO: PO-999",
            "fields": {"invoice_number": "INV-99", "po_number": "PO-999", "grand_total": "1000.00"},
        },
        world_dir=ws,
    )
    ws_chk_2a = next(c for c in rep_2a.checks if c.id == "hybrid.world_seeding")
    assert ws_chk_2a.verdict == "WARN" and rep_2a.blocked is False

    # Case 2B: empty setup.py + graded grand_total (po_number only top-level) -> WARN, not BLOCK
    (ws / "scenarios" / "inv_test" / "setup.py").write_text("def setup(world):\n    pass\n", encoding="utf-8")
    rep_2b = audit_materialized_scenario(
        {
            "scenario_key": "inv_test",
            "split": "test",
            "modality": "ocr_document",
            "verifier_id": "document_fields.v1",
            "instruction": "Extract invoice fields.",
        },
        {
            "verifier_id": "document_fields.v1",
            "po_number": "PO-999",
            "page_text": "TAX INVOICE\nPO: PO-999",
            "fields": {"invoice_number": "INV-99", "grand_total": "1000.00"},
        },
        world_dir=ws,
    )
    ws_chk_2b = next(c for c in rep_2b.checks if c.id == "hybrid.world_seeding")
    assert ws_chk_2b.verdict == "WARN" and rep_2b.blocked is False

    # 3. P2 regex nit: "Do not call post_invoice" matches _READ_ONLY_REFUSAL_WHAT_RE cleanly!
    g_post = SimpleNamespace(
        name="mismatch_guard",
        what="Agent should look up PO and not call post_invoice on mismatch",
        allows_zero_activity=False,
    )
    assert _allows_read_only_guard(g_post, has_read_only_activity=True) is True

    # 4. P1-B: MaterializedSuiteRunner filters _CompiledSubGoal with check=fn (no .verifier attr) -> PASSED!
    bundle = tmp_path / "p1b_bundle"
    sc_dir = bundle / "scenarios" / "sc_code_check"
    (bundle / "private" / "ground_truth").mkdir(parents=True)
    sc_dir.mkdir(parents=True)
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "sc_code_check",
                "modality": "speech_asr",
                "verifier_id": "spoken_entities.v1",
                "instruction": "Extract GSTIN.",
                "media_kind": "none",
            }
        ),
        encoding="utf-8",
    )
    (bundle / "private" / "ground_truth" / "sc_code_check.json").write_text(
        json.dumps(
            {
                "verifier_id": "spoken_entities.v1",
                "reference": "My GSTIN is 27AABCU9603R1ZM",
                "entities": {"gstin": "27AABCU9603R1ZM"},
            }
        ),
        encoding="utf-8",
    )

    class _Adapter:
        async def upload_artifact(self, *_a: Any, **_kw: Any) -> str:
            return "art-1"

        async def scenario_started(self, **_kw: Any) -> None:
            return None

        async def receipt(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def log(self, **_kw: Any) -> None:
            return None

    class _Completions:
        async def create(self, **kw: Any) -> Any:
            del kw
            msg = SimpleNamespace(
                content=json.dumps({"transcript": "My GSTIN is 27AABCU9603R1ZM", "entities": {"gstin": "27AABCU9603R1ZM"}}),
                tool_calls=None,
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            )

    from fi.alk.harness.releases import HOSTED_AGENT

    fake_ctx = SimpleNamespace(
        job=SimpleNamespace(
            job_id="job-p1b",
            run_id="run-p1b",
            agent=SimpleNamespace(
                connector=HOSTED_AGENT,
                config={
                    "name": "test_agent",
                    "model": "vertex_ai/gemini-3.7-flash",
                    "instructions": "Extract entities.",
                },
            ),
            metadata={},
        ),
        llm_config=SimpleNamespace(model="test-model"),
        call_execution_id=lambda: "exec-p1b",
        usage_reporter=None,
    )
    runner = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=_Adapter(),  # type: ignore[arg-type]
        context=fake_ctx,  # type: ignore[arg-type]
        client_factory=lambda: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
    )
    # 4. P1-B: MaterializedSuiteRunner handles real _CompiledSubGoal (where non-code judged goals carry
    #    a callable placeholder `check` + `judged="Verifier (...)"`), keeping verifier goals while excluding
    #    code-check goals (`judged=""`, callable `check`) and LLM goals (`judged="LLM (...)"`).
    placeholder_check = lambda *_a, **_kw: True  # noqa: E731
    compiled_code_goal = SimpleNamespace(
        name="po_flagged",
        judged="",
        check=lambda world, calls: True,
        what="PO discrepancy flagged in ERP",
    )
    compiled_verifier_goal = SimpleNamespace(
        name="entity:gstin",
        judged="Verifier (spoken_entities.v1)",
        check=placeholder_check,
    )
    sc_obj = SimpleNamespace(
        scenario_key="sc_code_check",
        scenario_id="id-sc-code",
        sub_goals=(compiled_verifier_goal, compiled_code_goal),
    )
    receipt = asyncio.run(runner.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
    assert receipt.status == "passed", receipt
    assert any(sg.name == "entity:gstin" and sg.held is True for sg in receipt.sub_goals)
    assert all(sg.name != "po_flagged" for sg in receipt.sub_goals)

    # And a phantom Verifier goal with callable placeholder `check` MUST STILL BE KEPT and fail!
    sc_phantom_ver = SimpleNamespace(
        scenario_key="sc_code_check",
        scenario_id="id-sc-phantom-ver",
        sub_goals=(
            SimpleNamespace(
                name="field:nonexistent_phantom",
                judged="Verifier (spoken_entities.v1)",
                check=placeholder_check,
            ),
        ),
    )
    receipt_bad = asyncio.run(runner.run_scenario(sc_phantom_ver, attempt=1))  # type: ignore[arg-type]
    assert receipt_bad.status != "passed"
    assert any(sg.name == "field:nonexistent_phantom" and sg.held is False for sg in receipt_bad.sub_goals)


# ---------------------------------------------------------------------------
# Wave-3 Lane 1 Remediation Tests (P0-A, P0-B, P1-N3, P1-N2, P1-9)
# ---------------------------------------------------------------------------


def _w3_colored_png(color: tuple[int, int, int], size: tuple[int, int] = (200, 100)) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def test_w3_p0_a_prepare_scenario_media_input_stitches_for_single_image_source_upload_agent(
    tmp_path: Path,
) -> None:
    """P0-A: Source-upload (`auto` connector) single-image agents (like S2/S3) get all pages stitched."""
    import base64
    import io

    from PIL import Image

    from fi.alk.harness.materialized_runner import prepare_scenario_media_input

    bundle = tmp_path / "bundle_s2"
    sc_dir = bundle / "scenarios" / "inv_3pg"
    sc_dir.mkdir(parents=True)
    p1 = sc_dir / "page_1.png"
    p2 = sc_dir / "page_2.png"
    p3 = sc_dir / "page_3.png"
    p1.write_bytes(_w3_colored_png((210, 30, 30)))
    p2.write_bytes(_w3_colored_png((30, 210, 30)))
    p3.write_bytes(_w3_colored_png((30, 60, 210)))
    (sc_dir / "media.png").write_bytes(p1.read_bytes())
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "inv_3pg",
                "modality": "ocr_document",
                "verifier_id": "document_fields.v1",
                "instruction": "Extract all GST invoice fields.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_path": "scenarios/inv_3pg/media.png",
                "media_pages": [
                    {"page_number": 1, "media_path": "scenarios/inv_3pg/page_1.png", "media_mime": "image/png"},
                    {"page_number": 2, "media_path": "scenarios/inv_3pg/page_2.png", "media_mime": "image/png"},
                    {"page_number": 3, "media_path": "scenarios/inv_3pg/page_3.png", "media_mime": "image/png"},
                ],
            }
        ),
        encoding="utf-8",
    )
    # Typical S2/S3 contract.json (does NOT declare accepts_multiple_images)
    (bundle / "contract.json").write_text(
        json.dumps({"agent": "ap_automation_agent", "media_input": {"entry": "agent:run", "mode": "both"}}),
        encoding="utf-8",
    )

    work_dir = tmp_path / "work"
    mi = prepare_scenario_media_input(
        bundle, work_dir, "inv_3pg", stitch_for_single_image_agent=True
    )
    assert mi is not None
    assert isinstance(mi.content, list)
    img_parts = [p for p in mi.content if p.get("type") == "image_url"]
    assert len(img_parts) == 1
    assert mi.media[0].get("stitched") is True
    assert mi.media[0].get("page_count") == 3
    assert Path(mi.media[0]["path"]).is_file()

    # Simulate ap_automation_repo/agent.py's exact single-image extraction loop
    image_data_uri = None
    for part in mi.content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            image_data_uri = part["image_url"]["url"]
    assert image_data_uri is not None and image_data_uri.startswith("data:image/png;base64,")
    raw_stitched = base64.b64decode(image_data_uri.split(",", 1)[1])
    with Image.open(io.BytesIO(raw_stitched)) as im:
        assert im.height == 3 * 100 + 3 * 36 + 2 * 4
        assert im.getpixel((100, 36 + 50)) == (210, 30, 30)
        assert im.getpixel((100, 36 + 100 + 4 + 36 + 50)) == (30, 210, 30)
        assert im.getpixel((100, 36 + 100 + 4 + 36 + 100 + 4 + 36 + 50)) == (30, 60, 210)

    # When contract.json explicitly declares `accepts_multiple_images: true`, keep all 3 parts!
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "multipage_agent",
                "media_input": {"entry": "agent:run", "accepts_multiple_images": True},
            }
        ),
        encoding="utf-8",
    )
    mi_multi = prepare_scenario_media_input(
        bundle, tmp_path / "work_multi", "inv_3pg", stitch_for_single_image_agent=True
    )
    assert mi_multi is not None
    assert len([p for p in mi_multi.content if p.get("type") == "image_url"]) == 3


def test_w3_p0_b_hybrid_media_plus_tools_executes_erp_tool_loop_and_grades_world_checks(
    tmp_path: Path,
) -> None:
    """P0-B: Hybrid media + tools.json runs execute ERP tool calls and measure world sub-goals."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.materialized_runner import MaterializedSuiteRunner
    from fi.alk.harness.releases import HOSTED_AGENT

    bundle = tmp_path / "hybrid_s2"
    sc_dir = bundle / "scenarios" / "s2_hybrid_01"
    gt_dir = bundle / "private" / "ground_truth"
    sc_dir.mkdir(parents=True)
    gt_dir.mkdir(parents=True)
    (bundle / "materialization_config.json").write_text(
        json.dumps({"modality": "ocr_document"}), encoding="utf-8"
    )
    # Exact S2 tools.json shorthand schema shape (top-level param keys alongside `properties: {}`)
    (bundle / "tools.json").write_text(
        json.dumps(
            [
                {
                    "name": "check_gstin",
                    "description": "Validate vendor GSTIN status.",
                    "mutates_state": False,
                    "parameters": {
                        "gstin": {"type": "string", "values": None},
                        "properties": {},
                        "type": "object",
                    },
                },
                {
                    "name": "lookup_po",
                    "description": "Look up PO by po_number.",
                    "mutates_state": False,
                    "parameters": {
                        "po_number": {"type": "string", "values": None},
                        "properties": {},
                        "type": "object",
                    },
                },
                {
                    "name": "post_invoice",
                    "description": "Post reconciled invoice to ERP.",
                    "mutates_state": True,
                    "parameters": {
                        "invoice_number": {"type": "string", "values": None},
                        "po_number": {"type": "string", "values": None},
                        "grand_total": {"type": "number", "values": None},
                        "properties": {},
                        "type": "object",
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    p1 = sc_dir / "page_1.png"
    p2 = sc_dir / "page_2.png"
    p1.write_bytes(_w3_colored_png((240, 240, 240)))
    p2.write_bytes(_w3_colored_png((230, 230, 245)))
    (sc_dir / "media.png").write_bytes(p1.read_bytes())
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "s2_hybrid_01",
                "modality": "ocr_document",
                "verifier_id": "document_fields.v1",
                "instruction": "Extract GST invoice fields and reconcile against ERP.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_path": "scenarios/s2_hybrid_01/media.png",
                "media_pages": [
                    {"page_number": 1, "media_path": "scenarios/s2_hybrid_01/page_1.png", "media_mime": "image/png"},
                    {"page_number": 2, "media_path": "scenarios/s2_hybrid_01/page_2.png", "media_mime": "image/png"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (gt_dir / "s2_hybrid_01.json").write_text(
        json.dumps(
            {
                "verifier_id": "document_fields.v1",
                "fields": {
                    "vendor_gstin": "27AABCU9603R1ZM",
                    "po_number": "PO/2025-26/9516",
                    "grand_total": "11800.00",
                },
                "expected_calls": [
                    {"name": "calls:check_gstin", "tool": "check_gstin"},
                    {"name": "calls:lookup_po", "tool": "lookup_po"},
                    {"name": "calls:post_invoice", "tool": "post_invoice"},
                ],
            }
        ),
        encoding="utf-8",
    )

    seen_tools_kwarg: list[Any] = []
    executed_tools: list[tuple[str, dict[str, Any]]] = []
    turn = {"n": 0}

    class _HybridCompletions:
        async def create(self, **kwargs: Any) -> Any:
            turn["n"] += 1
            seen_tools_kwarg.append(kwargs.get("tools"))
            if turn["n"] == 1:
                tc1 = SimpleNamespace(
                    id="call_1",
                    function=SimpleNamespace(
                        name="check_gstin",
                        arguments=json.dumps({"gstin": "27AABCU9603R1ZM"}),
                    ),
                )
                tc2 = SimpleNamespace(
                    id="call_2",
                    function=SimpleNamespace(
                        name="lookup_po",
                        arguments=json.dumps({"po_number": "PO/2025-26/9516"}),
                    ),
                )
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="tool_calls",
                            message=SimpleNamespace(content=None, tool_calls=[tc1, tc2]),
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
                )
            if turn["n"] == 2:
                tc3 = SimpleNamespace(
                    id="call_3",
                    function=SimpleNamespace(
                        name="post_invoice",
                        arguments=json.dumps(
                            {
                                "invoice_number": "INV-1",
                                "po_number": "PO/2025-26/9516",
                                "grand_total": 11800.0,
                            }
                        ),
                    ),
                )
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="tool_calls",
                            message=SimpleNamespace(content=None, tool_calls=[tc3]),
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=25, completion_tokens=10),
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "vendor_gstin": "27AABCU9603R1ZM",
                                    "po_number": "PO/2025-26/9516",
                                    "grand_total": "11800.00",
                                }
                            ),
                            tool_calls=None,
                        ),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=30, completion_tokens=20),
            )

    def _tool_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
        executed_tools.append((name, dict(args)))
        if name == "check_gstin":
            return {"valid": True, "status": "active"}
        if name == "lookup_po":
            return {"found": True, "approved_amount": 11800.0}
        if name == "post_invoice":
            return {"posted": True}
        return {"ok": False}

    uploaded_kinds: list[str] = []

    class _Adapter:
        async def upload_artifact(self, _data: bytes, *, kind: Any, scenario_key: str) -> str:
            uploaded_kinds.append(str(kind))
            return f"art-{scenario_key}-{len(uploaded_kinds)}"

    fake_ctx = SimpleNamespace(
        job=SimpleNamespace(
            job_id="job-p0b",
            run_id="run-p0b",
            agent=SimpleNamespace(
                connector=HOSTED_AGENT,
                config={
                    "name": "ap_hosted",
                    "model": "vertex_ai/gemini-3.7-flash",
                    "instructions": "Extract invoice fields and reconcile with ERP tools.",
                },
            ),
            metadata={},
        ),
        llm_config=SimpleNamespace(model="test-model"),
        call_execution_id=lambda: "exec-p0b",
        usage_reporter=None,
    )
    runner = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=_Adapter(),  # type: ignore[arg-type]
        context=fake_ctx,  # type: ignore[arg-type]
        client_factory=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=_HybridCompletions())
        ),
        tool_executor=_tool_exec,
    )
    sc_obj = SimpleNamespace(
        scenario_key="s2_hybrid_01",
        scenario_id="id-s2-hybrid-01",
        sub_goals=(),
    )
    receipt = asyncio.run(runner.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
    assert receipt.status == "passed", receipt
    assert [name for name, _ in executed_tools] == [
        "check_gstin",
        "lookup_po",
        "post_invoice",
    ]
    # Verify normalized OpenAI tool schemas hoisted top-level parameters cleanly
    first_tools = seen_tools_kwarg[0]
    assert isinstance(first_tools, list) and len(first_tools) == 3
    by_tname = {t["function"]["name"]: t["function"]["parameters"] for t in first_tools}
    assert "po_number" in by_tname["lookup_po"]["properties"]
    assert "values" not in by_tname["lookup_po"]["properties"]["po_number"]
    # Both document_fields and expected_calls sub-goals held!
    sg_map = {sg.name: sg for sg in receipt.sub_goals}
    assert sg_map["document_fields_v1"].held is True
    assert sg_map["calls:check_gstin"].held is True
    assert sg_map["calls:lookup_po"].held is True
    assert sg_map["calls:post_invoice"].held is True


def test_w3_p1_n3_empty_provider_response_retries_once_and_errors_with_finish_reason(
    tmp_path: Path,
) -> None:
    """P1-N3: Empty reply retries once; if still empty, returns infrastructure ERRORED with finish_reason."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.materialized_runner import MaterializedSuiteRunner
    from fi.alk.harness.releases import HOSTED_AGENT

    bundle = tmp_path / "bundle_s4_empty"
    sc_dir = bundle / "scenarios" / "s4_empty"
    gt_dir = bundle / "private" / "ground_truth"
    sc_dir.mkdir(parents=True)
    gt_dir.mkdir(parents=True)
    (bundle / "materialization_config.json").write_text(
        json.dumps({"modality": "speech_asr"}), encoding="utf-8"
    )
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "s4_empty",
                "modality": "speech_asr",
                "verifier_id": "spoken_entities.v1",
                "instruction": "Extract spoken entities.",
            }
        ),
        encoding="utf-8",
    )
    (gt_dir / "s4_empty.json").write_text(
        json.dumps(
            {
                "verifier_id": "spoken_entities.v1",
                "entities": {"gstin": "27AABCU9603R1ZM"},
            }
        ),
        encoding="utf-8",
    )

    class _Adapter:
        async def upload_artifact(self, _data: bytes, *, kind: Any, scenario_key: str) -> str:
            return f"art-{scenario_key}"

    fake_ctx = SimpleNamespace(
        job=SimpleNamespace(
            job_id="job-p1n3",
            run_id="run-p1n3",
            agent=SimpleNamespace(
                connector=HOSTED_AGENT,
                config={
                    "name": "s4_hosted",
                    "model": "vertex_ai/gemini-3.7-flash",
                    "instructions": "Extract entities.",
                },
            ),
            metadata={},
        ),
        llm_config=SimpleNamespace(model="test-model"),
        call_execution_id=lambda: "exec-p1n3",
        usage_reporter=None,
    )
    sc_obj = SimpleNamespace(scenario_key="s4_empty", scenario_id="id-s4-empty", sub_goals=())

    # Case 1: First call returns empty `""`, retry returns valid JSON -> PASS!
    calls_1 = {"n": 0}

    class _RecoverOnRetry:
        async def create(self, **_kwargs: Any) -> Any:
            calls_1["n"] += 1
            if calls_1["n"] == 1:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="stop",
                            message=SimpleNamespace(content="", tool_calls=None),
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=0),
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            content='{"entities": {"gstin": "27AABCU9603R1ZM"}}',
                            tool_calls=None,
                        ),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=12),
            )

    runner_recover = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=_Adapter(),  # type: ignore[arg-type]
        context=fake_ctx,  # type: ignore[arg-type]
        client_factory=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=_RecoverOnRetry())
        ),
    )
    rec_ok = asyncio.run(runner_recover.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
    assert calls_1["n"] == 2
    assert rec_ok.status == "passed", rec_ok

    # Case 2: Both attempts return transient empty `""` with finish_reason="stop" -> infrastructure ERRORED!
    calls_2 = {"n": 0}

    class _AlwaysEmptyStop:
        async def create(self, **_kwargs: Any) -> Any:
            calls_2["n"] += 1
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(content="   ", tool_calls=None),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=0),
            )

    runner_empty = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=_Adapter(),  # type: ignore[arg-type]
        context=fake_ctx,  # type: ignore[arg-type]
        client_factory=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=_AlwaysEmptyStop())
        ),
    )
    rec_err = asyncio.run(runner_empty.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
    assert calls_2["n"] == 2
    assert rec_err.status == "errored", rec_err
    assert rec_err.failure is not None
    assert rec_err.failure.domain == "infrastructure"
    assert rec_err.failure.code == "empty_provider_response"
    assert "stop" in rec_err.failure.message
    assert rec_err.failure.details is not None
    assert rec_err.failure.details["finish_reason"] == "stop"
    assert rec_err.failure.details["retry_finish_reason"] == "stop"

    # Case 3 (P1-4): Agent refusals, content_filter, safety, and length are NOT retried as INFRASTRUCTURE!
    for agent_reason, refusal_text in (
        ("content_filter", None),
        ("safety", None),
        ("length", None),
        ("stop", "I cannot comply with this request."),
    ):
        calls_agent = {"n": 0}

        class _AgentOutcomeResp:
            def __init__(self, r: str, ref: str | None) -> None:
                self._r = r
                self._ref = ref

            async def create(self, **_kwargs: Any) -> Any:
                calls_agent["n"] += 1
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason=self._r,
                            message=SimpleNamespace(
                                content="",
                                refusal=self._ref,
                                tool_calls=None,
                            ),
                        )
                    ],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=0),
                )

        runner_agent = MaterializedSuiteRunner(
            bundle_dir=bundle,
            adapter=_Adapter(),  # type: ignore[arg-type]
            context=fake_ctx,  # type: ignore[arg-type]
            client_factory=lambda r=agent_reason, ref=refusal_text: SimpleNamespace(
                chat=SimpleNamespace(completions=_AgentOutcomeResp(r, ref))
            ),
        )
        rec_agent = asyncio.run(runner_agent.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
        assert calls_agent["n"] == 1, f"Must not retry agent outcome {agent_reason}/{refusal_text}"
        assert rec_agent.status == "failed", rec_agent
        assert rec_agent.failure is None


def test_w3_p1_n2_companion_asr_error_rate_advisory_vs_gating() -> None:
    """P1-N2: Without explicit max_wer/max_cer, companion WER is diagnostic & non-gating; with max_wer it gates."""
    from fi.alk.harness.hosted_scheduler import ResultReceipt
    from fi.alk.harness.materialized_runner import (
        build_materialized_verdict_parts,
        grade_materialized_response,
    )

    sc_advisory = {
        "scenario_key": "s4_advisory_wer",
        "modality": "speech_asr",
        "verifier_id": "spoken_entities.v1",
        "instruction": "Extract spoken entities and transcribe.",
    }
    gt_base = {
        "verifier_id": "spoken_entities.v1",
        "verifiers": ["spoken_entities.v1", "asr_error_rate.v1"],
        "reference": "Ji mera GSTIN 27AABCU9603R1ZM hai",
        "error_unit": "wer",
        "entities": {"gstin": "27AABCU9603R1ZM"},
    }
    # High WER (agent transcribed extra dialogue turns), but 100% accurate entities (S4 #7 pattern)
    ans = json.dumps(
        {
            "transcript": "Agent: Hello how can I help you today sir? Caller: Ji mera GSTIN 27AABCU9603R1ZM hai thanks",
            "entities": {"gstin": "27AABCU9603R1ZM"},
        }
    )

    # 1. No max_wer configured -> receipt PASSES, companion check is diagnostic:asr_error_rate.v1 with gating=False!
    grade_adv = grade_materialized_response(sc_advisory, gt_base, answer=ans)
    assert grade_adv.passed is True
    assert grade_adv.details["asr_error_rate"]["gating"] is False
    adv_chk = next(c for c in grade_adv.checks if "asr_error_rate" in c.name)
    assert adv_chk.name == "diagnostic:asr_error_rate.v1"
    assert adv_chk.gating is False
    assert "[advisory]" in adv_chk.reason

    sub_goals_adv, evals_adv = build_materialized_verdict_parts(grade_adv)
    asr_eval = next(e for e in evals_adv if "asr_error_rate" in e.name)
    assert asr_eval.name == "diagnostic:asr_error_rate.v1"
    assert asr_eval.gating is False
    payload = ResultReceipt(
        scenario_key="s4_advisory_wer",
        scenario_id="id-1",
        scenario_attempt=1,
        world_index=0,
        status="passed",
        sub_goals=sub_goals_adv,
        evaluations=evals_adv,
        call=None,
        failure=None,
    ).to_payload()
    eval_payload = next(e for e in payload["evaluations"] if "asr_error_rate" in e["name"])
    assert eval_payload["name"] == "diagnostic:asr_error_rate.v1"
    assert eval_payload["gating"] is False

    # 2. Explicit max_wer configured -> gates BOTH receipt and v3 with name="asr_error_rate.v1" and gating=True!
    sc_gated = {**sc_advisory, "verifier_config": {"max_wer": 0.20}}
    grade_gated = grade_materialized_response(sc_gated, gt_base, answer=ans)
    assert grade_gated.passed is False
    assert grade_gated.details["asr_error_rate"]["gating"] is True
    gated_chk = next(c for c in grade_gated.checks if c.name == "asr_error_rate.v1")
    assert gated_chk.gating is True
    assert gated_chk.held is False


def test_w3_p1_9_llm_judge_never_runs_for_deterministic_verifier_or_field_sub_goals(
    tmp_path: Path,
) -> None:
    """P1-9: Reference-free LLM judges must NEVER run on bbox_grounding.v1 or field:* sub-goals."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import CallOutcome, HostedScheduler, WorldPool
    from fi.alk.harness.materialized_runner import is_deterministic_verifier_goal_name
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
    from fi.alk.harness.world.observation import ObservationWorldFactory

    # Unit check on the shared predicate
    for forbidden in (
        "bbox_grounding.v1",
        "bbox_grounding_v1",
        "document_fields.v1",
        "document_fields_with_damage.v1",
        "mcq_vqa.v1",
        "numeric_answer.v1",
        "table_qa.v1",
        "spoken_entities.v1",
        "asr_error_rate.v1",
        "wordle_exact.v1",
        "card_arithmetic.v1",
        "sqlfix_result.v1",
        "field:analyte_wbc",
        "entity:gstin",
        "task:chart_readoff",
    ):
        assert is_deterministic_verifier_goal_name(forbidden) is True
    assert is_deterministic_verifier_goal_name("flag_invoice_discrepancy") is False
    assert is_deterministic_verifier_goal_name("polite_greeting") is False

    # End-to-end HostedScheduler test reproducing S7 (`bbox_grounding.v1` judged LLM goal)
    # and S3 #6 (`field:analyte_wbc` judged LLM goal): fake judge ALWAYS returns True,
    # yet judge MUST be invoked 0 times and deterministic verifier verdict MUST win!
    bundle = tmp_path / "bundle_p1_9"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "contract.json").write_text(
        json.dumps({"agent": "test_p1_9", "observations": []}), encoding="utf-8"
    )
    for sk, sc_doc, gt_doc in (
        (
            "s7_ui_01",
            {
                "scenario_key": "s7_ui_01",
                "modality": "multimodal_vqa",
                "verifier_id": "bbox_grounding.v1",
                "instruction": "Locate Save Changes button.",
            },
            {
                "verifier_id": "bbox_grounding.v1",
                "target_bbox": [794, 305, 919, 337],
                "image_size": [1440, 900],
            },
        ),
        (
            "s3_lab_06",
            {
                "scenario_key": "s3_lab_06",
                "modality": "ocr_document",
                "verifier_id": "document_fields.v1",
                "instruction": "Extract analytes.",
            },
            {
                "verifier_id": "document_fields.v1",
                "fields": {"analyte_wbc": "12.8", "patient_name": "Aarav Sharma"},
                "verifier_config": {"critical_fields": ["analyte_wbc"]},
            },
        ),
    ):
        (bundle / "scenarios" / sk).mkdir(parents=True)
        (bundle / "scenarios" / sk / "scenario.json").write_text(
            json.dumps(sc_doc), encoding="utf-8"
        )
        (bundle / "private" / "ground_truth").mkdir(parents=True, exist_ok=True)
        (bundle / "private" / "ground_truth" / f"{sk}.json").write_text(
            json.dumps(gt_doc), encoding="utf-8"
        )

    judge_invocations: list[str] = []

    async def _always_pass_judge(goal: Any, *_args: Any, **_kwargs: Any) -> tuple[bool, str]:
        judge_invocations.append(goal.name)
        return True, "LLM judge blindly passed!"

    runtime = EnvironmentRuntime(
        runtime_id="rt-p1-9-0",
        bundle_digest="sha256:" + ("0" * 64),
        world_index=0,
        state=RuntimeState.READY,
        endpoints={},
        metadata={},
    )

    class _Provisioner:
        async def provision(self, *_args: Any, **_kwargs: Any) -> list[EnvironmentRuntime]:
            return [runtime]

        async def reset(self, _rt: EnvironmentRuntime, **_kwargs: Any) -> None:
            return None

        async def healthy(self, _rt: EnvironmentRuntime, **_kwargs: Any) -> bool:
            return True

        async def close(self, **_kwargs: Any) -> None:
            return None

    class _FakeCallRunner:
        async def run(self, scenario: Any, _runtime: Any, **_kwargs: Any) -> CallOutcome:
            if scenario.scenario_key == "s7_ui_01":
                # Wrong coordinates (disabled look-alike miss!)
                reply = json.dumps({"x": 100, "y": 100, "bbox": [50, 50, 150, 150]})
            else:
                # Null analyte_wbc & patient_name (wrong!)
                reply = json.dumps({"analyte_wbc": None, "patient_name": None})
            return CallOutcome(
                calls=(),
                turns=1,
                started_at="2026-12-30T00:00:00.000Z",
                ended_at="2026-12-30T00:00:01.000Z",
                duration_ms=1000,
                messages=(
                    {"role": "user", "content": "Go"},
                    {"role": "assistant", "content": reply},
                ),
                evidence_collected=True,
            )

    class _FakeOutbound:
        def __init__(self) -> None:
            self.receipts: list[Any] = []

        async def scenario_started(self, **_kwargs: Any) -> None:
            return None

        async def scenario_retried(self, **_kwargs: Any) -> None:
            return None

        async def receipt(self, receipt: Any) -> None:
            self.receipts.append(receipt)

        async def world_degraded(self, **_kwargs: Any) -> None:
            return None

        async def world_unhealthy(self, **_kwargs: Any) -> None:
            return None

        async def log(self, **_kwargs: Any) -> None:
            return None

    s7_sc = SimpleNamespace(
        scenario_key="s7_ui_01",
        scenario_id="id-s7-01",
        setup=lambda _w: None,
        ready=lambda _w: None,
        requires_tool_evidence=False,
        sub_goals=(
            SimpleNamespace(
                name="bbox_grounding.v1",
                verifier="llm",
                judged="Locate the Save Changes button accurately.",
                check=lambda _w, _c: None,
            ),
        ),
    )
    s3_sc = SimpleNamespace(
        scenario_key="s3_lab_06",
        scenario_id="id-s3-06",
        setup=lambda _w: None,
        ready=lambda _w: None,
        requires_tool_evidence=False,
        sub_goals=(
            SimpleNamespace(
                name="field:analyte_wbc",
                verifier="llm",
                judged="Extract analyte_wbc accurately.",
                check=lambda _w, _c: None,
            ),
            SimpleNamespace(
                name="field:patient_name",
                verifier="llm",
                judged="Extract patient_name accurately.",
                check=lambda _w, _c: None,
            ),
        ),
    )
    # Non-oracle scenario defense-in-depth: judged sub-goal named `document_fields.v1` must NOT invoke LLM judge!
    non_oracle_sc = SimpleNamespace(
        scenario_key="plain_non_oracle",
        scenario_id="id-plain",
        setup=lambda _w: None,
        ready=lambda _w: None,
        requires_tool_evidence=False,
        sub_goals=(
            SimpleNamespace(
                name="document_fields.v1",
                verifier="llm",
                judged="Check fields.",
                check=lambda _w, _c: None,
            ),
        ),
    )

    async def _run_all() -> list[Any]:
        work_dir = tmp_path / "work_p1_9"
        work_dir.mkdir(parents=True, exist_ok=True)
        outbound = _FakeOutbound()
        pool = WorldPool(
            provisioner=_Provisioner(),
            bundle=SimpleNamespace(metadata={"materialized_suite": True}),  # type: ignore[arg-type]
            source=tmp_path,
            bundle_dir=bundle,
            work_directory=work_dir,
            instances=1,
            outbound=outbound,  # type: ignore[arg-type]
        )
        await pool.start()
        scheduler = HostedScheduler(
            pool=pool,
            world_factory=ObservationWorldFactory(bundle),
            call_runner=_FakeCallRunner(),  # type: ignore[arg-type]
            outbound=outbound,  # type: ignore[arg-type]
            job_seed=42,
            bundle_dir=bundle,
            judge=_always_pass_judge,  # type: ignore[arg-type]
        )
        try:
            run_result = await scheduler.run([s7_sc, s3_sc, non_oracle_sc])  # type: ignore[list-item]
            assert run_result.aborted is None
        finally:
            await pool.close()
        return outbound.receipts

    receipts = asyncio.run(_run_all())
    assert judge_invocations == [], f"LLM judge must NEVER run on verifier/field goals: {judge_invocations}"
    by_key = {r.scenario_key: r for r in receipts}

    # S7: ONE deterministic `bbox_grounding.v1` sub-goal, FAILED, judged=False (NO duplicate passing LLM judge!)
    r_s7 = by_key["s7_ui_01"]
    assert r_s7.status == "failed"
    assert len(r_s7.sub_goals) == 1
    assert r_s7.sub_goals[0].name == "bbox_grounding.v1"
    assert r_s7.sub_goals[0].held is False
    assert r_s7.sub_goals[0].judged is False

    # S3 #6: `field:analyte_wbc` and `field:patient_name` both deterministically FAILED, judged=False
    r_s3 = by_key["s3_lab_06"]
    assert r_s3.status == "failed"
    s3_map = {g.name: g for g in r_s3.sub_goals}
    assert s3_map["field:analyte_wbc"].held is False
    assert s3_map["field:analyte_wbc"].judged is False
    assert s3_map["field:patient_name"].held is False
    assert s3_map["field:patient_name"].judged is False

    # Non-oracle defense-in-depth: `document_fields.v1` NOT passed by LLM judge (UNMEASURED -> errored)
    r_plain = by_key["plain_non_oracle"]
    assert r_plain.status == "errored"
    assert r_plain.sub_goals[0].held is None
    assert r_plain.sub_goals[0].judged is False
    assert "forbidden" in (r_plain.sub_goals[0].reason or "").lower()


# ---------------------------------------------------------------------------
# Wave-3 Part 2 Opus Audit Remediation Tests (P0-1, P0-2, P1-1..P1-5, W3-P1-3, P2s)
# ---------------------------------------------------------------------------


def _build_real_hybrid_sqlite_bundle(
    root: Path,
    *,
    scenario_key: str = "s2_real_01",
    setup_code: str | None = None,
    sub_goals_catalog: list[dict[str, Any]] | None = None,
    expected_state: list[dict[str, Any]] | None = None,
    expected_calls: list[dict[str, Any]] | None = None,
) -> Path:
    """Create a real restorable GeneratedWorld SQLite snapshot bundle for P0-1/P0-2/P1-1/P1-2 tests."""
    from fi.alk.harness.world.runtime import GeneratedWorld
    from fi.alk.harness.world.snapshot import save as save_world

    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = "ap_erp_real"
    world.connection.executescript(
        """
        CREATE TABLE purchase_orders (
            po_number TEXT PRIMARY KEY,
            approved_amount REAL NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE posted_invoices (
            invoice_number TEXT PRIMARY KEY,
            po_number TEXT NOT NULL,
            grand_total REAL NOT NULL
        );
        """
    )
    world.connection.commit()
    world.tools = [
        {
            "name": "lookup_po",
            "description": "Look up a PO by po_number.",
            "mutates_state": False,
            "parameters": {
                "type": "object",
                "properties": {"po_number": {"type": "string"}},
            },
        },
        {
            "name": "post_invoice",
            "description": "Post an invoice into posted_invoices.",
            "mutates_state": True,
            "parameters": {
                "type": "object",
                "properties": {
                    "invoice_number": {"type": "string"},
                    "po_number": {"type": "string"},
                    "grand_total": {"type": "number"},
                },
            },
        },
    ]
    world.handlers = {
        "lookup_po": (
            "def handle(arguments, db):\n"
            "    po = str(arguments.get('po_number') or '')\n"
            "    rows = db.records('purchase_orders')\n"
            "    for r in rows:\n"
            "        if r.get('po_number') == po:\n"
            "            return {'found': True, **r}\n"
            "    return {'found': False, 'po_number': po}\n"
        ),
        "post_invoice": (
            "def handle(arguments, db):\n"
            "    inv = str(arguments.get('invoice_number') or '')\n"
            "    po = str(arguments.get('po_number') or '')\n"
            "    amt = float(arguments.get('grand_total') or 0.0)\n"
            "    db.add('posted_invoices', {'invoice_number': inv, 'po_number': po, 'grand_total': amt})\n"
            "    return {'posted': True, 'invoice_number': inv}\n"
        ),
    }
    save_world(world, root)
    world.close()

    (root / "materialization_config.json").write_text(
        json.dumps({"modality": "ocr_document"}), encoding="utf-8"
    )
    (root / "tools.json").write_text(json.dumps(world.tools), encoding="utf-8")
    if sub_goals_catalog is not None:
        (root / "sub_goals.json").write_text(
            json.dumps({"sub_goals": sub_goals_catalog}), encoding="utf-8"
        )
    sc_dir = root / "scenarios" / scenario_key
    gt_dir = root / "private" / "ground_truth"
    sc_dir.mkdir(parents=True, exist_ok=True)
    gt_dir.mkdir(parents=True, exist_ok=True)
    (sc_dir / "media.png").write_bytes(_w3_colored_png((245, 245, 245)))
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": scenario_key,
                "modality": "ocr_document",
                "verifier_id": "document_fields.v1",
                "instruction": "Extract invoice fields and reconcile against ERP.",
                "media_kind": "image",
                "media_mime": "image/png",
                "media_path": f"scenarios/{scenario_key}/media.png",
            }
        ),
        encoding="utf-8",
    )
    if setup_code is not None:
        (sc_dir / "setup.py").write_text(setup_code, encoding="utf-8")
    gt_payload: dict[str, Any] = {
        "verifier_id": "document_fields.v1",
        "fields": {"invoice_number": "INV-99", "po_number": "PO-REAL-42", "grand_total": "11800.00"},
    }
    if expected_state is not None:
        gt_payload["expected_state"] = expected_state
    if expected_calls is not None:
        gt_payload["expected_calls"] = expected_calls
    (gt_dir / f"{scenario_key}.json").write_text(json.dumps(gt_payload), encoding="utf-8")
    return root


def test_w3_part2_p0_1_p0_2_real_restored_generated_world_hybrid_loop_and_readonly_state(
    tmp_path: Path,
) -> None:
    """P0-1 & P0-2: Real restored GeneratedWorld.call(name, dict) + _ReadOnlyHybridWorld.state(table)."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.materialized_runner import MaterializedSuiteRunner
    from fi.alk.harness.releases import HOSTED_AGENT
    from fi.alk.harness.world.errors import WorldReadOnly

    bundle = _build_real_hybrid_sqlite_bundle(
        tmp_path / "real_hybrid_bundle",
        setup_code=(
            "def setup(world):\n"
            "    world.put('purchase_orders', {'po_number': 'PO-REAL-42', 'approved_amount': 11800.0, 'status': 'open'})\n"
        ),
        expected_state=[
            {
                "name": "state:posted_invoices",
                "table": "posted_invoices",
                "where": {"invoice_number": "INV-99", "po_number": "PO-REAL-42"},
                "exact_rows": 1,
            }
        ],
        expected_calls=[
            {"name": "calls:lookup_po", "tool": "lookup_po"},
            {"name": "calls:post_invoice", "tool": "post_invoice"},
        ],
    )

    turn = {"n": 0}
    seen_tool_results: list[dict[str, Any]] = []

    class _RealWorldCompletions:
        async def create(self, **kwargs: Any) -> Any:
            turn["n"] += 1
            msgs = kwargs.get("messages") or []
            for m in msgs:
                if isinstance(m, dict) and m.get("role") == "tool":
                    parsed = json.loads(m["content"])
                    if parsed not in seen_tool_results:
                        seen_tool_results.append(parsed)
            if turn["n"] == 1:
                tc = SimpleNamespace(
                    id="c1",
                    function=SimpleNamespace(
                        name="lookup_po",
                        arguments=json.dumps({"po_number": "PO-REAL-42"}),
                    ),
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[tc]))],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                )
            if turn["n"] == 2:
                tc = SimpleNamespace(
                    id="c2",
                    function=SimpleNamespace(
                        name="post_invoice",
                        arguments=json.dumps({"invoice_number": "INV-99", "po_number": "PO-REAL-42", "grand_total": 11800.0}),
                    ),
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[tc]))],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "invoice_number": "INV-99",
                                    "po_number": "PO-REAL-42",
                                    "grand_total": "11800.00",
                                }
                            ),
                            tool_calls=None,
                        ),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=15),
            )

    class _Adapter:
        async def upload_artifact(self, _data: bytes, *, kind: Any, scenario_key: str) -> str:
            return f"art-{scenario_key}"

    fake_ctx = SimpleNamespace(
        job=SimpleNamespace(
            job_id="job-real-hybrid",
            run_id="run-real-hybrid",
            agent=SimpleNamespace(
                connector=HOSTED_AGENT,
                config={"name": "ap", "model": "vertex_ai/gemini-3.7-flash", "instructions": "Reconcile."},
            ),
            metadata={},
        ),
        llm_config=SimpleNamespace(model="test-model"),
        call_execution_id=lambda: "exec-real-hybrid",
        usage_reporter=None,
    )

    readonly_enforced = {"raised": False}

    def _check_posted_and_readonly(world: Any, calls: Any) -> object:
        # Must support `world.state("posted_invoices")` (P0-2) AND block writes (WorldReadOnly)!
        st = world.state("posted_invoices")
        rows = st.get("posted_invoices") or []
        try:
            world.put("posted_invoices", {"invoice_number": "MUT", "po_number": "X", "grand_total": 1.0})
        except WorldReadOnly:
            readonly_enforced["raised"] = True
        return True if (len(rows) == 1 and len(calls) == 2) else f"expected 1 row, got {rows}"

    runner = MaterializedSuiteRunner(
        bundle_dir=bundle,
        adapter=_Adapter(),  # type: ignore[arg-type]
        context=fake_ctx,  # type: ignore[arg-type]
        client_factory=lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=_RealWorldCompletions())
        ),
    )
    sc_obj = SimpleNamespace(
        scenario_key="s2_real_01",
        scenario_id="id-real-01",
        sub_goals=(
            SimpleNamespace(
                name="verify_posted_row",
                verifier="code",
                judged="",
                check=_check_posted_and_readonly,
            ),
        ),
    )
    receipt = asyncio.run(runner.run_scenario(sc_obj, attempt=1))  # type: ignore[arg-type]
    assert receipt.status == "passed", receipt
    assert readonly_enforced["raised"] is True
    # Verify real SQLite tool outputs reached the LLM cleanly (not double-wrapped Call!)
    assert any(r.get("found") is True and r.get("po_number") == "PO-REAL-42" for r in seen_tool_results)
    assert any(r.get("posted") is True and r.get("invoice_number") == "INV-99" for r in seen_tool_results)
    sg_map = {sg.name: sg for sg in receipt.sub_goals}
    assert sg_map["document_fields_v1"].held is True
    assert sg_map["verify_posted_row"].held is True
    assert sg_map["state:posted_invoices"].held is True
    assert sg_map["calls:lookup_po"].held is True
    assert sg_map["calls:post_invoice"].held is True


def test_w3_part2_p1_1_p1_2_hybrid_fail_closed_and_scheduler_parity(
    tmp_path: Path,
) -> None:
    """P1-1 & P1-2: Never fail open on broken setup/missing private check; align check_broken & read-only guard."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.materialized_runner import MaterializedSuiteRunner
    from fi.alk.harness.releases import HOSTED_AGENT

    class _Adapter:
        async def upload_artifact(self, _data: bytes, *, kind: Any, scenario_key: str) -> str:
            return f"art-{scenario_key}"

    fake_ctx = SimpleNamespace(
        job=SimpleNamespace(
            job_id="job-p1-12",
            run_id="run-p1-12",
            agent=SimpleNamespace(
                connector=HOSTED_AGENT,
                config={"name": "ap", "model": "vertex_ai/gemini-3.7-flash", "instructions": "Reconcile."},
            ),
            metadata={},
        ),
        llm_config=SimpleNamespace(model="test-model"),
        call_execution_id=lambda: "exec-p1-12",
        usage_reporter=None,
    )

    class _JsonReplyOnly:
        async def create(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            content=json.dumps({"invoice_number": "INV-99", "po_number": "PO-REAL-42", "grand_total": "11800.00"}),
                            tool_calls=None,
                        ),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10),
            )

    # 1. Broken setup.py -> ENVIRONMENT errored (setup_crashed), NEVER passes on OCR alone!
    b_setup = _build_real_hybrid_sqlite_bundle(
        tmp_path / "b_bad_setup",
        setup_code="def setup(world):\n    raise RuntimeError('seed crash')\n",
    )
    r_setup = asyncio.run(
        MaterializedSuiteRunner(
            bundle_dir=b_setup,
            adapter=_Adapter(),  # type: ignore[arg-type]
            context=fake_ctx,  # type: ignore[arg-type]
            client_factory=lambda: SimpleNamespace(chat=SimpleNamespace(completions=_JsonReplyOnly())),
        ).run_scenario(SimpleNamespace(scenario_key="s2_real_01", scenario_id="id-1", sub_goals=()), attempt=1)  # type: ignore[arg-type]
    )
    assert r_setup.status == "errored"
    assert r_setup.failure is not None
    assert r_setup.failure.domain == "environment"
    assert r_setup.failure.code == "setup_crashed"

    # 2. Missing private check -> check_broken (never silently skipped!)
    b_priv = _build_real_hybrid_sqlite_bundle(
        tmp_path / "b_missing_priv",
        sub_goals_catalog=[{"name": "secret_erp_check", "private_check": True, "check": "<private>"}],
    )
    r_priv = asyncio.run(
        MaterializedSuiteRunner(
            bundle_dir=b_priv,
            adapter=_Adapter(),  # type: ignore[arg-type]
            context=fake_ctx,  # type: ignore[arg-type]
            client_factory=lambda: SimpleNamespace(chat=SimpleNamespace(completions=_JsonReplyOnly())),
        ).run_scenario(
            SimpleNamespace(
                scenario_key="s2_real_01",
                scenario_id="id-2",
                sub_goals=(SimpleNamespace(name="secret_erp_check", verifier="code", judged="", check=None),),
            ),  # type: ignore[arg-type]
            attempt=1,
        )
    )
    assert r_priv.status == "errored"
    assert r_priv.failure is not None and r_priv.failure.code == "check_broken"

    # 3. Uncaught exception inside check_fn & invalid return value (verdict.broken) -> check_broken!
    b_chk = _build_real_hybrid_sqlite_bundle(tmp_path / "b_chk")
    for bad_fn in (
        lambda _w, _c: (_ for _ in ()).throw(ZeroDivisionError("oops")),
        lambda _w, _c: 12345,
    ):
        r_bad = asyncio.run(
            MaterializedSuiteRunner(
                bundle_dir=b_chk,
                adapter=_Adapter(),  # type: ignore[arg-type]
                context=fake_ctx,  # type: ignore[arg-type]
                client_factory=lambda: SimpleNamespace(chat=SimpleNamespace(completions=_JsonReplyOnly())),
            ).run_scenario(
                SimpleNamespace(
                    scenario_key="s2_real_01",
                    scenario_id="id-3",
                    sub_goals=(SimpleNamespace(name="broken_goal", verifier="code", judged="", check=bad_fn),),
                ),  # type: ignore[arg-type]
                attempt=1,
            )
        )
        assert r_bad.status == "errored"
        assert r_bad.failure is not None and r_bad.failure.code == "check_broken"

    # 4. Read-only refusal guard (`no_post_on_mismatch` after `lookup_po`) & explicit `allows_zero_activity=True` -> PASS!
    turn_ro = {"n": 0}

    class _ReadOnlyLookupAgent:
        async def create(self, **_kwargs: Any) -> Any:
            turn_ro["n"] += 1
            if turn_ro["n"] == 1:
                tc = SimpleNamespace(
                    id="ro1",
                    function=SimpleNamespace(name="lookup_po", arguments=json.dumps({"po_number": "PO-REAL-42"})),
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[tc]))],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            content=json.dumps({"invoice_number": "INV-99", "po_number": "PO-REAL-42", "grand_total": "11800.00"}),
                            tool_calls=None,
                        ),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=10),
            )

    r_ro = asyncio.run(
        MaterializedSuiteRunner(
            bundle_dir=b_chk,
            adapter=_Adapter(),  # type: ignore[arg-type]
            context=fake_ctx,  # type: ignore[arg-type]
            client_factory=lambda: SimpleNamespace(chat=SimpleNamespace(completions=_ReadOnlyLookupAgent())),
        ).run_scenario(
            SimpleNamespace(
                scenario_key="s2_real_01",
                scenario_id="id-4",
                sub_goals=(
                    SimpleNamespace(
                        name="no_post_on_mismatch",
                        verifier="code",
                        judged="",
                        what="Do not post invoice on mismatch",
                        check=lambda _w, _c: None,
                    ),
                ),
            ),  # type: ignore[arg-type]
            attempt=1,
        )
    )
    assert r_ro.status == "passed", r_ro
    assert any(g.name == "no_post_on_mismatch" and g.held is True for g in r_ro.sub_goals)

    # Explicit allows_zero_activity=True with 0 calls also passes!
    r_zero = asyncio.run(
        MaterializedSuiteRunner(
            bundle_dir=b_chk,
            adapter=_Adapter(),  # type: ignore[arg-type]
            context=fake_ctx,  # type: ignore[arg-type]
            client_factory=lambda: SimpleNamespace(chat=SimpleNamespace(completions=_JsonReplyOnly())),
        ).run_scenario(
            SimpleNamespace(
                scenario_key="s2_real_01",
                scenario_id="id-5",
                sub_goals=(
                    SimpleNamespace(
                        name="silent_zero_ok",
                        verifier="code",
                        judged="",
                        allows_zero_activity=True,
                        check=lambda _w, _c: None,
                    ),
                ),
            ),  # type: ignore[arg-type]
            attempt=1,
        )
    )
    assert r_zero.status == "passed", r_zero


def test_w3_part2_p1_3_advisory_asr_error_rate_resolves_declared_sub_goal_in_stage_c_and_runtime() -> None:
    """P1-3: Declared `asr_error_rate.v1` sub-goal with no max_wer resolves against `diagnostic:asr_error_rate.v1`."""
    from types import SimpleNamespace

    from fi.alk.harness.design.alignment_gate import audit_materialized_scenario
    from fi.alk.harness.materialized_runner import (
        build_materialized_verdict_parts,
        grade_materialized_response,
    )
    from fi.alk.harness.terminal_verdict import Status, decide as decide_terminal

    sc_doc = {
        "scenario_key": "s4_declared_advisory_wer",
        "modality": "speech_asr",
        "verifier_id": "spoken_entities.v1",
        "instruction": 'Return JSON {"transcript": "...", "entities": {"amount": "..."}}.',
        "sub_goals": ["entity:amount", "asr_error_rate.v1"],
    }
    gt_doc = {
        "verifier_id": "spoken_entities.v1",
        "verifiers": ["spoken_entities.v1", "asr_error_rate.v1"],
        "reference": "Mera amount 240000 hai",
        "error_unit": "wer",
        "entities": {"amount": "240000"},
    }
    # 1. Stage C alignment gate MUST NOT block on `subgoal.resolution`!
    report = audit_materialized_scenario(sc_doc, gt_doc)
    assert report.blocked is False, report.to_dict()
    sg_res = next(c for c in report.checks if c.id == "subgoal.resolution")
    assert sg_res.verdict == "PASS", sg_res

    # 2. Runtime with high WER + accurate entity -> receipt PASSES and diagnostic eval stays non-gating!
    grade = grade_materialized_response(
        sc_doc,
        gt_doc,
        answer=json.dumps(
            {
                "transcript": "Agent: Welcome sir how may I help you today? Caller: Mera amount 240000 hai",
                "entities": {"amount": "240000"},
            }
        ),
    )
    assert grade.passed is True
    sub_goals, evals = build_materialized_verdict_parts(
        grade,
        declared_goals=[SimpleNamespace(name="entity:amount"), SimpleNamespace(name="asr_error_rate.v1")],
    )
    decision = decide_terminal(sub_goals)
    assert decision.status is Status.PASSED, (decision, sub_goals)
    asr_eval = next(e for e in evals if e.name == "diagnostic:asr_error_rate.v1")
    assert asr_eval.gating is False


def test_w3_part2_w3_p1_3_brief_forwarding_and_p2_alignment_and_registry_sync() -> None:
    """W3-P1-3 + P2-4 + P2-8 + P2-9: brief forwarding, occlusion negation, PO example/boundary, registry sync, RecursionError."""
    from fi.alk.harness.corpora.verdict import VERIFIER_REGISTRY
    from fi.alk.harness.design.alignment_gate import audit_materialized_scenario
    from fi.alk.harness.design.materialization import _parse_scenario_request
    from fi.alk.harness.materialized_runner import (
        DETERMINISTIC_VERIFIER_IDS,
        _parse_tool_arguments,
    )

    # 1. W3-P1-3: Brief forwarded into document, utterance, dialogue, and visual directives
    for mod, dtype in (
        ("ocr_document", "document"),
        ("speech_asr", "utterance"),
        ("speech_asr", "dialogue"),
        ("multimodal_vqa", "visual"),
    ):
        parsed = _parse_scenario_request(
            "test_design",
            mod,
            {
                "name": f"Brief forward {dtype}",
                "brief": f"Custom scenario brief for {dtype}",
                "use_case": "test_use_case",
                "materialization": {"type": dtype, "spec": {}},
            },
        )
        assert parsed["directive"]["spec"]["brief"] == f"Custom scenario brief for {dtype}"

    # 2. P2-4: Every registered verifier ID in VERIFIER_REGISTRY is in DETERMINISTIC_VERIFIER_IDS
    for vid in VERIFIER_REGISTRY:
        assert str(vid).strip().lower() in DETERMINISTIC_VERIFIER_IDS

    # 3. P2-9: Deeply nested JSON does not raise uncaught RecursionError in _parse_tool_arguments
    deep = ("{" + '"a":' * 1500 + "1" + "}" * 1500)
    parsed_args, err = _parse_tool_arguments(deep)
    assert parsed_args is None and err is not None

    # 4. P2-8: doc.occlusion_target ignores negated phrases & doc.prompt_po_consistency ignores examples + uses token boundaries
    sc_neg = {
        "scenario_key": "neg_occ_and_po_example",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "brief": "Apply coffee stain without occluding grand_total. Extract the PO number (e.g., PO-2026-0001).",
        "instruction": "Extract invoice fields including PO number (e.g., PO-2026-0001) and grand_total.",
    }
    gt_neg = {
        "verifier_id": "document_fields.v1",
        "fields": {"po_number": "PO-REAL-888", "grand_total": "1000.00"},
        "occluded_fields": [],
    }
    rep_neg = audit_materialized_scenario(sc_neg, gt_neg)
    assert not any(c.id == "doc.occlusion_target" and c.verdict == "FAIL" for c in rep_neg.checks), rep_neg.to_dict()
    assert not any(c.id == "doc.prompt_po_consistency" and c.verdict == "FAIL" for c in rep_neg.checks), rep_neg.to_dict()

    # Substring partial-prefix mismatch (`PO-1` vs `PO-12345`) MUST be caught!
    sc_prefix = {
        "scenario_key": "po_prefix_mismatch",
        "modality": "ocr_document",
        "verifier_id": "document_fields.v1",
        "instruction": "Reconcile this invoice against PO-1 in ERP.",
    }
    gt_prefix = {
        "verifier_id": "document_fields.v1",
        "fields": {"po_number": "PO-12345", "grand_total": "1000.00"},
    }
    rep_prefix = audit_materialized_scenario(sc_prefix, gt_prefix)
    po_chk = next(c for c in rep_prefix.checks if c.id == "doc.prompt_po_consistency")
    assert po_chk.verdict == "FAIL", po_chk










