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

from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.alignment_gate import (
    audit_materialized_scenario,
    audit_materialized_suite,
    is_forbidden_document_decision_key,
)
from fi.alk.harness.hosted_scheduler import (
    _classify_check,
    _is_prohibition_or_noop_goal,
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

    # Explicit prohibition/no-op check names are accurately recognized and pass on zero calls
    for name in ("no_flag_invoice", "delete_not_called", "refuse_payout", "duplicate_blocked"):
        assert _is_prohibition_or_noop_goal(SimpleNamespace(name=name, what="")) is True
    v_prohib = _classify_check(
        None,
        require_explicit_or_evidence=True,
        has_activity=False,
        allow_silent_noop=True,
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
