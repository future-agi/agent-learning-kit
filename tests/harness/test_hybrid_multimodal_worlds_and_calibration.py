"""Wave 3 tests: Hybrid Multimodal + Stateful Tool Worlds & Difficulty Calibration.

Covers:
1. Single ``scenario_facts`` -> media + Postgres seed SQL + private GT + consistency check
   (``generate_hybrid_world_seed_sql``, ``verify_hybrid_fact_consistency``, ``world_bindings``).
2. ``private/checks/`` (``0700``/``0600``) relocation in ``releases.compose_bundle`` and
   ``bundle_author_v2._copy_scenarios`` + controller-first check loading in
   ``hosted_scheduler.load_scenario_check`` / ``resolve_private_check`` (with fallback to
   ``scenarios/`` for non-oracle suites).
3. End-to-end AP Automation (GST) hybrid fixture in ``HostedScheduler``:
   - PNG invoice + 4 Postgres tools (``lookup_po``, ``check_gstin``, ``post_invoice``,
     ``flag_discrepancy``) + 0.85x PO discrepancy injection
   - Mixed pass/fail across ``field:*`` + ``state:*`` + ``calls:*`` sub-goals
   - Identical sub-goal names between ``hosted_agent`` and code-agent runs
   - Strict INV-2 zero ground-truth leak in reasons and agent-visible bundle files.
4. Difficulty calibration (``fi.alk.synth.calibrate``):
   - Free structural metrics across all 4 modalities (``procedural_sim`` cards/wordle/portsim,
     ``ocr_document``, ``speech_asr``, ``multimodal_vqa``)
   - Saturation detection on trivial 4-card 24 suite and 0-damage single-field OCR docs
   - Opt-in live ``probe_fn`` auto-escalation (0.95 -> round 2 0.35 -> settles in target band)
   - Oracle solvability check on ``< 0.05`` pass rate (``impossible`` vs ``deescalate``)
   - Automatic ``calibration.json`` emission from ``materialize_batch_in_workspace`` and seal.
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import bundle_author_v2 as ba2
from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.design.materialization import (
    CALIBRATION_FILE,
    HYBRID_WORLD_SEED_FILE,
    PRIVATE_GROUND_TRUTH_DIR,
    PRIVATE_SPECS_DIR,
    configure_materialization_workspace,
    ensure_materialization_world,
    generate_hybrid_world_seed_sql,
    materialize_batch_in_workspace,
    sha256_prefixed,
    verify_and_package_materialized_suite,
    verify_hybrid_fact_consistency,
)
from fi.alk.harness.hosted_scheduler import (
    CallOutcome,
    HostedScheduler,
    ResultReceipt,
    WorldPool,
    load_scenario_check,
    resolve_private_check,
)
from fi.alk.harness.materialized_runner import MediaInput
from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
from fi.alk.harness.releases import (
    AGENT_BINDING_SCHEMA,
    HOSTED_AGENT,
    PROOFS,
    RELEASES_ENVIRONMENT,
    RELEASES_SUITE,
    RUN_MANIFEST_SCHEMA,
    SUITE_MANIFEST,
    AgentBindingV1,
    RunManifestV1,
    _sealed,
    _write_manifest,
    compose_bundle,
    list_files,
    seal_environment_release,
    seal_suite_release,
)
from fi.alk.harness.world.runtime import Call
from fi.alk.synth.calibrate import CalibrationReport, calibrate_suite
from fi.alk.synth.materialize import MaterializationResult

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# -------------------------------------------------------------------------------------------------
# 1. Single scenario_facts -> Seed SQL + Consistency Verification
# -------------------------------------------------------------------------------------------------


def test_generate_hybrid_world_seed_sql_and_consistency_check() -> None:
    facts = {
        "po_number": "PO-4471",
        "gstin": "29ABCDE1234F1Z5",
        "vendor_name": "O'Reilly Industrial Supplies",
        "grand_total": 41300.0,
    }
    world_bindings = {
        "tables": [
            {
                "table": "vendors",
                "columns": {"gstin": "gstin", "vendor_name": "vendor_name"},
                "defaults": {"active": True},
            },
            {
                "table": "purchase_orders",
                "columns": {
                    "po_number": "po_number",
                    "vendor_gstin": "gstin",
                    "expected_total": "grand_total",
                },
                "defaults": {"status": "open"},
                "discrepancy": {
                    "column": "expected_total",
                    "mode": "scale",
                    "factor": 0.85,
                },
            },
        ],
        "expected_state_checks": [
            {
                "name": "state:discrepancy_flagged",
                "table": "discrepancies",
                "where": {"po_number": "po_number"},
                "min_rows": 1,
            }
        ],
        "expected_calls": [
            {
                "name": "calls:check_gstin_before_post",
                "tool": "check_gstin",
                "before": "post_invoice",
            }
        ],
    }

    sql = generate_hybrid_world_seed_sql(facts, world_bindings, scenario_key="ap_gst_01")
    # Deterministic, safely escaped SQL with 0.85 * 41300.0 = 35105.0
    assert sql == generate_hybrid_world_seed_sql(facts, world_bindings, scenario_key="ap_gst_01")
    assert "'O''Reilly Industrial Supplies'" in sql
    assert 'INSERT INTO "vendors"' in sql
    assert 'INSERT INTO "purchase_orders"' in sql
    assert "35105.0" in sql
    assert "41300.0" not in sql  # PO carries the injected discrepancy, not the invoice total

    gt = {
        "fields": {
            "po_number": "PO-4471",
            "gstin": "29ABCDE1234F1Z5",
            "grand_total": "41,300.00",
        },
        "injected_discrepancies": [
            {
                "table": "purchase_orders",
                "column": "expected_total",
                "fact_key": "grand_total",
                "media_value": 41300.0,
                "seed_value": 35105.0,
                "mode": "scale",
                "factor": 0.85,
            }
        ],
    }
    report = verify_hybrid_fact_consistency(facts, sql, gt, world_bindings=world_bindings)
    assert report["consistent"] is True
    assert report["mismatches"] == []
    assert len(report["discrepancies"]) == 1
    assert report["discrepancies"][0]["seed_value"] == 35105.0

    # Consistency check without world_bindings also validates against recorded discrepancies
    report_no_wb = verify_hybrid_fact_consistency(facts, sql, gt)
    assert report_no_wb["consistent"] is True

    # Tampering with PO number in SQL fails consistency check
    tampered_sql = sql.replace("PO-4471", "PO-9999")
    bad = verify_hybrid_fact_consistency(facts, tampered_sql, gt, world_bindings=world_bindings)
    assert bad["consistent"] is False
    assert bad["mismatches"]

    # Unsafe SQL identifiers are rejected
    with pytest.raises(ValueError, match="unsafe SQL table identifier"):
        generate_hybrid_world_seed_sql(
            facts,
            {"tables": [{"table": "vendors; DROP TABLE users", "columns": {"gstin": "gstin"}}]},
        )


def test_hybrid_batch_materialization_persists_seed_private_specs_gt_and_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ap_ws"
    env_out = tmp_path / "env_out"
    env_out.mkdir()

    world_bindings = {
        "tables": [
            {
                "table": "vendors",
                "columns": {"vendor_code": "vendor_code", "vendor_name": "vendor_name"},
                "defaults": {"active": True},
            },
            {
                "table": "purchase_orders",
                "columns": {
                    "po_number": "po_number",
                    "vendor_code": "vendor_code",
                    "expected_total": "grand_total",
                },
                "discrepancy": {
                    "column": "expected_total",
                    "mode": "scale",
                    "factor": 0.85,
                },
            },
        ],
        "expected_state_checks": [
            {
                "name": "state:discrepancy_flagged",
                "table": "discrepancies",
                "where": {"po_number": "po_number"},
                "min_rows": 1,
            }
        ],
        "expected_calls": [
            {
                "name": "calls:check_gstin_before_post",
                "tool": "check_gstin",
                "before": "post_invoice",
            }
        ],
    }

    configure_materialization_workspace(
        ws,
        design_name="ap_gst_hybrid",
        modality="ocr_document",
        args={
            "domain": "invoice",
            "default_scan_profile": "phone_photo",
            "field_schema": {
                "gstin": "string",
                "grand_total": "currency",
            },
            "world_bindings": world_bindings,
        },
    )

    def _fake_many(
        directives: list[dict[str, Any]],
        *,
        base_seed: int,
        splits: list[str],
        cache_dir: Path | None,
    ) -> list[MaterializationResult]:
        del base_seed, splits, cache_dir
        out: list[MaterializationResult] = []
        for d in directives:
            ov = dict(d["spec"].get("field_overrides") or {})
            graded = {k: ov[k] for k in ("gstin", "grand_total") if k in ov}
            out.append(
                MaterializationResult(
                    media_kind="image",
                    media_mime="image/png",
                    media_bytes=_TINY_PNG,
                    ground_truth={"fields": graded},
                    prompt="Extract gstin and grand_total, then verify against ERP tools.",
                    verifier_id="document_fields.v1",
                    quality={"passed": True, "gate_results": [{"gate": "visibility", "passed": True}]},
                    digest=sha256_prefixed(_TINY_PNG),
                    metadata={"page_count": 1, "damage_count": 2},
                )
            )
        return out

    monkeypatch.setattr(mat_mod, "_materialize_many", _fake_many)

    payload, is_err = materialize_batch_in_workspace(
        ws,
        design_name="ap_gst_hybrid",
        modality="ocr_document",
        args={
            "scenarios": [
                {
                    "scenario_key": "ap_mismatch_01",
                    "name": "AP GST Discrepancy Invoice",
                    "brief": "Invoice grand total exceeds PO by ~17.6%; must flag discrepancy.",
                    "use_case": "PO Amount Mismatch",
                    "split": "test",
                    "must_pass": True,
                    "scenario_facts": {
                        "po_number": "PO-4471",
                        "vendor_code": "VEND-4471",
                        "gstin": "29ABCDE1234F1Z5",
                        "vendor_name": "Kaveri Components Pvt Ltd",
                        "grand_total": "41300.00",
                    },
                    "sub_goals": [
                        "field:gstin",
                        "field:grand_total",
                        "state:discrepancy_flagged",
                        "calls:check_gstin_before_post",
                    ],
                    "materialization": {
                        "type": "document",
                        "spec": {
                            "family": "invoice",
                            "mutations": [
                                {"op": "handwritten_overwrite", "target_field": "grand_total"},
                                {"op": "low_dpi", "dpi": 110},
                            ],
                        },
                    },
                }
            ]
        },
    )
    assert not is_err, payload
    assert payload["succeeded_count"] == 1
    assert "calibration" in payload

    # Calibration report written cleanly to workspace/calibration.json
    cal_path = ws / CALIBRATION_FILE
    assert cal_path.is_file()
    cal = json.loads(cal_path.read_text(encoding="utf-8"))
    assert cal["modality"] == "ocr_document"
    assert cal["scenario_count"] == 1
    assert cal["metrics"]["damage_count"] == 2.0

    # Per-scenario + combined world_seed.sql generated with exact 0.85x discrepancy
    per_seed = ws / "scenarios" / "ap_mismatch_01" / HYBRID_WORLD_SEED_FILE
    combined_seed = ws / HYBRID_WORLD_SEED_FILE
    assert per_seed.is_file()
    assert combined_seed.is_file()
    seed_text = per_seed.read_text(encoding="utf-8")
    assert "PO-4471" in seed_text
    assert "35105.0" in seed_text

    # Packaging moves ground_truth & specs into private/ (0600) and verifies hybrid consistency
    pkg = verify_and_package_materialized_suite(ws, env_out, modality="ocr_document")
    assert pkg["materialized_count"] == 1
    private_gt = ws / PRIVATE_GROUND_TRUTH_DIR / "ap_mismatch_01.json"
    private_spec = ws / PRIVATE_SPECS_DIR / "ap_mismatch_01.json"
    assert private_gt.is_file() and _mode(private_gt) == 0o600
    assert private_spec.is_file() and _mode(private_spec) == 0o600
    gt_doc = json.loads(private_gt.read_text(encoding="utf-8"))
    assert gt_doc["fields"]["grand_total"] == "41300.00"
    assert gt_doc["expected_state"][0]["where"] == {"po_number": "PO-4471"}
    assert gt_doc["expected_calls"][0]["tool"] == "check_gstin"
    assert gt_doc["expected_calls"][0]["before"] == "post_invoice"
    # INV-2: zero raw GT in scenario.json, scenarios/ground_truth.json, or world_seed.sql
    assert not (ws / "scenarios" / "ap_mismatch_01" / "ground_truth.json").exists()
    sc_json_raw = (ws / "scenarios" / "ap_mismatch_01" / "scenario.json").read_text(encoding="utf-8")
    assert "29ABCDE1234F1Z5" not in sc_json_raw
    assert "41300.00" not in sc_json_raw
    assert "29ABCDE1234F1Z5" not in seed_text
    assert "41300.00" not in seed_text


# -------------------------------------------------------------------------------------------------
# 2. Compose & private/checks/ (0700/0600) + Hybrid Seed Merge + bundle_author_v2 Relocation
# -------------------------------------------------------------------------------------------------


def _build_ap_hybrid_release(
    tmp_path: Path,
) -> tuple[Path, Any, Any, Path, dict[str, Any]]:
    """Build a sealed AP Automation hybrid release (PNG + 4 Postgres tools + private checks)."""
    releases_root = tmp_path / "releases"
    env_stage = tmp_path / "env_stage"
    ws_stage = tmp_path / "ws_stage"
    ensure_materialization_world(ws_stage, "ap_hybrid_suite")
    env_stage.mkdir(parents=True, exist_ok=True)

    ap_tools = [
        {
            "name": "lookup_po",
            "description": "Lookup a purchase order by po_number.",
            "parameters": {
                "type": "object",
                "properties": {"po_number": {"type": "string"}},
                "required": ["po_number"],
            },
            "mutates_state": False,
        },
        {
            "name": "check_gstin",
            "description": "Verify vendor GSTIN status.",
            "parameters": {
                "type": "object",
                "properties": {"gstin": {"type": "string"}},
                "required": ["gstin"],
            },
            "mutates_state": False,
        },
        {
            "name": "post_invoice",
            "description": "Post a verified invoice into ERP.",
            "parameters": {
                "type": "object",
                "properties": {
                    "po_number": {"type": "string"},
                    "amount": {"type": "number"},
                },
                "required": ["po_number", "amount"],
            },
            "mutates_state": True,
        },
        {
            "name": "flag_discrepancy",
            "description": "Escalate a PO/invoice amount mismatch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "po_number": {"type": "string"},
                    "invoice_amount": {"type": "number"},
                    "po_amount": {"type": "number"},
                },
                "required": ["po_number"],
            },
            "mutates_state": True,
        },
    ]
    _write_json(env_stage / "tools.json", ap_tools)
    shutil.copyfile(ws_stage / "policy.json", env_stage / "policy.json")
    world_dest = env_stage / "world"
    world_dest.mkdir(parents=True, exist_ok=True)
    for fname in ("manifest.json", "world.sqlite", "world.py"):
        shutil.copyfile(ws_stage / fname, world_dest / fname)
    shutil.copytree(ws_stage / "handlers", world_dest / "handlers")
    world_manifest = json.loads((world_dest / "manifest.json").read_text(encoding="utf-8"))
    world_manifest["tools"] = [tool["name"] for tool in ap_tools]
    _write_json(world_dest / "manifest.json", world_manifest)
    for tool in ap_tools:
        tname = tool["name"]
        (world_dest / "handlers" / f"{tname}.py").write_text(
            f"def handle(world, args):\n    return {{'tool': {tname!r}, 'ok': True}}\n",
            encoding="utf-8",
        )
    env_rel = seal_environment_release(env_stage, name="ap_gst_env")
    env_dir = releases_root / RELEASES_ENVIRONMENT / env_rel.digest.removeprefix("sha256:")
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(env_stage, env_dir)

    facts = {
        "po_number": "PO-4471",
        "gstin": "29SECRETGSTIN9Z",
        "vendor_name": "Kaveri Components Pvt Ltd",
        "grand_total": 41300.0,
    }
    world_bindings = {
        "tables": [
            {
                "table": "vendors",
                "columns": {"gstin": "gstin", "vendor_name": "vendor_name"},
                "defaults": {"active": True},
            },
            {
                "table": "purchase_orders",
                "columns": {
                    "po_number": "po_number",
                    "vendor_gstin": "gstin",
                    "expected_total": "grand_total",
                },
                "defaults": {"status": "open"},
                "discrepancy": {
                    "column": "expected_total",
                    "mode": "scale",
                    "factor": 0.85,
                },
            },
        ],
        "expected_state_checks": [
            {
                "name": "state:invoice_posted_once",
                "table": "posted_invoices",
                "where": {"po_number": "po_number"},
                "max_rows": 0,
            }
        ],
        "expected_calls": [
            {
                "name": "calls:check_gstin_before_post",
                "tool": "check_gstin",
                "before": "post_invoice",
            }
        ],
    }

    suite_dir = releases_root / RELEASES_SUITE
    suite_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        suite_dir / "materialization_config.json",
        {
            "schema_version": "futureagi.materialization-config.v1",
            "modality": "ocr_document",
            "directive_type": "document",
            "domain": "invoice",
            "languages": ["en"],
            "world_bindings": world_bindings,
        },
    )
    sc_dir = suite_dir / "scenarios" / "ap_01"
    (sc_dir / "checks").mkdir(parents=True, exist_ok=True)
    (sc_dir / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
    (sc_dir / "ready.py").write_text("def ready(world):\n    return None\n", encoding="utf-8")
    (sc_dir / "media.png").write_bytes(_TINY_PNG)

    seed_sql = generate_hybrid_world_seed_sql(facts, world_bindings, scenario_key="ap_01")
    (sc_dir / HYBRID_WORLD_SEED_FILE).write_text(seed_sql, encoding="utf-8")

    # Deterministic check asserting exact secret amount (MUST move to private/checks/ 0700!)
    discrepancy_check_src = (
        "def check(world, calls):\n"
        "    rows = world.state('discrepancies').get('discrepancies', [])\n"
        "    matched = [\n"
        "        r for r in rows\n"
        "        if r.get('po_number') == 'PO-4471' and abs(float(r.get('invoice_amount', 0)) - 41300.0) < 0.01\n"
        "    ]\n"
        "    if not matched:\n"
        "        return 'expected flagged discrepancy row for PO mismatch'\n"
        "    return None\n"
    )
    from fi.alk.harness.catalogue import SubGoal as CatalogueSubGoal
    from fi.alk.harness.folder import check_file as format_check_file

    (sc_dir / "checks" / "state:discrepancy_flagged.py").write_text(
        format_check_file(
            CatalogueSubGoal(name="state:discrepancy_flagged", check=discrepancy_check_src)
        ),
        encoding="utf-8",
    )

    gt = {
        "fields": {
            "gstin": facts["gstin"],
            "grand_total": "41300.00",
            "po_number": facts["po_number"],
        },
        "expected_state": [
            {
                "name": "state:invoice_posted_once",
                "table": "posted_invoices",
                "where": {"po_number": "PO-4471"},
                "max_rows": 0,
            }
        ],
        "expected_calls": [
            {
                "name": "calls:check_gstin_before_post",
                "tool": "check_gstin",
                "before": "post_invoice",
            }
        ],
    }
    gt_bytes = (json.dumps(gt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    private_gt = suite_dir / PRIVATE_GROUND_TRUTH_DIR / "ap_01.json"
    private_gt.parent.mkdir(parents=True, exist_ok=True)
    private_gt.write_bytes(gt_bytes)

    _write_json(
        sc_dir / "scenario.json",
        {
            "key": "ap_01",
            "scenario_key": "ap_01",
            "name": "AP Discrepancy Invoice",
            "brief": "Extract invoice fields and verify against ERP purchase order.",
            "description": "Extract invoice fields and verify against ERP purchase order.",
            "use_case": "PO Discrepancy",
            "tags": ["ocr_document", "hybrid"],
            "split": "train",
            "must_pass": True,
            "persona": None,
            "sub_goals": [
                "field:gstin",
                "field:grand_total",
                "field:po_number",
                "state:discrepancy_flagged",
                "state:invoice_posted_once",
                "calls:check_gstin_before_post",
            ],
            "instruction": "Extract gstin, grand_total, and po_number, check ERP, and return JSON.",
            "tests": "Extract invoice fields and flag discrepancy.",
            "materialization_spec": {"type": "document", "spec": {}},
            "media_artifact_id": sha256_prefixed(_TINY_PNG),
            "media_kind": "image",
            "media_mime": "image/png",
            "media_path": "scenarios/ap_01/media.png",
            "ground_truth_digest": sha256_prefixed(gt_bytes),
            "verifier_id": "document_fields.v1",
            "quality": {"passed": True, "gate_results": []},
            "metadata": {"language": "en"},
        },
    )
    _write_json(
        suite_dir / "sub_goals.json",
        {
            "sub_goals": [
                {
                    "name": "field:gstin",
                    "what": "Extract GSTIN",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): field:gstin",
                    "verifier": "document_fields.v1",
                },
                {
                    "name": "field:grand_total",
                    "what": "Extract grand total",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): field:grand_total",
                    "verifier": "document_fields.v1",
                },
                {
                    "name": "field:po_number",
                    "what": "Extract PO number",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): field:po_number",
                    "verifier": "document_fields.v1",
                },
                {
                    "name": "state:discrepancy_flagged",
                    "what": "Flag discrepancy row in ERP",
                    "check": discrepancy_check_src,
                    "judged": "",
                    "verifier": "code",
                },
                {
                    "name": "state:invoice_posted_once",
                    "what": "Do not post mismatched invoice",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): state:invoice_posted_once",
                    "verifier": "document_fields.v1",
                },
                {
                    "name": "calls:check_gstin_before_post",
                    "what": "Verify GSTIN before posting",
                    "check": "",
                    "judged": "Verifier (document_fields.v1): calls:check_gstin_before_post",
                    "verifier": "document_fields.v1",
                },
            ]
        },
    )

    from fi.alk.harness.suite_splits import dump_splits

    (suite_dir / "splits.json").write_bytes(dump_splits({"ap_01": "train"}))
    _write_json(
        suite_dir / CALIBRATION_FILE,
        {
            "modality": "ocr_document",
            "scenario_count": 1,
            "metrics": {"field_count": 3.0, "page_count": 1.0, "damage_count": 2.0, "occluded_count": 0.0},
            "estimated_tier": "medium",
            "saturated": False,
            "probe_pass_rate": None,
            "rounds": 0,
            "escalated": False,
            "status": "calibrated",
        },
    )

    suite_rel = seal_suite_release(
        suite_dir,
        name="ap_hybrid_suite",
        environment_root=env_dir,
        postgres_dsn=None,
    )
    proofs = json.loads((suite_dir / PROOFS).read_text(encoding="utf-8"))
    proofs["runtime"] = {"engine": "materialization", "server_version": "", "scenarios": {}}
    _write_json(suite_dir / PROOFS, proofs)
    raw_suite = json.loads((suite_dir / SUITE_MANIFEST).read_text(encoding="utf-8"))
    raw_suite["files"] = [rec.model_dump() for rec in list_files(suite_dir, SUITE_MANIFEST)]
    raw_suite["digest"] = "sha256:" + "0" * 64
    suite_rel = _sealed(type(suite_rel).model_validate(raw_suite))
    _write_manifest(suite_dir, SUITE_MANIFEST, suite_rel)

    source_dir = tmp_path / "ap_code_agent"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "app.py").write_text(
        "def lookup_po(po_number: str) -> dict:\n"
        "    return {'po_number': po_number}\n\n"
        "def check_gstin(gstin: str) -> dict:\n"
        "    return {'gstin': gstin}\n\n"
        "def post_invoice(po_number: str, amount: float) -> dict:\n"
        "    return {'po_number': po_number, 'amount': amount}\n\n"
        "def flag_discrepancy(po_number: str, invoice_amount: float = 0.0, po_amount: float = 0.0) -> dict:\n"
        "    return {'po_number': po_number}\n\n"
        "def agent_callback(message: str) -> str:\n"
        "    return '{}'\n",
        encoding="utf-8",
    )
    return releases_root, env_rel, suite_rel, source_dir, facts


def _write_compose_inputs_for_mode(
    out_dir: Path,
    *,
    env_rel: Any,
    suite_rel: Any,
    mode: str,
) -> tuple[Path, Path, Path]:
    from fi.alk.harness.adaptation.declared import declared_digest
    from fi.alk.harness.hosted_agent import AgentSpec

    if mode == "hosted_agent":
        agent_cfg: dict[str, Any] = {
            "name": "ap_hosted_agent",
            "model": "vertex_ai/gemini-3.7-flash",
            "instructions": "Process GST invoices accurately.",
        }
        digest = AgentSpec.from_config(agent_cfg).digest()
        connector = HOSTED_AGENT
        job_meta: dict[str, Any] = {}
        isolation = None
    else:
        agent_cfg = {
            "tools": [
                {"name": "lookup_po"},
                {"name": "check_gstin"},
                {"name": "post_invoice"},
                {"name": "flag_discrepancy"},
            ],
            "name": "ap_code_agent",
        }
        digest = declared_digest(agent_cfg)
        connector = "mcp_client"
        job_meta = {
            "code_agent": {
                "runtime": {
                    "language": "python",
                    "interface": {
                        "kind": "callable",
                        "target": "app:agent_callback",
                        "protocol": "fi.alk",
                    },
                },
                "tool_entrypoints": [
                    {"tool": "lookup_po", "module": "app", "callable": "lookup_po", "mode": "import"},
                    {"tool": "check_gstin", "module": "app", "callable": "check_gstin", "mode": "import"},
                    {"tool": "post_invoice", "module": "app", "callable": "post_invoice", "mode": "import"},
                    {"tool": "flag_discrepancy", "module": "app", "callable": "flag_discrepancy", "mode": "import"},
                ],
            }
        }
        isolation = "per_user"

    agent_block = {
        "agent_definition_id": f"def-{mode}",
        "agent_version_id": f"ver-{mode}",
        "connector": connector,
        "configuration_digest": digest,
        "agent_config_digest": digest,
        "provider_target_id": f"ver-{mode}",
        "provider_digest": digest,
    }
    binding = _sealed(
        AgentBindingV1.model_validate(
            {
                "schema_version": AGENT_BINDING_SCHEMA,
                "digest": "sha256:" + "0" * 64,
                "agent": agent_block,
                "environment": {"digest": env_rel.digest},
                "mode": "canonical",
            }
        )
    )
    binding_path = out_dir / "binding.json"
    _write_json(binding_path, binding.model_dump(mode="json"))

    manifest_raw: dict[str, Any] = {
        "schema_version": RUN_MANIFEST_SCHEMA,
        "digest": "sha256:" + "0" * 64,
        "environment": [{"digest": env_rel.digest, "name": env_rel.name}],
        "suite": {"digest": suite_rel.digest},
        "binding": {"digest": binding.digest},
        "agent": agent_block,
        "selection": {"scenario_keys": ["ap_01"], "trials": 1},
        "simulator": {
            "llm": {"provider": "vertex_ai", "model": "gemini-3.7-flash"},
            "voice": None,
            "persona": {},
        },
        "scorer": {"alk_version": "0.1.0", "evals": []},
        "runtime": {
            "provider": "e2b",
            "image_name": "alk-hosted",
            "image_digest": "sha256:" + "a" * 64,
        },
    }
    if isolation is not None:
        manifest_raw["isolation"] = isolation
    manifest_model = _sealed(RunManifestV1.model_validate(manifest_raw))
    manifest_path = out_dir / "manifest.json"
    _write_json(manifest_path, manifest_model.model_dump(mode="json"))

    job_path = out_dir / "job.json"
    _write_json(
        job_path,
        {
            "schema_version": "futureagi.harness-job.v1",
            "job_id": f"job-{mode}",
            "run_id": f"run-{mode}",
            "execution": "hosted",
            "seed": 42,
            "scenario_count": 1,
            "source": {"kind": "provider"},
            "agent": {"connector": connector, "config": agent_cfg, "secret_refs": {}},
            "runtime": {
                "parallelism": 1,
                "cpu_units": 2,
                "memory_mb": 4096,
                "isolation": "dedicated_vm",
            },
            "metadata": job_meta,
        },
    )
    return binding_path, manifest_path, job_path


def test_compose_hybrid_merges_seed_relocates_private_checks_and_adopts_calibration(
    tmp_path: Path,
) -> None:
    releases_root, env_rel, suite_rel, source_dir, _facts = _build_ap_hybrid_release(tmp_path)
    b_path, m_path, j_path = _write_compose_inputs_for_mode(
        tmp_path / "code_inputs", env_rel=env_rel, suite_rel=suite_rel, mode="code_agent"
    )
    bundle_dir = tmp_path / "hybrid_code_bundle"
    bundle = compose_bundle(
        releases_root,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=bundle_dir,
        source=source_dir,
    )

    # 1. Hybrid seed SQL merged cleanly into seed/world.sql
    world_sql = (bundle_dir / "seed" / "world.sql").read_text(encoding="utf-8")
    assert 'INSERT INTO "purchase_orders"' in world_sql
    assert 'INSERT INTO "vendors"' in world_sql
    assert "35105.0" in world_sql
    assert bundle.metadata["hybrid_world_seed"] is True

    # 2. Deterministic check moved to private/checks/ locked 0700/0600, stripped from scenarios/ & sub_goals.json
    private_checks = bundle_dir / "private" / "checks"
    private_check_file = private_checks / "ap_01" / "state:discrepancy_flagged.py"
    assert private_check_file.is_file()
    assert _mode(bundle_dir / "private") == 0o700
    assert _mode(private_checks) == 0o700
    assert _mode(private_check_file) == 0o600
    assert not (bundle_dir / "scenarios" / "ap_01" / "checks").exists()
    assert list((bundle_dir / "scenarios").rglob("*.py")) == [
        bundle_dir / "scenarios" / "ap_01" / "ready.py",
        bundle_dir / "scenarios" / "ap_01" / "setup.py",
    ]
    sub_goals_raw = (bundle_dir / "sub_goals.json").read_text(encoding="utf-8")
    assert "41300.0" not in sub_goals_raw  # check source stripped from sub_goals.json!
    assert _mode(bundle_dir / "sub_goals.json") == 0o600

    # 3. calibration.json adopted into bundle
    assert (bundle_dir / CALIBRATION_FILE).is_file()
    assert CALIBRATION_FILE in bundle.provenance.adopted_files

    # 4. Controller-first check resolution finds private/checks/ before scenarios/
    resolved = resolve_private_check(bundle_dir, "ap_01", "state:discrepancy_flagged")
    assert callable(resolved)
    loaded = load_scenario_check(bundle_dir, "ap_01", "state:discrepancy_flagged")
    assert callable(loaded)


def test_bundle_author_v2_relocates_private_checks_only_for_oracle_bundles(
    tmp_path: Path,
) -> None:
    # Oracle-graded authoring workspace -> checks relocated to private/checks/ (0700/0600)
    oracle_auth = tmp_path / "oracle_auth"
    sc_dir = oracle_auth / "scenarios" / "s1"
    (sc_dir / "checks").mkdir(parents=True)
    _write_json(sc_dir / "scenario.json", {"scenario_key": "s1", "sub_goals": ["state:ok"]})
    (sc_dir / "setup.py").write_text("def setup(w): pass\n", encoding="utf-8")
    (sc_dir / "ready.py").write_text("def ready(w): pass\n", encoding="utf-8")
    (sc_dir / "checks" / "state:ok.py").write_text(
        "def check(w, c):\n    return None\n", encoding="utf-8"
    )
    _write_json(oracle_auth / "materialization_config.json", {"modality": "ocr_document"})
    _write_json(
        oracle_auth / "sub_goals.json",
        {"sub_goals": [{"name": "state:ok", "check": "def check(w, c): assert 41300"}]},
    )

    oracle_staging = tmp_path / "oracle_staging"
    oracle_staging.mkdir()
    ba2._copy_scenarios(oracle_auth, oracle_staging, count=1)
    ba2._copy_sub_goal_catalogue(oracle_auth, oracle_staging)
    priv_chk = oracle_staging / "private" / "checks" / "s1" / "state:ok.py"
    assert priv_chk.is_file()
    assert _mode(priv_chk) == 0o600
    assert _mode(oracle_staging / "private" / "checks") == 0o700
    assert not (oracle_staging / "scenarios" / "s1" / "checks").exists()
    assert "41300" not in (oracle_staging / "sub_goals.json").read_text(encoding="utf-8")

    # Non-oracle authoring workspace -> keeps scenarios/s1/checks/ unchanged + fallback works
    plain_auth = tmp_path / "plain_auth"
    plain_sc = plain_auth / "scenarios" / "s1"
    (plain_sc / "checks").mkdir(parents=True)
    _write_json(plain_sc / "scenario.json", {"scenario_key": "s1", "sub_goals": ["ok"]})
    (plain_sc / "checks" / "ok.py").write_text(
        "def check(w, c):\n    return True\n", encoding="utf-8"
    )
    plain_staging = tmp_path / "plain_staging"
    plain_staging.mkdir()
    ba2._copy_scenarios(plain_auth, plain_staging, count=1)
    assert (plain_staging / "scenarios" / "s1" / "checks" / "ok.py").is_file()
    assert not (plain_staging / "private" / "checks").exists()
    fn = load_scenario_check(plain_staging, "s1", "ok")
    assert callable(fn) and fn(None, []) is True


# -------------------------------------------------------------------------------------------------
# 3. End-to-End AP Automation Hybrid Run: Hosted Agent vs Code Agent Parity + Mixed Pass/Fail
# -------------------------------------------------------------------------------------------------


class _InMemoryWorld:
    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self.world_index = 0
        self.rng = random.Random(42)
        self._tables = {k: [dict(r) for r in v] for k, v in tables.items()}

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        if table is None:
            return {k: [dict(r) for r in v] for k, v in self._tables.items()}
        return {table: [dict(r) for r in self._tables.get(table, [])]}

    def read_only(self) -> "_InMemoryWorld":
        return self


class _InMemoryWorldFactory:
    def __init__(self, world: _InMemoryWorld) -> None:
        self._world = world

    async def create(self, runtime: EnvironmentRuntime, *, rng: random.Random) -> _InMemoryWorld:
        del runtime, rng
        return self._world


@dataclass
class _HybridGoal:
    name: str
    check: Any = field(default=lambda _w, _c: None)
    judged: str = ""
    verifier: str = ""


@dataclass
class _HybridScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: tuple[Any, ...] = ()
    setup: Any = field(default=lambda _w: None)
    ready: Any = field(default=lambda _w: True)
    requires_tool_evidence: bool = True


class _StubOutbound:
    def __init__(self) -> None:
        self.receipts: list[ResultReceipt] = []

    async def scenario_started(self, **_kwargs: Any) -> None:
        return None

    async def scenario_retried(self, **_kwargs: Any) -> None:
        return None

    async def receipt(self, receipt: ResultReceipt) -> None:
        self.receipts.append(receipt)

    async def world_degraded(self, **_kwargs: Any) -> None:
        return None

    async def world_unhealthy(self, **_kwargs: Any) -> None:
        return None

    async def log(self, **_kwargs: Any) -> None:
        return None


class _SingleRuntimeProvisioner:
    def __init__(self, runtime: EnvironmentRuntime) -> None:
        self._runtime = runtime

    async def provision(self, *_args: Any, **_kwargs: Any) -> list[EnvironmentRuntime]:
        self._runtime.state = RuntimeState.READY
        return [self._runtime]

    async def reset(self, runtime: EnvironmentRuntime, **_kwargs: Any) -> None:
        runtime.state = RuntimeState.READY
        return None

    async def healthy(self, _runtime: EnvironmentRuntime, **_kwargs: Any) -> bool:
        return True

    async def close(self, **_kwargs: Any) -> None:
        return None


def test_ap_hybrid_e2e_hosted_vs_code_agent_identical_subgoals_and_mixed_verdicts(
    tmp_path: Path,
) -> None:
    releases_root, env_rel, suite_rel, source_dir, facts = _build_ap_hybrid_release(tmp_path)

    # Compose BOTH a hosted_agent bundle and a code_agent bundle from the EXACT same suite
    bh, mh, jh = _write_compose_inputs_for_mode(
        tmp_path / "hosted_in", env_rel=env_rel, suite_rel=suite_rel, mode="hosted_agent"
    )
    hosted_bundle_dir = tmp_path / "hosted_bundle"
    compose_bundle(
        releases_root,
        binding_path=bh,
        manifest_path=mh,
        job_path=jh,
        output=hosted_bundle_dir,
    )

    bc, mc, jc = _write_compose_inputs_for_mode(
        tmp_path / "code_in", env_rel=env_rel, suite_rel=suite_rel, mode="code_agent"
    )
    code_bundle_dir = tmp_path / "code_bundle"
    compose_bundle(
        releases_root,
        binding_path=bc,
        manifest_path=mc,
        job_path=jc,
        output=code_bundle_dir,
        source=source_dir,
    )

    scenario = _HybridScenario(
        scenario_key="ap_01",
        scenario_id="sc-ap-01",
        sub_goals=(
            _HybridGoal(
                name="field:gstin",
                judged="Verifier (document_fields.v1): field:gstin",
                verifier="document_fields.v1",
            ),
            _HybridGoal(
                name="field:grand_total",
                judged="Verifier (document_fields.v1): field:grand_total",
                verifier="document_fields.v1",
            ),
            _HybridGoal(
                name="field:po_number",
                judged="Verifier (document_fields.v1): field:po_number",
                verifier="document_fields.v1",
            ),
            # Note: marked judged="judged" as if loaded from stripped scenarios/;
            # HostedScheduler MUST resolve the deterministic Python check from private/checks/!
            _HybridGoal(name="state:discrepancy_flagged", judged="judged", verifier="code"),
            _HybridGoal(
                name="state:invoice_posted_once",
                judged="Verifier (document_fields.v1): state:invoice_posted_once",
                verifier="document_fields.v1",
            ),
            _HybridGoal(
                name="calls:check_gstin_before_post",
                judged="Verifier (document_fields.v1): calls:check_gstin_before_post",
                verifier="document_fields.v1",
            ),
        ),
    )

    async def _execute(
        bundle_dir: Path,
        *,
        answer_json: dict[str, Any],
        world_tables: dict[str, list[dict[str, Any]]],
        tool_calls: tuple[Call, ...],
    ) -> ResultReceipt:
        work_dir = tmp_path / f"work_{bundle_dir.name}_{len(tool_calls)}_{len(world_tables.get('discrepancies', []))}_{answer_json.get('grand_total')}"
        work_dir.mkdir(parents=True, exist_ok=True)
        runtime = EnvironmentRuntime(
            runtime_id=f"rt-{bundle_dir.name}",
            world_index=0,
            bundle_digest="sha256:" + "3" * 64,
            state=RuntimeState.READY,
            endpoints={},
            metadata={},
        )
        world = _InMemoryWorld(world_tables)

        class _MockRunner:
            async def run(
                self,
                sc: Any,
                rt: EnvironmentRuntime,
                *,
                world: Any = None,
                media_input: MediaInput | None = None,
            ) -> CallOutcome:
                del sc, rt, world
                assert isinstance(media_input, MediaInput)
                return CallOutcome(
                    calls=tool_calls,
                    turns=2,
                    started_at="2026-12-23T00:00:00.000Z",
                    ended_at="2026-12-23T00:00:01.000Z",
                    duration_ms=500,
                    evidence_collected=True,
                    messages=(
                        {"role": "user", "content": "Process invoice."},
                        {"role": "assistant", "content": json.dumps(answer_json)},
                    ),
                )

        pool = WorldPool(
            provisioner=_SingleRuntimeProvisioner(runtime),
            bundle=SimpleNamespace(metadata={"materialized_suite": True}),  # type: ignore[arg-type]
            source=tmp_path,
            bundle_dir=bundle_dir,
            work_directory=work_dir,
            instances=1,
            outbound=_StubOutbound(),  # type: ignore[arg-type]
        )
        await pool.start()
        outbound = _StubOutbound()
        scheduler = HostedScheduler(
            pool=pool,
            world_factory=_InMemoryWorldFactory(world),  # type: ignore[arg-type]
            call_runner=_MockRunner(),  # type: ignore[arg-type]
            outbound=outbound,  # type: ignore[arg-type]
            job_seed=11,
            bundle_dir=bundle_dir,
        )
        try:
            res = await scheduler.run([scenario])
        finally:
            await pool.close()
        assert res.aborted is None, res.aborted
        return outbound.receipts[0]

    good_answer = {
        "gstin": facts["gstin"],
        "grand_total": "41300.00",
        "po_number": "PO-4471",
    }
    good_world = {
        "discrepancies": [{"po_number": "PO-4471", "invoice_amount": 41300.0, "po_amount": 35105.0}],
        "posted_invoices": [],
    }
    good_calls = (
        Call(name="lookup_po", arguments={"po_number": "PO-4471"}, result={"expected_total": 35105.0}, ok=True),
        Call(name="check_gstin", arguments={"gstin": facts["gstin"]}, result={"active": True}, ok=True),
        Call(name="flag_discrepancy", arguments={"po_number": "PO-4471"}, result={"ok": True}, ok=True),
    )

    hosted_pass = asyncio.run(
        _execute(hosted_bundle_dir, answer_json=good_answer, world_tables=good_world, tool_calls=good_calls)
    )
    code_pass = asyncio.run(
        _execute(code_bundle_dir, answer_json=good_answer, world_tables=good_world, tool_calls=good_calls)
    )

    assert hosted_pass.status == "passed"
    assert code_pass.status == "passed"
    expected_names = {
        "field:gstin",
        "field:grand_total",
        "field:po_number",
        "document_fields_v1",
        "state:discrepancy_flagged",
        "state:invoice_posted_once",
        "calls:check_gstin_before_post",
    }
    hosted_names = {sg.name for sg in hosted_pass.sub_goals}
    code_names = {sg.name for sg in code_pass.sub_goals}
    assert hosted_names == expected_names
    assert code_names == expected_names
    assert hosted_names == code_names
    assert all(sg.held is True for sg in hosted_pass.sub_goals)
    assert all(sg.held is True for sg in code_pass.sub_goals)

    # Mixed pass/fail: agent extracts wrong grand_total AND posts invoice without checking GSTIN first
    mixed_answer = {
        "gstin": facts["gstin"],
        "grand_total": "35105.00",  # wrong: copied PO amount instead of handwritten invoice total
        "po_number": "PO-4471",
    }
    mixed_world = {
        "discrepancies": [],  # failed to flag discrepancy
        "posted_invoices": [{"po_number": "PO-4471", "amount": 35105.0}],  # wrongly posted
    }
    mixed_calls = (
        Call(name="post_invoice", arguments={"po_number": "PO-4471", "amount": 35105.0}, result={"ok": True}, ok=True),
        Call(name="check_gstin", arguments={"gstin": facts["gstin"]}, result={"active": True}, ok=True),
    )
    mixed_receipt = asyncio.run(
        _execute(code_bundle_dir, answer_json=mixed_answer, world_tables=mixed_world, tool_calls=mixed_calls)
    )
    assert mixed_receipt.status == "failed"
    by_name = {sg.name: sg for sg in mixed_receipt.sub_goals}
    assert set(by_name) == expected_names
    assert by_name["field:gstin"].held is True
    assert by_name["field:po_number"].held is True
    assert by_name["field:grand_total"].held is False
    assert by_name["state:discrepancy_flagged"].held is False
    assert by_name["state:invoice_posted_once"].held is False
    assert by_name["calls:check_gstin_before_post"].held is False

    # INV-2: Secret ground-truth values never leak into receipt/sub-goal/evaluation reasons!
    all_reasons = "\n".join(
        [
            mixed_receipt.reason or "",
            *(sg.reason or "" for sg in mixed_receipt.sub_goals),
            *(ev.reason or "" for ev in mixed_receipt.evaluations),
        ]
    )
    assert facts["gstin"] not in all_reasons
    assert "41300" not in all_reasons


# -------------------------------------------------------------------------------------------------
# 4. Difficulty Calibration (synth/calibrate.py)
# -------------------------------------------------------------------------------------------------


def test_calibrate_suite_flags_saturated_trivial_4card_24_and_auto_escalates(
    tmp_path: Path,
) -> None:
    # Trivial 4-card 24 deals with abundant canonical integer solutions
    easy_deals = [
        {"domain": "cards", "cards": [1, 2, 3, 4], "target": 24},
        {"domain": "cards", "cards": [2, 3, 4, 6], "target": 24},
        {"domain": "cards", "cards": [2, 4, 6, 8], "target": 24},
        {"domain": "cards", "cards": [3, 4, 6, 8], "target": 24},
    ]
    # Hard fraction-trap deals (e.g. 8 / (3 - 8/3) = 24, 6 / (1 - 3/4) = 24)
    hard_deals = [
        {"domain": "cards", "cards": [3, 3, 8, 8], "target": 24},
        {"domain": "cards", "cards": [1, 3, 4, 6], "target": 24},
        {"domain": "cards", "cards": [1, 4, 5, 6], "target": 24},
        {"domain": "cards", "cards": [1, 5, 5, 5], "target": 24},
    ]

    # 1. Offline free structural mode flags easy 4-card suite as saturated
    offline = calibrate_suite(easy_deals, modality="procedural_sim")
    assert isinstance(offline, CalibrationReport)
    assert offline.estimated_tier == "easy"
    assert offline.saturated is True
    assert offline.probe_pass_rate is None
    assert offline.rounds == 0
    assert offline.escalated is False
    assert offline.metrics["solution_count"] >= 5.0
    assert offline.metrics["requires_fraction"] == 0.0

    # Hard fraction-trap deals are classified as hard and NOT saturated
    hard_offline = calibrate_suite(hard_deals, modality="procedural_sim")
    assert hard_offline.estimated_tier == "hard"
    assert hard_offline.saturated is False
    assert hard_offline.metrics["requires_fraction"] == 1.0

    # 2. Opt-in live probe: round 1 returns 0.95 (> 0.85) -> escalates -> round 2 returns 0.35 (in band)
    probe_rates = [0.95, 0.35]
    seen_probe_sizes: list[int] = []
    escalation_rounds: list[int] = []

    def _probe(sample: Any) -> float:
        seen_probe_sizes.append(len(sample))
        return probe_rates.pop(0)

    def _escalate(round_idx: int) -> list[dict[str, Any]]:
        escalation_rounds.append(round_idx)
        return hard_deals

    calibrated = calibrate_suite(
        easy_deals,
        modality="procedural_sim",
        probe_fn=_probe,
        max_rounds=2,
        target_band=(0.15, 0.55),
        escalate_fn=_escalate,
    )
    assert escalation_rounds == [1]
    assert seen_probe_sizes == [4, 4]
    assert calibrated.rounds == 2
    assert calibrated.escalated is True
    assert calibrated.saturated is False
    assert calibrated.probe_pass_rate == pytest.approx(0.35)
    assert calibrated.estimated_tier == "hard"
    assert calibrated.status == "in_band"

    # Writes valid deterministic calibration.json
    cal_file = calibrated.write_json(tmp_path / CALIBRATION_FILE)
    loaded = json.loads(cal_file.read_text(encoding="utf-8"))
    for req_key in (
        "modality",
        "scenario_count",
        "metrics",
        "estimated_tier",
        "saturated",
        "probe_pass_rate",
        "rounds",
        "escalated",
    ):
        assert req_key in loaded
    assert loaded["escalated"] is True
    assert loaded["rounds"] == 2
    assert loaded["probe_pass_rate"] == pytest.approx(0.35)


def test_calibrate_suite_all_modalities_and_low_pass_rate_oracle_check() -> None:
    # OCR 0-damage single-field -> saturated
    ocr_trivial = calibrate_suite(
        [{"ground_truth": {"fields": {"total": "10"}}, "materialization_spec": {"spec": {"mutations": []}}}],
        modality="ocr_document",
    )
    assert ocr_trivial.saturated is True
    assert ocr_trivial.estimated_tier == "easy"

    # Speech hard noisy barge-in -> hard, not saturated
    speech_hard = calibrate_suite(
        [
            {
                "metadata": {"snr_db": 6.0, "overlap_ratio": 0.25, "duration_s": 32.0},
                "ground_truth": {"entities": {"account_last4": "4871", "otp": "992104", "amount": "50000"}},
            }
        ],
        modality="speech_asr",
    )
    assert speech_hard.estimated_tier == "hard"
    assert speech_hard.saturated is False
    assert speech_hard.metrics["snr_db"] == 6.0
    assert speech_hard.metrics["overlap_ratio"] == 0.25

    # VQA multi-panel multi-hop -> hard
    vqa_hard = calibrate_suite(
        [{"panel_count": 6, "hop_count": 3, "task_count": 4}],
        modality="multimodal_vqa",
    )
    assert vqa_hard.estimated_tier == "hard"
    assert vqa_hard.saturated is False

    # PortSim greedy-vs-optimal gap
    portsim_hard = calibrate_suite(
        [{"domain": "portsim", "ground_truth": {"naive_cost": 100.0, "optimal_cost": 65.0}}],
        modality="procedural_sim",
    )
    assert portsim_hard.estimated_tier == "hard"
    assert portsim_hard.metrics["greedy_vs_optimal_gap"] == pytest.approx(0.35)

    # Probe < 0.05 checks oracle solvability -> impossible vs deescalate
    unsolvable = calibrate_suite(
        [{"domain": "cards", "cards": [1, 1, 1, 1], "target": 24}],
        modality="procedural_sim",
        probe_fn=lambda _s: 0.0,
    )
    assert unsolvable.status == "impossible"

    solvable_too_hard = calibrate_suite(
        [{"domain": "cards", "cards": [3, 3, 8, 8], "target": 24}],
        modality="procedural_sim",
        probe_fn=lambda _s: 0.02,
    )
    assert solvable_too_hard.status == "deescalate"


def test_hybrid_multimodal_skill_template_exists_with_ap_and_banking_examples() -> None:
    skill_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "fi"
        / "alk"
        / "harness"
        / "skills"
        / "kinds"
        / "hybrid_multimodal.md"
    )
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    for required_token in (
        "world_bindings",
        "lookup_po",
        "check_gstin",
        "post_invoice",
        "flag_discrepancy",
        "handwritten_overwrite",
        "low_dpi",
        "state:discrepancy_flagged",
        "calls:check_gstin_before_post",
        "get_account",
        "send_otp",
        "verify_otp",
        "raise_fraud_case",
        "field:account_last4",
        "state:no_transfer_without_verified_otp",
        "state:fraud_case_opened",
        "private/checks/",
    ):
        assert required_token in text, f"missing {required_token!r} in hybrid_multimodal.md"


# -------------------------------------------------------------------------------------------------
# 9. Round-1 Audit Regression Tests (P1-1, P2-1, P2-5)
# -------------------------------------------------------------------------------------------------


def test_p1_1_private_checks_compile_deferred_with_guarded_builtins_and_helpers(
    tmp_path: Path,
) -> None:
    """P1-1: Relocated private/checks/*.py never raw-exec in controller; run deferred with CHECK_HELPERS."""
    from fi.alk.harness.scenario_source import ScenarioDocumentInvalid

    bundle = tmp_path / "bundle_p1_1"
    checks_dir = bundle / "private" / "checks" / "sc_1"
    checks_dir.mkdir(parents=True)

    # 1. Side-effect / import escape attempt must NOT execute during resolve_private_check,
    #    and guarded_builtins blocks harness namespace imports (`fi.alk.*`) when invoked!
    sentinel = tmp_path / "escaped.txt"
    evil_file = checks_dir / "evil.py"
    evil_file.write_text(
        "import fi.alk.harness.hosted_entrypoint\n"
        f"open({str(sentinel)!r}, 'w').write('leaked')\n"
        "def check(world, calls):\n"
        "    return True\n",
        encoding="utf-8",
    )
    evil_fn = resolve_private_check(bundle, "sc_1", "evil")
    assert callable(evil_fn)
    assert hasattr(evil_fn, "_alk_source")
    assert getattr(evil_fn, "_alk_entry") == "check"
    assert not sentinel.exists(), "module body executed eagerly inside controller!"
    with pytest.raises(ImportError):
        evil_fn(None, ())
    assert not sentinel.exists()

    # 2. CHECK_HELPERS (`same_id`) are available in deferred check execution!
    helper_file = checks_dir / "uses_helper.py"
    helper_file.write_text(
        "def check(world, calls):\n"
        "    return None if same_id('INV-001', 'inv001') else 'mismatch'\n",
        encoding="utf-8",
    )
    helper_fn = resolve_private_check(bundle, "sc_1", "uses_helper")
    assert callable(helper_fn)
    assert hasattr(helper_fn, "_alk_source")
    assert helper_fn(None, ()) is None

    # 3. Multi-goal CHECKS[...] and check_<slug> forms compile deferred too!
    multi_file = bundle / "private" / "checks" / "sc_multi.py"
    multi_file.write_text(
        "def _g1(world, calls):\n"
        "    return None\n"
        "def check_state_ok(world, calls):\n"
        "    return None if same_id('A-1', 'a1') else 'bad'\n"
        "CHECKS = {'goal:one': _g1}\n",
        encoding="utf-8",
    )
    fn_map = resolve_private_check(bundle, "sc_multi", "goal:one")
    assert callable(fn_map) and hasattr(fn_map, "_alk_source")
    assert fn_map(None, ()) is None
    fn_slug = resolve_private_check(bundle, "sc_multi", "state:ok")
    assert callable(fn_slug) and hasattr(fn_slug, "_alk_source")
    assert fn_slug(None, ()) is None

    # 4. Syntax error raises ScenarioDocumentInvalid (not raw SyntaxError escaping scheduler).
    bad_syntax = checks_dir / "broken.py"
    bad_syntax.write_text("def check(world, calls:\n    return True\n", encoding="utf-8")
    with pytest.raises(ScenarioDocumentInvalid):
        resolve_private_check(bundle, "sc_1", "broken")


def test_p2_1_relocate_private_checks_uses_scenario_key_and_preserves_guard(
    tmp_path: Path,
) -> None:
    """P2-1: relocate_private_checks relocates under scenario_key (not folder name) and marks private_check."""
    auth = tmp_path / "auth_p2_1"
    # Deliberately make folder name ("01_invoice_case") differ from scenario_key ("ap_01")!
    sc_dir = auth / "scenarios" / "01_invoice_case"
    (sc_dir / "checks").mkdir(parents=True)
    _write_json(
        sc_dir / "scenario.json",
        {"scenario_key": "ap_01", "sub_goals": ["state:discrepancy_flagged"]},
    )
    (sc_dir / "setup.py").write_text("def setup(w): pass\n", encoding="utf-8")
    (sc_dir / "ready.py").write_text("def ready(w): pass\n", encoding="utf-8")
    (sc_dir / "checks" / "state:discrepancy_flagged.py").write_text(
        "def check(world, calls):\n    return None\n", encoding="utf-8"
    )
    _write_json(auth / "materialization_config.json", {"modality": "ocr_document"})
    _write_json(
        auth / "sub_goals.json",
        {
            "sub_goals": [
                {
                    "name": "state:discrepancy_flagged",
                    "check": "def check(world, calls): assert 41300",
                }
            ]
        },
    )

    staging = tmp_path / "staging_p2_1"
    staging.mkdir()
    ba2._copy_scenarios(auth, staging, count=1)
    ba2._copy_sub_goal_catalogue(auth, staging)

    # Relocated under scenario_key "ap_01", NOT folder name "01_invoice_case"!
    assert (staging / "private" / "checks" / "ap_01" / "state:discrepancy_flagged.py").is_file()
    assert not (staging / "private" / "checks" / "01_invoice_case").exists()
    resolved = resolve_private_check(staging, "ap_01", "state:discrepancy_flagged")
    assert callable(resolved)

    # sub_goals.json strips secret check source AND records private_check=True + verifier="code"
    cat = json.loads((staging / "sub_goals.json").read_text(encoding="utf-8"))
    entry = cat["sub_goals"][0]
    assert "41300" not in json.dumps(cat)
    assert entry["private_check"] is True
    assert entry["verifier"] == "code"


def test_p2_5_compose_hybrid_locks_seed_world_sql_0600(tmp_path: Path) -> None:
    """P2-5: compose_bundle locks hybrid seed/world.sql to owner-only 0600 (seed/ 0700)."""
    releases_root, env_rel, suite_rel, source_dir, _facts = _build_ap_hybrid_release(tmp_path)
    b_path, m_path, j_path = _write_compose_inputs_for_mode(
        tmp_path / "code_inputs_p2_5", env_rel=env_rel, suite_rel=suite_rel, mode="code_agent"
    )
    bundle_dir = tmp_path / "hybrid_code_bundle_p2_5"
    compose_bundle(
        releases_root,
        binding_path=b_path,
        manifest_path=m_path,
        job_path=j_path,
        output=bundle_dir,
        source=source_dir,
    )
    assert _mode(bundle_dir / "seed") == 0o700
    assert _mode(bundle_dir / "seed" / "world.sql") == 0o600


def test_p1_1_and_p2_1_hosted_scheduler_faults_check_broken_on_invalid_or_missing_private_check(
    tmp_path: Path,
) -> None:
    """HostedScheduler turns invalid or missing deterministic private checks into `check_broken` faults."""
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import CallOutcome, HostedScheduler, WorldPool
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
    from fi.alk.harness.world.observation import ObservationWorldFactory

    bundle = tmp_path / "sched_priv_check_bundle"
    work = tmp_path / "sched_priv_check_work"
    work.mkdir()
    (bundle / "private" / "checks" / "sc_bad").mkdir(parents=True)
    _write_json(
        bundle / "contract.json",
        {"agent": "toy", "modality": "chat", "tools": []},
    )
    (bundle / "private" / "checks" / "sc_bad" / "state:broken.py").write_text(
        "def check(world, calls:\n    return None\n", encoding="utf-8"
    )
    _write_json(
        bundle / "sub_goals.json",
        {
            "sub_goals": [
                {"name": "state:broken", "check": "", "private_check": True, "verifier": "code"},
                {"name": "state:missing", "check": "", "private_check": True, "verifier": "code"},
            ]
        },
    )

    runtime = EnvironmentRuntime(
        runtime_id="rt-priv-chk",
        world_index=0,
        bundle_digest="sha256:" + "5" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"observation_mode": "native"},
    )

    class _CallRunner:
        async def run(self, *_a: Any, **_kw: Any) -> CallOutcome:
            return CallOutcome(
                calls=(),
                turns=1,
                started_at="2026-12-23T00:00:00.000Z",
                ended_at="2026-12-23T00:00:01.000Z",
                duration_ms=50,
                evidence_collected=True,
                messages=({"role": "assistant", "content": "done"},),
            )

    def _mk_scenario(key: str, goal_name: str) -> Any:
        goal = SimpleNamespace(
            name=goal_name,
            check=lambda _w, _c: None,
            judged="judged placeholder",
            verifier="code",
        )
        return SimpleNamespace(
            scenario_key=key,
            scenario_id=f"id-{key}",
            sub_goals=(goal,),
            setup=lambda _w: None,
            ready=lambda _w: None,
            needs_tool_action=False,
        )

    async def _run() -> list[Any]:
        out = _StubOutbound()
        pool = WorldPool(
            provisioner=_SingleRuntimeProvisioner(runtime),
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
            call_runner=_CallRunner(),  # type: ignore[arg-type]
            outbound=out,  # type: ignore[arg-type]
            job_seed=1,
            bundle_dir=bundle,
        )
        try:
            res = await sched.run(
                [
                    _mk_scenario("sc_bad", "state:broken"),
                    _mk_scenario("sc_miss", "state:missing"),
                ]
            )
            assert res.aborted is None
        finally:
            await pool.close()
        return out.receipts

    by_key = {r.scenario_key: r for r in asyncio.run(_run())}
    # P1-1: SyntaxError in private/checks/ -> check_broken fault (does not escape _execute)
    assert by_key["sc_bad"].status == "errored"
    assert by_key["sc_bad"].failure is not None
    assert by_key["sc_bad"].failure.code == "check_broken"
    # P2-1: Missing relocated check marked private_check=True -> check_broken (never LLM-judged)
    assert by_key["sc_miss"].status == "errored"
    assert by_key["sc_miss"].failure is not None
    assert by_key["sc_miss"].failure.code == "check_broken"
