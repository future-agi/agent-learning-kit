"""End-to-end tests for Mode 2/3 (code repo) synthetic-modality authoring, packaging, validation, and execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _verify_materialized_bundle_gates,
    read_held,
)
from fi.alk.harness.bundle_author_v2 import (
    _copy_scenarios,
    _files,
    author_bundle_v2,
    reseal_scenarios,
)
from fi.alk.harness.chat_readiness import probe_chat_ingress
from fi.alk.harness.cli import _scenarios
from fi.alk.harness.contract import AgentContract, write_contract
from fi.alk.harness.design import materialization as mat
from fi.alk.harness.folder import read_all, write_index
from fi.alk.harness.hosted_scheduler import HostedScheduler
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.materialized_runner import (
    build_materialized_corpus_episode,
    grade_materialized_response,
)
from fi.alk.harness.prove_suite import prove_suite
from fi.alk.harness.scenario_tools import (
    MATERIALIZATION_SERVER,
    MATERIALIZATION_TOOL_NAMES,
    MATERIALIZED_SCENARIO_HELPER_TOOLS,
    SCENARIO_SERVER,
)
from fi.alk.harness.scenarios import open_stage, opening
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world.snapshot import save as save_world

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _synth_contract(
    input_modality: str = "ocr_document",
    **overrides,
) -> AgentContract:
    defaults = {
        "agent": "ap_invoice_agent",
        "one_liner": "Extracts GST invoice fields and reconciles against Postgres ERP",
        "modality": "chat",
        "input_modality": input_modality,
        "real_use_cases": ["Duplicate Invoice Guard", "Handwritten Total Correction"],
    }
    defaults.update(overrides)
    return AgentContract(**defaults)


def _seed_minimal_world(dest: Path, *, name: str = "ap_invoice_agent") -> None:
    dest.mkdir(parents=True, exist_ok=True)
    world = GeneratedWorld()
    world.name = name
    try:
        save_world(world, dest, notes="test world")
    finally:
        world.close()


def _fake_ocr_result(
    *,
    fields: dict[str, object] | None = None,
    prompt: str = "Extract invoice fields as JSON.",
    passed: bool = True,
) -> dict[str, object]:
    gt_fields = fields or {
        "vendor_gstin": "27AABCU9603R1ZM",
        "invoice_number": "INV-2026-0042",
        "po_number": "PO-4471",
        "grand_total": 52340.0,
    }
    return {
        "media_kind": "image",
        "media_mime": "image/png",
        "media_bytes": _PNG_1X1,
        "ground_truth": {"fields": gt_fields},
        "verifier_id": "document_fields.v1",
        "prompt": prompt,
        "quality": {"passed": passed, "gate_results": []},
        "metadata": {"template": "invoice_gst_tally"},
    }


def _populate_materialized_workspace(
    monkeypatch: pytest.MonkeyPatch,
    dest: Path,
    *,
    modality: str = "ocr_document",
    finalize: bool = True,
    with_world_bindings: bool = False,
) -> list[str]:
    monkeypatch.setattr(
        mat,
        "_materialize_many",
        lambda directives, **_kw: [
            _fake_ocr_result(
                fields=(
                    {
                        "vendor_gstin": f"27AABCU9603R1Z{idx + 1}",
                        "invoice_number": f"INV-2026-00{idx + 1}",
                        "grand_total": 10000.0 + idx * 500.0,
                    }
                    if with_world_bindings
                    else {
                        "vendor_gstin": "27AABCU9603R1ZM",
                        "invoice_number": f"INV-2026-00{idx + 1}",
                        "po_number": f"PO-44{idx + 1}",
                        "grand_total": 10000.0 + idx * 500.0,
                    }
                )
            )
            for idx, _ in enumerate(directives)
        ],
    )
    cfg_args: dict[str, object] = {
        "domain": "invoice",
        "languages": ["en"],
        "default_scan_profile": "phone_photo",
        "field_schema": (
            {
                "vendor_gstin": "string",
                "invoice_number": "string",
                "grand_total": "currency",
            }
            if with_world_bindings
            else {
                "vendor_gstin": "string",
                "invoice_number": "string",
                "po_number": "string",
                "grand_total": "currency",
            }
        ),
    }
    if with_world_bindings:
        cfg_args["world_bindings"] = {
            "tables": [
                {
                    "table": "purchase_orders",
                    "columns": {
                        "po_number": "po_number",
                        "expected_total": "grand_total",
                    },
                    "defaults": {"status": "open"},
                    "discrepancy": {
                        "column": "expected_total",
                        "mode": "scale",
                        "factor": 0.85,
                    },
                }
            ],
            "expected_state_checks": [
                {
                    "name": "state:invoice_posted",
                    "table": "posted_invoices",
                    "where": {"po_number": "po_number"},
                    "min_rows": 1,
                }
            ],
        }
    mat.configure_materialization_workspace(
        dest,
        design_name="ap_invoice_agent",
        modality=modality,
        args=cfg_args,
    )
    payload, is_err = mat.materialize_batch_in_workspace(
        dest,
        design_name="ap_invoice_agent",
        modality=modality,
        args={
            "scenarios": [
                {
                    "name": "Tally GST Invoice — Duplicate Submission Blocked",
                    "scenario_key": "tally_gst_duplicate_blocked",
                    "brief": "Duplicate Tally GST invoice must be rejected without double-posting.",
                    "use_case": "Duplicate Invoice Guard",
                    "tags": ["gst", "duplicate"],
                    "split": "train",
                    "must_pass": True,
                    **({"scenario_facts": {"po_number": "PO-441"}} if with_world_bindings else {}),
                    "sub_goals": [
                        "field:vendor_gstin",
                        "field:grand_total",
                        {
                            "name": "state_no_duplicate_post",
                            "what": "No duplicate row inserted into posted_invoices",
                            "check": (
                                "def check(world, calls):\n"
                                "    rows = world.state('posted_invoices').get('posted_invoices', [])\n"
                                "    return None if len(rows) <= 1 else 'duplicate post'\n"
                            ),
                        },
                    ],
                    "materialization": {
                        "type": "document",
                        "spec": {"family": "invoice", "template_variant": "invoice_gst_tally"},
                    },
                },
                {
                    "name": "Handwritten Kalam Total Overwrite — Held-Out Audit",
                    "scenario_key": "handwritten_kalam_total_overwrite",
                    "brief": "Handwritten total correction over struck-through printed total.",
                    "use_case": "Handwritten Total Correction",
                    "tags": ["handwritten", "test"],
                    "split": "test",
                    "must_pass": True,
                    **({"scenario_facts": {"po_number": "PO-442"}} if with_world_bindings else {}),
                    "sub_goals": ["field:vendor_gstin", "field:grand_total"],
                    "materialization": {
                        "type": "document",
                        "spec": {
                            "family": "invoice",
                            "field_overrides": {"grand_total": 10500.0},
                        },
                    },
                },
            ],
            "base_seed": 101,
        },
    )
    assert not is_err, payload
    if finalize:
        fin = mat.finalize_materialized_workspace(dest, modality=modality)
        assert fin["ok"] is True
        assert fin["materialized_count"] == 2
    return ["tally_gst_duplicate_blocked", "handwritten_kalam_total_overwrite"]


# ---------------------------------------------------------------------------
# 1. Dedicated materialized scenario stage (no submit_scenario / save_scenarios / WRITER)
# ---------------------------------------------------------------------------


def test_open_stage_uses_dedicated_materialized_stage_for_synthetic_modalities(tmp_path: Path):
    _seed_minimal_world(tmp_path)
    contract = _synth_contract("ocr_document")
    write_contract(contract, tmp_path)

    stage, dest = open_stage(contract, out=tmp_path, wanted=6)
    assert dest == tmp_path
    assert MATERIALIZATION_SERVER in stage.spec.servers
    assert SCENARIO_SERVER in stage.spec.servers
    assert stage.spec.workers == {}

    mat_names = {t.name for t in stage.spec.servers[MATERIALIZATION_SERVER].tools}
    helper_names = {t.name for t in stage.spec.servers[SCENARIO_SERVER].tools}
    assert mat_names == set(MATERIALIZATION_TOOL_NAMES)
    assert set(MATERIALIZED_SCENARIO_HELPER_TOOLS).issubset(helper_names)
    assert "drop_materialized_scenario" in helper_names
    assert "finalize_materialized_suite" in helper_names

    # Chat/voice tools MUST be withheld so builder cannot bypass materialize_batch.
    for forbidden in ("submit_scenario", "save_scenarios", "edit_scenario", "suite_progress", "drop_scenario"):
        assert forbidden not in helper_names
        assert forbidden not in mat_names

    # Prompt & opening must direct the builder through materialization tools.
    prompt_text = stage.spec.system_prompt
    open_text = opening(contract, wanted=6, existing=0)
    for required_phrase in (
        "bind_media_input",
        "configure_materialization",
        "materialize_batch",
        "Title Case",
        "scenario_key",
        "world_bindings",
        "finalize_materialized_suite",
    ):
        assert required_phrase in prompt_text
    assert "bind_media_input" in open_text
    assert "configure_materialization" in open_text
    assert "materialize_batch" in open_text
    assert "save_scenarios" not in open_text
    assert "submit_scenario" not in open_text

    # Tool schemas expose world_bindings & scenario_facts for hybrid Mode 2/3 worlds.
    mat_by_name = {t.name: t for t in stage.spec.servers[MATERIALIZATION_SERVER].tools}
    assert "world_bindings" in mat_by_name["configure_materialization"].input_schema["properties"]
    batch_item_props = mat_by_name["materialize_batch"].input_schema["properties"]["scenarios"]["items"]["properties"]
    assert "world_bindings" in batch_item_props
    assert "scenario_facts" in batch_item_props


def test_open_stage_preserves_standard_stage_for_non_synthetic_contract(tmp_path: Path):
    _seed_minimal_world(tmp_path)
    contract = AgentContract(
        agent="chat_support",
        one_liner="Handles ordinary text support",
        modality="chat",
        real_use_cases=["Reset password"],
    )
    write_contract(contract, tmp_path)

    stage, _ = open_stage(contract, out=tmp_path, wanted=4)
    assert MATERIALIZATION_SERVER not in stage.spec.servers
    assert stage.spec.workers  # WRITER sub-agent preserved
    helper_names = {t.name for t in stage.spec.servers[SCENARIO_SERVER].tools}
    assert "save_scenarios" in helper_names


# ---------------------------------------------------------------------------
# 2. folder.py write_index / read_all preserves folder=scenarios/<scenario_key> and fields
# ---------------------------------------------------------------------------


def test_folder_write_index_uses_scenario_key_dir_and_roundtrips_materialized_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _seed_minimal_world(tmp_path)
    write_contract(_synth_contract("ocr_document"), tmp_path)
    _populate_materialized_workspace(monkeypatch, tmp_path, finalize=True)

    loaded = read_all(tmp_path)
    assert len(loaded) == 2
    index_path = write_index(loaded, tmp_path)
    entries = json.loads(index_path.read_text(encoding="utf-8"))
    by_key = {row["scenario_key"]: row for row in entries}

    dup = by_key["tally_gst_duplicate_blocked"]
    assert dup["name"] == "Tally GST Invoice — Duplicate Submission Blocked"
    assert dup["folder"] == "scenarios/tally_gst_duplicate_blocked"
    assert (tmp_path / dup["folder"] / "scenario.json").is_file()
    assert dup["brief"].startswith("Duplicate Tally GST invoice")
    assert dup["description"] == dup["brief"]
    assert dup["tags"] == ["gst", "duplicate"]
    assert dup["split"] == "train"
    assert isinstance(dup["materialization_spec"], dict)
    assert dup["media_kind"] == "image"
    assert dup["media_mime"] == "image/png"
    assert dup["media_path"] == "scenarios/tally_gst_duplicate_blocked/media.png"
    assert dup["media_artifact_id"] == f"sha256:{hashlib.sha256(_PNG_1X1).hexdigest()}"
    assert dup["ground_truth_digest"].startswith("sha256:")
    assert dup["verifier_id"] == "document_fields.v1"

    test_row = by_key["handwritten_kalam_total_overwrite"]
    assert test_row["folder"] == "scenarios/handwritten_kalam_total_overwrite"
    assert test_row["split"] == "test"
    # INV-2: field_overrides redacted from test-split public spec.
    assert "field_overrides" not in test_row["materialization_spec"].get("spec", {})


# ---------------------------------------------------------------------------
# 3. _scenarios auto-finalizes materialized suite & rejects unmaterialized output
# ---------------------------------------------------------------------------


def test_cli_scenarios_auto_finalizes_materialized_suite_and_uses_synthetic_nudge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _seed_minimal_world(tmp_path)
    write_contract(_synth_contract("ocr_document"), tmp_path)

    captured_nudges: list[str] = []

    async def fake_converse(stage, opening_msg, *, interactive, until=None, nudge=""):
        # First check: suite is not ready yet, so nudge should fire with synthetic instructions.
        assert until is not None and not until()
        nudge_text = nudge() if callable(nudge) else str(nudge)
        captured_nudges.append(nudge_text)
        # Simulate builder materializing without explicitly calling finalize_materialized_suite.
        _populate_materialized_workspace(monkeypatch, tmp_path, finalize=False)
        assert until()

    monkeypatch.setattr("fi.alk.harness.cli._converse", fake_converse)
    args = SimpleNamespace(
        out=str(tmp_path),
        name="ap_invoice_agent",
        count=2,
        interactive=False,
        guidance=[],
        reviewed=None,
    )
    rc = asyncio.run(_scenarios(args))
    assert rc == 0
    assert captured_nudges
    assert "configure_materialization" in captured_nudges[0]
    assert "materialize_batch" in captured_nudges[0]
    assert "save_scenarios" not in captured_nudges[0]
    assert "submit_scenario" not in captured_nudges[0]

    # Auto-finalization moved ground_truth.json to private/ground_truth/<key>.json and wrote proofs.json.
    assert list((tmp_path / "scenarios").rglob("ground_truth.json")) == []
    for key in ("tally_gst_duplicate_blocked", "handwritten_kalam_total_overwrite"):
        gt_file = tmp_path / "private" / "ground_truth" / f"{key}.json"
        assert gt_file.is_file()
        assert stat.S_IMODE(gt_file.stat().st_mode) == 0o600
    proofs = json.loads((tmp_path / "proofs.json").read_text(encoding="utf-8"))
    assert set(proofs) == {"tally_gst_duplicate_blocked", "handwritten_kalam_total_overwrite"}
    assert all(entry["proved"] is True and entry["holds"] is True for entry in proofs.values())

    # Dropping one materialized scenario cleans up its folder & private artifacts cleanly.
    drop_res = mat.delete_materialized_scenario_in_workspace(
        tmp_path, "handwritten_kalam_total_overwrite"
    )
    assert drop_res["remaining_count"] == 1
    assert not (tmp_path / "scenarios" / "handwritten_kalam_total_overwrite").exists()
    assert not (tmp_path / "private" / "ground_truth" / "handwritten_kalam_total_overwrite.json").exists()


def test_cli_scenarios_rejects_unmaterialized_plain_text_scenarios_and_allows_procedural_no_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    # 1. OCR contract where model writes a plain text scenario without materialization -> fails loudly.
    ocr_dir = tmp_path / "ocr"
    _seed_minimal_world(ocr_dir)
    write_contract(_synth_contract("ocr_document"), ocr_dir)

    async def fake_bad_converse(stage, opening_msg, *, interactive, until=None, nudge=""):
        sc_dir = ocr_dir / "scenarios" / "duplicate_invoice_submission_blocked"
        sc_dir.mkdir(parents=True)
        (sc_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "name": "duplicate_invoice_submission_blocked",
                    "instruction": "Submit duplicate invoice",
                    "sub_goals": ["check_dup"],
                }
            ),
            encoding="utf-8",
        )
        assert until is not None and not until()

    monkeypatch.setattr("fi.alk.harness.cli._converse", fake_bad_converse)
    rc = asyncio.run(
        _scenarios(
            SimpleNamespace(
                out=str(ocr_dir),
                name="ap_invoice_agent",
                count=1,
                interactive=False,
                guidance=[],
                reviewed=None,
            )
        )
    )
    assert rc == 1

    # 2. procedural_sim passes materialized_suite_ready without image/audio media_path.
    proc_dir = tmp_path / "proc"
    _seed_minimal_world(proc_dir, name="portsim_agent")
    write_contract(_synth_contract("procedural_sim", agent="portsim_agent"), proc_dir)
    monkeypatch.setattr(
        mat,
        "_materialize_one",
        lambda directive, **_kw: {
            "media_kind": "",
            "media_mime": "",
            "media_bytes": b"",
            "ground_truth": {"optimal_cost": 12.0, "optimal_plan": ["berth_1"]},
            "verifier_id": "portsim_berth.v1",
            "prompt": "Schedule vessels across Quay 36A.",
            "quality": {"passed": True, "gate_results": []},
            "metadata": {"domain": "portsim"},
        },
    )
    mat.configure_materialization_workspace(
        proc_dir,
        design_name="portsim_agent",
        modality="procedural_sim",
        args={"domain": "portsim", "default_difficulty": "hard"},
    )
    _, is_err = mat.materialize_scenario_in_workspace(
        proc_dir,
        design_name="portsim_agent",
        modality="procedural_sim",
        args={
            "name": "Quay 36A Storm Window & Crane Breakdown",
            "scenario_key": "quay_36a_storm_crane_breakdown",
            "brief": "Schedule 4 vessels around storm outage and crane pool drop.",
            "use_case": "Storm & Berth Outage Crisis",
            "split": "test",
            "sub_goals": ["Zero berth overlap", "Respect storm windows"],
            "materialization": {
                "type": "procedural_task",
                "spec": {"domain": "portsim", "difficulty_tier": "hard"},
            },
        },
    )
    assert not is_err
    ready, problems = mat.materialized_suite_ready(
        proc_dir, modality="procedural_sim", wanted=1
    )
    assert ready, problems
    fin = mat.finalize_materialized_workspace(proc_dir, modality="procedural_sim")
    assert fin["ok"] is True
    assert (proc_dir / "private" / "ground_truth" / "quay_36a_storm_crane_breakdown.json").is_file()
    assert list((proc_dir / "scenarios").rglob("ground_truth.json")) == []


# ---------------------------------------------------------------------------
# 4. bundle_author_v2 packages materialization_config, private/ground_truth, private/checks, proofs.json
# ---------------------------------------------------------------------------


def test_bundle_author_v2_packages_and_reseals_materialized_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    authoring = tmp_path / "authoring"
    _seed_minimal_world(authoring)
    write_contract(_synth_contract("ocr_document"), authoring)
    keys = _populate_materialized_workspace(
        monkeypatch, authoring, finalize=True, with_world_bindings=True
    )

    staging = tmp_path / "staging"
    staging.mkdir()
    _copy_scenarios(authoring, staging, count=2)

    assert (staging / "materialization_config.json").is_file()
    assert (staging / "proofs.json").is_file()
    assert (staging / "splits.json").is_file()
    assert list((staging / "scenarios").rglob("ground_truth.json")) == []
    assert list((staging / "scenarios").rglob("materialization_spec.private.json")) == []

    for key in keys:
        gt = staging / "private" / "ground_truth" / f"{key}.json"
        assert gt.is_file()
        assert stat.S_IMODE(gt.stat().st_mode) == 0o600
        assert (staging / "scenarios" / key / "media.png").is_file()

    # Deterministic check relocated to private/checks/ and locked 0700/0600.
    relocated_check = (
        staging / "private" / "checks" / "tally_gst_duplicate_blocked" / "state_no_duplicate_post.py"
    )
    assert relocated_check.is_file()
    assert stat.S_IMODE(relocated_check.stat().st_mode) == 0o600
    assert stat.S_IMODE((staging / "private").stat().st_mode) == 0o700
    assert stat.S_IMODE((staging / "scenarios").stat().st_mode) == 0o700
    assert not (staging / "scenarios" / "tally_gst_duplicate_blocked" / "checks").exists()

    # Manifest file listing covers all materialized and private files.
    listed = {f.path for f in _files(staging)}
    assert "materialization_config.json" in listed
    assert "proofs.json" in listed
    assert "private/ground_truth/tally_gst_duplicate_blocked.json" in listed
    assert "private/ground_truth/handwritten_kalam_total_overwrite.json" in listed
    assert "private/specs/handwritten_kalam_total_overwrite.json" in listed
    assert "private/checks/tally_gst_duplicate_blocked/state_no_duplicate_post.py" in listed
    assert "scenarios/tally_gst_duplicate_blocked/media.png" in listed

    # Full author_bundle_v2 + reseal_scenarios round-trip on a minimal callable code repo.
    source = tmp_path / "repo"
    source.mkdir()
    (source / "agent.py").write_text(
        "def agent_callback(messages, **kwargs):\n"
        "    return {'content': '{\"grand_total\": 10000}'}\n",
        encoding="utf-8",
    )
    write_contract(
        _synth_contract(
            "ocr_document",
            media_input={
                "entry": "agent.py:agent_callback",
                "mode": "both",
                "path_param": None,
                "answer_mapping": {},
            },
        ),
        authoring,
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-synth-1",
            "run_id": "run-synth-1",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-synth-1"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "scenario_count": 2,
            "metadata": {"name": "ap-invoice-test"},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )
    bundle_dir = authoring / "environment-bundle"
    manifest = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=bundle_dir,
        include_scenarios=True,
    )
    assert manifest.metadata.get("materialized_suite") is True
    assert manifest.metadata.get("materialization_modality") == "ocr_document"
    manifest_paths = {f.path for f in manifest.files}
    assert "materialization_config.json" in manifest_paths
    assert "proofs.json" in manifest_paths
    assert "private/ground_truth/tally_gst_duplicate_blocked.json" in manifest_paths
    assert "scenarios/tally_gst_duplicate_blocked/media.png" in manifest_paths
    assert "seed/world.sql" in manifest_paths
    assert "purchase_orders" in (bundle_dir / "seed" / "world.sql").read_text(encoding="utf-8")

    # Reseal preserves materialized artifacts and strips deleted scenario private GT.
    mat.delete_materialized_scenario_in_workspace(
        authoring, "handwritten_kalam_total_overwrite"
    )
    new_digest = reseal_scenarios(authoring)
    assert new_digest is not None
    assert (bundle_dir / "materialization_config.json").is_file()
    assert (bundle_dir / "private" / "ground_truth" / "tally_gst_duplicate_blocked.json").is_file()
    assert not (
        bundle_dir / "private" / "ground_truth" / "handwritten_kalam_total_overwrite.json"
    ).exists()
    sub_goals_body = json.loads((bundle_dir / "sub_goals.json").read_text(encoding="utf-8"))
    check_entry = next(
        g for g in sub_goals_body["sub_goals"] if g["name"] == "state_no_duplicate_post"
    )
    assert check_entry["check"] == ""
    assert check_entry.get("private_check") is True


# ---------------------------------------------------------------------------
# 5. Runtime validation, prove_suite, read_held, probe_chat_ingress, and corpus_episode
# ---------------------------------------------------------------------------


def test_runtime_validation_and_prove_suite_certify_materialized_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    authoring = tmp_path / "authoring"
    _seed_minimal_world(authoring)
    write_contract(_synth_contract("ocr_document"), authoring)
    _populate_materialized_workspace(monkeypatch, authoring, finalize=True)

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _copy_scenarios(authoring, bundle, count=2)
    (bundle / "contract.json").write_text(
        (authoring / "contract.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    # 1. Valid materialized bundle passes _verify_materialized_bundle_gates.
    _verify_materialized_bundle_gates(authoring, bundle)

    # 2. prove_suite & read_held certify materialized scenarios without holding them.
    proofs_out = authoring / "scenario-proofs.json"
    proofs = prove_suite(authoring, proofs_out, judge_case_goals=True)
    assert len(proofs) == 2
    assert all(p["proved"] is True and p["holds"] is True for p in proofs.values())
    held, tally = read_held(authoring)
    assert held == {}
    assert tally is not None and tally["runnable"] == 2

    # 3. INV-2 violation (stray ground_truth.json in scenarios/) fails loudly.
    stray = bundle / "scenarios" / "tally_gst_duplicate_blocked" / "ground_truth.json"
    stray.write_text('{"fields": {}}', encoding="utf-8")
    with pytest.raises(RuntimeValidationError, match="INV-2"):
        _verify_materialized_bundle_gates(authoring, bundle)
    stray.unlink()

    # 4. Missing materialization_config.json fails loudly.
    (bundle / "materialization_config.json").unlink()
    with pytest.raises(RuntimeValidationError, match="materialization_config.json"):
        _verify_materialized_bundle_gates(authoring, bundle)


def test_probe_chat_ingress_attaches_media_and_binding_for_materialized_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    authoring = tmp_path / "authoring"
    _seed_minimal_world(authoring)
    binding = {
        "entry": "agent.py:extract",
        "mode": "both",
        "path_param": "image_path",
        "answer_mapping": {"total": "grand_total"},
    }
    contract = _synth_contract("ocr_document", media_input=binding)
    write_contract(contract, authoring)
    _populate_materialized_workspace(monkeypatch, authoring, finalize=True)

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _copy_scenarios(authoring, bundle, count=2)
    doc = json.loads(
        (bundle / "scenarios" / "tally_gst_duplicate_blocked" / "scenario.json").read_text(
            encoding="utf-8"
        )
    )

    seen_inputs = []

    class _FakeWrapper:
        async def call(self, agent_input):
            seen_inputs.append(agent_input)
            return SimpleNamespace(
                content='{"grand_total": 10000}',
                tool_calls=[],
                metadata={"external_agent": {"success": True, "status_code": 200}},
            )

    monkeypatch.setattr(
        "fi.alk.harness.chat_readiness.create_chat_wrapper",
        lambda *_a, **_kw: _FakeWrapper(),
    )

    interface = SimpleNamespace(
        kind="http",
        protocol="fi.alk",
        path="/chat",
        health_path="/health",
        include_tools=False,
        request_template=None,
    )
    asyncio.run(
        probe_chat_ingress(
            interface=interface,
            endpoint="http://127.0.0.1:9999",
            document=doc,
            scenario_key="tally_gst_duplicate_blocked",
            authoring=authoring,
            candidate_hash="h1",
            bundle_digest="sha256:abc",
            secret_values=(),
            redaction_values={},
            bundle=bundle,
            work_directory=tmp_path / "work",
            contract=contract,
        )
    )
    assert len(seen_inputs) == 1
    sent = seen_inputs[0]
    assert isinstance(sent.new_message["content"], list)
    assert sent.new_message["content"][0]["text"] == doc["instruction"]
    assert any(p.get("type") == "image_url" for p in sent.new_message["content"])
    assert sent.metadata["media_input"] == binding
    assert len(sent.metadata["media"]) == 1
    assert Path(sent.metadata["media"][0]["path"]).is_file()


def test_build_materialized_corpus_episode_is_inv2_safe_and_attached_in_scheduler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    authoring = tmp_path / "authoring"
    _seed_minimal_world(authoring)
    write_contract(_synth_contract("ocr_document"), authoring)
    _populate_materialized_workspace(monkeypatch, authoring, finalize=True)

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _copy_scenarios(authoring, bundle, count=2)
    doc = json.loads(
        (bundle / "scenarios" / "handwritten_kalam_total_overwrite" / "scenario.json").read_text(
            encoding="utf-8"
        )
    )
    gt = json.loads(
        (bundle / "private" / "ground_truth" / "handwritten_kalam_total_overwrite.json").read_text(
            encoding="utf-8"
        )
    )
    grade = grade_materialized_response(
        doc,
        gt,
        answer=json.dumps(gt["fields"]),
    )
    assert grade.graded is True
    assert grade.passed is True
    ce = build_materialized_corpus_episode(doc, grade)
    assert ce["split"] == "test"
    assert ce["media_kind"] == "image"
    assert ce["media_mime"] == "image/png"
    assert ce["media_path"] == "scenarios/handwritten_kalam_total_overwrite/media.png"
    assert ce["media_artifact_id"].startswith("sha256:")
    assert ce["verifier_id"] == "document_fields.v1"
    assert ce["passed"] is True
    assert ce["reference_redacted"] is True
    assert "reference" not in ce
    assert "27AABCU9603R1ZM" not in json.dumps(ce)

    # Confirm HostedScheduler attaches corpus_episode cleanly onto ResultReceipt.
    fake_scenario = SimpleNamespace(
        scenario_key="handwritten_kalam_total_overwrite",
        source_scenario_key="handwritten_kalam_total_overwrite",
        scenario_id="sc-1",
        sub_goals=(),
        solution=(),
        actors=(),
        speaking_actors=(),
        surface_task=None,
        stale_dates=(),
        starts_with=None,
        pre_run=None,
        voice_fixture=None,
    )
    fake_outcome = SimpleNamespace(
        calls=(),
        turns=1,
        started_at="2026-12-24T00:00:00.000Z",
        ended_at="2026-12-24T00:00:01.000Z",
        duration_ms=1000,
        transcript_artifact="art-1",
        messages=({"role": "assistant", "content": json.dumps(gt["fields"])},),
        unmeasured=(),
        world_failures=(),
        duplicates=(),
        notices=(),
        blocked_egress_notes=(),
        benchmark_artifacts=None,
        benchmark_verdict=None,
        cua_observations=None,
        recording_artifact=None,
        tool_trace_artifact=None,
    )
    sched = HostedScheduler.__new__(HostedScheduler)
    sched._bundle_dir = bundle
    sched._judge = None
    sched._executor = None
    sched._call_summary = lambda _co: None
    sched._fault = AsyncMock()
    receipt = asyncio.run(
        sched._settle_judged_and_decide(
            scenario=fake_scenario,
            world=None,
            check_handle=None,
            world_index=0,
            attempt=1,
            call_outcome=fake_outcome,
            calls=[],
            sub_goal_results=[],
            judged_pending=[],
            checked={},
            broken_failure=None,
            lacking_evidence=frozenset(),
            note=None,
            evidence=False,
            surface_browser=None,
            surface_desktop=None,
            visual_recorder=None,
            pre_dom_snap=None,
            world_goals=(),
            oracle_declared_goals=(),
        )
    )
    assert receipt.status == "passed"
    assert receipt.benchmark_artifacts is not None
    assert receipt.benchmark_artifacts["corpus_episode"]["media_artifact_id"] == ce["media_artifact_id"]
    assert receipt.benchmark_artifacts["corpus_episode"]["reference_redacted"] is True


# ---------------------------------------------------------------------------
# 6. Opus Audit Regressions: P0-2, P1-1, P1-4, P2-4, P2-5, and Zero-Retry Schema/Brief Polish
# ---------------------------------------------------------------------------


def test_p0_2_refuses_test_split_world_bindings_and_seed_sql_leaking_graded_gt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError
    from fi.alk.harness.releases import ReleaseError

    ws = tmp_path / "p02_ws"
    _seed_minimal_world(ws)
    monkeypatch.setattr(
        mat,
        "_materialize_one",
        lambda directive, **_kw: _fake_ocr_result(
            fields={
                "vendor_gstin": "27AABCU9603R1ZM",
                "invoice_number": "INV-2026-0099",
                "grand_total": 10500.0,
            }
        ),
    )
    mat.configure_materialization_workspace(
        ws,
        design_name="ap_invoice_agent",
        modality="ocr_document",
        args={
            "domain": "invoice",
            "field_schema": {
                "vendor_gstin": "string",
                "invoice_number": "string",
                "grand_total": "currency",
            },
        },
    )

    # 1. Refused at authoring time when test-split binds graded grand_total without discrepancy.
    with pytest.raises(ValueError, match="INV-2 holdout contamination"):
        mat.materialize_scenario_in_workspace(
            ws,
            design_name="ap_invoice_agent",
            modality="ocr_document",
            args={
                "name": "Leaking Test Invoice",
                "scenario_key": "leaking_test_invoice",
                "brief": "Handwritten total overwrite with ERP lookup.",
                "use_case": "Handwritten Total Correction",
                "split": "test",
                "sub_goals": ["field:grand_total"],
                "scenario_facts": {"po_number": "PO-901"},
                "world_bindings": {
                    "tables": [
                        {
                            "table": "purchase_orders",
                            "columns": {
                                "po_number": "po_number",
                                "expected_total": "grand_total",
                            },
                        }
                    ]
                },
                "materialization": {"type": "document", "spec": {"family": "invoice"}},
            },
        )

    # 2. Refused when test-split discrepancy produces no actual difference (factor=1.0).
    with pytest.raises(ValueError, match="INV-2 holdout contamination"):
        mat.materialize_scenario_in_workspace(
            ws,
            design_name="ap_invoice_agent",
            modality="ocr_document",
            args={
                "name": "Noop Discrepancy Test Invoice",
                "scenario_key": "noop_disc_test_invoice",
                "brief": "Zero-effect discrepancy must still be refused on test split.",
                "use_case": "Handwritten Total Correction",
                "split": "test",
                "sub_goals": ["field:grand_total"],
                "scenario_facts": {"po_number": "PO-902"},
                "world_bindings": {
                    "tables": [
                        {
                            "table": "purchase_orders",
                            "columns": {
                                "po_number": "po_number",
                                "expected_total": "grand_total",
                            },
                            "discrepancy": {
                                "column": "expected_total",
                                "mode": "scale",
                                "factor": 1.0,
                            },
                        }
                    ]
                },
                "materialization": {"type": "document", "spec": {"family": "invoice"}},
            },
        )

    # 3. Allowed on test split when graded key has an explicit differing discrepancy and
    #    non-graded lookup key (po_number) is bound verbatim.
    summary, is_err = mat.materialize_scenario_in_workspace(
        ws,
        design_name="ap_invoice_agent",
        modality="ocr_document",
        args={
            "name": "Clean Discrepancy Test Invoice",
            "scenario_key": "clean_disc_test_invoice",
            "brief": "PO total differs from handwritten invoice total by 15%.",
            "use_case": "Handwritten Total Correction",
            "split": "test",
            "sub_goals": ["field:grand_total"],
            "scenario_facts": {"po_number": "PO-903"},
            "world_bindings": {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "expected_total": "grand_total",
                        },
                        "discrepancy": {
                            "column": "expected_total",
                            "mode": "scale",
                            "factor": 0.85,
                        },
                    }
                ]
            },
            "materialization": {"type": "document", "spec": {"family": "invoice"}},
        },
    )
    assert not is_err, summary
    fin = mat.finalize_materialized_workspace(ws, modality="ocr_document")
    assert fin["ok"] is True

    # 4. Fail-closed across packaging, sealing, bundle authoring, and runtime validation
    #    if a tampered world_seed.sql leaks the held-out grand_total or vendor_gstin.
    tampered_seed = (
        'INSERT INTO "purchase_orders" ("expected_total", "po_number") '
        "VALUES (10500.0, 'PO-903') ON CONFLICT DO NOTHING;\n"
    )
    per_seed = ws / "scenarios" / "clean_disc_test_invoice" / "world_seed.sql"
    orig_seed = per_seed.read_text(encoding="utf-8")
    per_seed.write_text(tampered_seed, encoding="utf-8")
    (ws / "world_seed.sql").write_text(tampered_seed, encoding="utf-8")

    with pytest.raises(ReleaseError, match="INV-2 holdout contamination"):
        mat.verify_and_package_materialized_suite(ws, modality="ocr_document")
    with pytest.raises(ReleaseError, match="INV-2 holdout contamination"):
        mat.verify_materialized_scenario_sealed(
            ws, "clean_disc_test_invoice", "scenarios/clean_disc_test_invoice"
        )

    # Runtime validation gate rejects leaked seed/world.sql even when per-scenario seed is clean.
    per_seed.write_text(orig_seed, encoding="utf-8")
    (ws / "world_seed.sql").write_text(orig_seed, encoding="utf-8")
    bundle = tmp_path / "tampered_bundle"
    bundle.mkdir()
    _copy_scenarios(ws, bundle, count=1)
    write_contract(_synth_contract("ocr_document"), ws)
    (bundle / "contract.json").write_text(
        (ws / "contract.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (bundle / "seed").mkdir()
    (bundle / "seed" / "world.sql").write_text(
        'INSERT INTO "vendors" ("gstin") VALUES (\'27AABCU9603R1ZM\');\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeValidationError, match="INV-2"):
        _verify_materialized_bundle_gates(ws, bundle)

    # author_bundle_v2 refuses authoring workspace whose combined world_seed.sql leaks test GT.
    (ws / "world_seed.sql").write_text(tampered_seed, encoding="utf-8")
    source = tmp_path / "repo_p02"
    source.mkdir()
    (source / "agent.py").write_text(
        "def agent_callback(messages, **kwargs):\n    return {'content': '{}'}\n",
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-p02",
            "run_id": "run-p02",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-p02"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {"name": "ap-p02"},
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        }
    )
    with pytest.raises(BundleAuthorError, match="bundle_inv2_violation"):
        author_bundle_v2(
            source=source,
            job=job,
            authoring=ws,
            output=ws / "environment-bundle",
            include_scenarios=True,
        )


def test_p1_1_compose_compile_bundle_wires_hybrid_seed_and_validate_native_attaches_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from fi.alk.harness import compose_integration
    from fi.alk.harness.bundle_author_v2 import BundleAuthorError
    from fi.alk.harness.certified_compose_runtime import normalize_compose
    from fi.alk.harness.compose_image_lock import ResolvedComposeImage

    source = tmp_path / "compose_src"
    source.mkdir()
    (source / "compose.yaml").write_text(
        "services:\n"
        "  app:\n"
        "    image: example/ap-agent:1\n"
        "    ports: ['3000:3000']\n"
        "    depends_on: [db]\n"
        "  db:\n"
        "    image: postgres:16\n"
        "    environment:\n"
        "      POSTGRES_DB: erp\n",
        encoding="utf-8",
    )
    authoring = tmp_path / "compose_auth"
    _seed_minimal_world(authoring)
    runtime_cfg = {
        "execution": "compose",
        "compose_file": "compose.yaml",
        "service": "app",
        "interface": {
            "kind": "http",
            "protocol": "json_template",
            "port": 3000,
            "path": "/chat",
            "request_template": {"message": "{{new_message_content}}"},
        },
    }
    contract = _synth_contract("ocr_document", runtime=runtime_cfg)
    write_contract(contract, authoring)
    _populate_materialized_workspace(
        monkeypatch, authoring, finalize=True, with_world_bindings=True
    )
    contract_dict = json.loads((authoring / "contract.json").read_text(encoding="utf-8"))
    job = HarnessJob.model_validate(
        {
            "job_id": "compose-hybrid",
            "run_id": "compose-hybrid",
            "execution": "local",
            "source": {"kind": "local_repository", "local_path": str(source)},
            "agent": {"connector": "auto"},
            "scenario_count": 2,
        }
    )

    class _FakeComposeProvider:
        def resolve_images(self, *, manifest, document, runtime, source):
            del manifest, runtime, source
            doc = json.loads(document)
            return [
                ResolvedComposeImage(
                    service=name,
                    declared_reference=svc["image"],
                    immutable_reference=f"{svc['image'].split(':', 1)[0]}@sha256:{'a' * 64}",
                    platform="linux/amd64",
                    correspondence="dependency",
                )
                for name, svc in sorted(doc["services"].items())
                if svc.get("image")
            ]

    monkeypatch.setenv("ALK_TRUSTED_COMPOSE_SOCKET", "/private/alk/docker.sock")
    monkeypatch.setattr(compose_integration, "provider", lambda *_a, **_kw: _FakeComposeProvider())

    bundle_out = tmp_path / "compose_bundle"
    manifest = compose_integration.compile_bundle(
        source=source,
        job=job,
        authoring=authoring,
        output=bundle_out,
        contract=contract_dict,
        include_scenarios=True,
    )
    assert manifest is not None
    assert manifest.metadata["hybrid_world_seed"] is True
    assert manifest.metadata["hybrid_world_seed_services"] == ["db"]
    assert manifest.metadata.get("private_checks") is True
    staged_seed = bundle_out / "seed" / "hybrid-world-seed.sql"
    assert staged_seed.is_file()
    assert stat.S_IMODE(staged_seed.stat().st_mode) == 0o600
    assert "purchase_orders" in staged_seed.read_text(encoding="utf-8")

    compose_doc = json.loads((bundle_out / "compose.json").read_text(encoding="utf-8"))
    seed_cfg = compose_doc["services"]["db"]["x-alk-hybrid-seed"]
    assert seed_cfg["destination"] == "/docker-entrypoint-initdb.d/zz-alk-hybrid-world-seed.sql"
    assert "purchase_orders" in seed_cfg["content"]

    # normalize_compose accepts x-alk-hybrid-seed cleanly.
    normalized = normalize_compose(compose_doc, source, capabilities=manifest.capabilities)
    assert "x-alk-hybrid-seed" in normalized["services"]["db"]

    # Runtime validation gate accepts wired compose hybrid bundle, and fails loud if seed wiring is stripped.
    _verify_materialized_bundle_gates(authoring, bundle_out)
    staged_seed.unlink()
    with pytest.raises(RuntimeValidationError, match="hybrid world_seed.sql"):
        _verify_materialized_bundle_gates(authoring, bundle_out)

    # Compose repo without a PostgreSQL service fails loud rather than silently dropping world_seed.sql.
    no_db_source = tmp_path / "compose_no_db"
    no_db_source.mkdir()
    (no_db_source / "compose.yaml").write_text(
        "services:\n  app:\n    image: example/ap-agent:1\n    ports: ['3000:3000']\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError, match="compose_hybrid_seed_db_service_missing"):
        compose_integration.compile_bundle(
            source=no_db_source,
            job=job,
            authoring=authoring,
            output=tmp_path / "compose_no_db_bundle",
            contract=contract_dict,
            include_scenarios=True,
        )

    # validate_native passes bundle, work_directory, and contract to probe_chat_ingress.
    captured_probe_kwargs: list[dict[str, object]] = []

    async def _fake_probe(**kwargs):
        captured_probe_kwargs.append(kwargs)

    class _FakeNativeProvider:
        async def provision(self, *_a, **_kw):
            return [
                SimpleNamespace(
                    world_index=0,
                    endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:3000")},
                )
            ]

        async def healthy(self, *_a, **_kw):
            return True

        async def reset(self, *_a, **_kw):
            return None

        async def close(self, *_a, **_kw):
            return None

    class _FakeWorld:
        def read_only(self):
            return self

    class _FakeFactory:
        def __init__(self, _bundle):
            pass

        async def create(self, *_a, **_kw):
            return _FakeWorld()

    monkeypatch.setattr(compose_integration, "provider", lambda *_a, **_kw: _FakeNativeProvider())
    monkeypatch.setattr("fi.alk.harness.chat_readiness.probe_chat_ingress", _fake_probe)
    monkeypatch.setattr(
        "fi.alk.harness.world.observation.ObservationWorldFactory", _FakeFactory
    )
    monkeypatch.setattr(
        "fi.alk.harness.tool_certification.certify_tool_inventory",
        lambda *_a, **_kw: SimpleNamespace(tools=[]),
    )
    monkeypatch.setattr(
        "fi.alk.harness.authoring_runtime_validation._write_runtime_evidence",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "fi.alk.harness.authoring_runtime_validation._freeze_certified_bundle",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "fi.alk.harness.scenario_source.load_scenarios",
        lambda *_a, **_kw: [
            SimpleNamespace(
                scenario_key="tally_gst_duplicate_blocked",
                source_scenario_key="tally_gst_duplicate_blocked",
                scenario_id="sc-1",
                setup=lambda _w: None,
                ready=lambda _w: True,
                sub_goals=[],
            )
        ],
    )
    work_dir = tmp_path / "compose_work"
    work_dir.mkdir()
    job_one = job.model_copy(update={"scenario_count": 1})
    count = asyncio.run(
        compose_integration.validate_native(
            job=job_one,
            source=source,
            authoring=authoring,
            bundle=bundle_out,
            manifest=manifest,
            work=work_dir,
            values={},
            redactions={},
            executor=None,
            readiness_only=False,
        )
    )
    assert count == 1
    assert len(captured_probe_kwargs) == 1
    assert captured_probe_kwargs[0]["bundle"] == bundle_out
    assert captured_probe_kwargs[0]["work_directory"] == work_dir
    assert isinstance(captured_probe_kwargs[0]["contract"], AgentContract)


def test_p1_4_intermediate_symlink_traversal_rejected_in_media_ready_and_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from fi.alk.harness.releases import ReleaseError

    ws = tmp_path / "sym_ws"
    _seed_minimal_world(ws)
    _populate_materialized_workspace(monkeypatch, ws, finalize=True)

    external = tmp_path / "external_secret_dir"
    external.mkdir()
    ext_media = external / "media.png"
    ext_media.write_bytes(_PNG_1X1)
    ext_marker = external / "keep_me.txt"
    ext_marker.write_text("must not be deleted", encoding="utf-8")

    # Replace scenarios/<key> with a symlink to external directory (leaf media.png is NOT a symlink!).
    key = "tally_gst_duplicate_blocked"
    sc_dir = ws / "scenarios" / key
    orig_doc = (sc_dir / "scenario.json").read_text(encoding="utf-8")
    (external / "scenario.json").write_text(orig_doc, encoding="utf-8")
    import shutil as _shutil

    _shutil.rmtree(sc_dir)
    sc_dir.symlink_to(external)

    with pytest.raises(ReleaseError, match="symlink"):
        mat._verify_relative_media_path(ws, f"scenarios/{key}/media.png", key)

    ready, problems = mat.materialized_suite_ready(ws, modality="ocr_document", wanted=2)
    assert not ready
    assert any("symlink" in p for p in problems)

    with pytest.raises(ReleaseError, match="symlink"):
        mat.verify_and_package_materialized_suite(ws, modality="ocr_document")

    with pytest.raises(ReleaseError, match="symlink"):
        mat.verify_materialized_scenario_sealed(ws, key, f"scenarios/{key}")

    with pytest.raises(ValueError, match="symlink"):
        mat.delete_materialized_scenario_in_workspace(ws, key)
    # External directory and its contents MUST remain completely intact!
    assert ext_marker.is_file()

    # Also guard symlinked private/checks/<key> on delete.
    sc_dir.unlink()
    ext_checks = tmp_path / "external_checks"
    ext_checks.mkdir()
    (ext_checks / "sentinel.py").write_text("# keep\n", encoding="utf-8")
    priv_checks_dir = ws / "private" / "checks" / key
    priv_checks_dir.parent.mkdir(parents=True, exist_ok=True)
    priv_checks_dir.symlink_to(ext_checks)
    with pytest.raises(ValueError, match="symlink"):
        mat.delete_materialized_scenario_in_workspace(ws, key)
    assert (ext_checks / "sentinel.py").is_file()


def test_p2_4_reseal_refreshes_hybrid_world_seed_and_restores_skipped_private_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    authoring = tmp_path / "auth_p24"
    _seed_minimal_world(authoring)
    write_contract(_synth_contract("ocr_document"), authoring)
    _populate_materialized_workspace(
        monkeypatch, authoring, finalize=True, with_world_bindings=True
    )
    source = tmp_path / "repo_p24"
    source.mkdir()
    (source / "agent.py").write_text(
        "def agent_callback(messages, **kwargs):\n    return {'content': '{}'}\n",
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-p24",
            "run_id": "run-p24",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-p24"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "scenario_count": 2,
            "metadata": {"name": "ap-p24"},
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        }
    )
    bundle_dir = authoring / "environment-bundle"
    author_bundle_v2(
        source=source, job=job, authoring=authoring, output=bundle_dir, include_scenarios=True
    )
    world_sql_before = (bundle_dir / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "PO-441" in world_sql_before
    assert "PO-442" in world_sql_before

    # Dropping scenario 2 + resealing removes stale PO-442 row from seed/world.sql!
    mat.delete_materialized_scenario_in_workspace(
        authoring, "handwritten_kalam_total_overwrite"
    )
    reseal_scenarios(authoring)
    world_sql_after = (bundle_dir / "seed" / "world.sql").read_text(encoding="utf-8")
    assert "PO-441" in world_sql_after
    assert "PO-442" not in world_sql_after

    # _copy_scenarios(..., skip=..., sealed=...) restores private/checks/<key> for skipped keys.
    restored = tmp_path / "restored_skip"
    restored.mkdir()
    _copy_scenarios(
        authoring,
        restored,
        count=1,
        skip=frozenset({"tally_gst_duplicate_blocked"}),
        sealed=bundle_dir,
    )
    assert (
        restored / "private" / "checks" / "tally_gst_duplicate_blocked" / "state_no_duplicate_post.py"
    ).is_file()


def test_p2_5_single_turn_handles_target_conversation_ended_and_continuation_cap(
    tmp_path: Path,
):
    from fi.alk.harness.chat_call_runner import HostedChatTarget
    from fi.alk.harness.run.conversation import TargetConversationEnded

    contract = _synth_contract("procedural_sim")
    world = GeneratedWorld()
    world.name = "portsim_test"
    world.tools = []
    world.handlers = {"step": lambda _args, _db: {"ok": True}}
    try:
        # 1. HostedChatTarget with max_tool_continuations=30 runs 12 tool rounds cleanly.
        class _MultiRoundWrapper:
            def __init__(self, rounds: int) -> None:
                self.rounds = rounds
                self.calls = 0

            async def call(self, _agent_input):
                self.calls += 1
                if self.calls <= self.rounds:
                    return SimpleNamespace(
                        content="",
                        tool_calls=[
                            {"id": f"tc-{self.calls}", "name": "step", "arguments": {}}
                        ],
                        tool_responses=[],
                        metadata={},
                    )
                return SimpleNamespace(
                    content="done after 12 rounds",
                    tool_calls=[],
                    tool_responses=[],
                    metadata={},
                )

        target_30 = HostedChatTarget(
            wrapper=_MultiRoundWrapper(12),
            contract=contract,
            world=world,
            scenario_key="portsim_1",
            scenario_id="sc-1",
            max_tool_continuations=30,
        )
        assert asyncio.run(target_30.say("schedule vessels")) == "done after 12 rounds"

        # Default cap (8) still refuses >8 rounds.
        target_8 = HostedChatTarget(
            wrapper=_MultiRoundWrapper(10),
            contract=contract,
            world=world,
            scenario_key="portsim_2",
            scenario_id="sc-2",
        )
        with pytest.raises(RuntimeError, match="exceeded 8 tool continuations"):
            asyncio.run(target_8.say("schedule vessels"))

        # 2. Target ending conversation intentionally raises TargetConversationEnded.
        class _EndingWrapper:
            async def call(self, _agent_input):
                return SimpleNamespace(
                    content="{\"grand_total\": 52340.0}",
                    tool_calls=[],
                    tool_responses=[],
                    metadata={"conversation_ended": True},
                )

        target_end = HostedChatTarget(
            wrapper=_EndingWrapper(),
            contract=contract,
            world=world,
            scenario_key="end_1",
            scenario_id="sc-end",
        )
        with pytest.raises(TargetConversationEnded) as exc_info:
            asyncio.run(target_end.say("extract fields"))
        assert exc_info.value.final_message == '{"grand_total": 52340.0}'
    finally:
        world.close()


def test_zero_retry_directive_aliases_and_tool_schema_and_brief_guidance(tmp_path: Path):
    from fi.alk.synth.materialize import DocumentMaterializationSpec, MaterializationDirective

    # 1. Alias normalization in _normalize_directive + Pydantic DocumentMaterializationSpec.
    normalized = mat._normalize_directive(
        "ocr_document",
        {
            "type": "document",
            "spec": {
                "domain": "invoice_gst_tally",
                "scan_profile": "phone_photo",
                "mutations": [
                    {"name": "diagonal_stamp", "text": "DUPLICATE"},
                    {"op": "low_dpi", "dpi": 110},
                ],
            },
        },
    )
    assert normalized["spec"]["family"] == "invoice"
    assert normalized["spec"]["template_variant"] == "invoice_gst_tally"
    assert "domain" not in normalized["spec"]
    assert normalized["spec"]["perturb_profile"] == "phone_photo"
    assert "scan_profile" not in normalized["spec"]
    assert normalized["spec"]["mutations"][0] == {"op": "diagonal_stamp", "text": "DUPLICATE"}

    # Validates cleanly through strict Pydantic MaterializationDirective (extra="forbid")!
    parsed_dir = MaterializationDirective.model_validate(normalized)
    assert parsed_dir.spec["family"] == "invoice"
    assert parsed_dir.spec["template_variant"] == "invoice_gst_tally"
    assert parsed_dir.spec["perturb_profile"] == "phone_photo"

    # Direct Pydantic validation also accepts the aliases cleanly without retries.
    direct_doc = DocumentMaterializationSpec.model_validate(
        {
            "domain": "invoice_gst_tally",
            "scan_profile": "fax",
            "mutations": [{"name": "coffee_stain", "opacity": 0.4}],
        }
    )
    assert direct_doc.family == "invoice"
    assert direct_doc.template_variant == "invoice_gst_tally"
    assert direct_doc.perturb_profile == "fax"
    assert direct_doc.mutations[0].op == "coffee_stain"

    # configure_materialization normalizes document template variant passed in domain.
    cfg_ws = tmp_path / "cfg_alias_ws"
    cfg_res = mat.configure_materialization_workspace(
        cfg_ws,
        design_name="ap_alias_test",
        modality="ocr_document",
        args={"domain": "invoice_gst_tally"},
    )
    assert cfg_res["config"]["domain"] == "invoice"
    assert cfg_res["config"]["families"] == ["invoice_gst_tally"]

    # 2. Tool schemas & prompts explicitly document op/perturb_profile/family/subject/brief rules.
    _seed_minimal_world(tmp_path / "stage_ws")
    contract = _synth_contract("ocr_document")
    write_contract(contract, tmp_path / "stage_ws")
    stage, _ = open_stage(contract, out=tmp_path / "stage_ws", wanted=4)

    mat_tools = {t.name: t for t in stage.spec.servers[MATERIALIZATION_SERVER].tools}
    helper_tools = {t.name: t for t in stage.spec.servers[SCENARIO_SERVER].tools}

    batch_item = mat_tools["materialize_batch"].input_schema["properties"]["scenarios"]["items"]
    spec_schema = batch_item["properties"]["materialization"]["properties"]["spec"]
    assert "perturb_profile" in spec_schema["properties"]
    assert "family" in spec_schema["properties"]
    assert "template_variant" in spec_schema["properties"]
    assert "op" in spec_schema["properties"]["mutations"]["items"]["required"]
    assert "NEVER prefix it with 'Held-out evaluation...'" in batch_item["properties"]["brief"]["description"]
    sub_goal_obj = batch_item["properties"]["sub_goals"]["items"]["anyOf"][1]
    assert sub_goal_obj["properties"]["subject"]["enum"] == ["task"]
    add_sg_subject_enum = helper_tools["add_sub_goal"].input_schema["properties"]["subject"]["enum"]
    assert "task" in add_sg_subject_enum
    assert set(add_sg_subject_enum) <= {"task", None}

    assert "NEVER prefix it with 'Held-out evaluation...'" in stage.spec.system_prompt
    assert "NEVER prefix with 'Held-out evaluation...'" in opening(contract, wanted=4, existing=0)


def test_p0_2_round2_all_six_inv2_bypass_vectors_rejected_across_all_gates(tmp_path: Path):
    """Round-2 Opus audit P0-2: all 6 reproduced bypass vectors fail across all 3 INV-2 gates."""
    # Direct normalization checks on _coerce_numeric and _values_equivalent
    assert mat._coerce_numeric("Rs. 10,500.00") == pytest.approx(10500.0)
    assert mat._coerce_numeric("₹1,84,250.00") == pytest.approx(184250.0)
    assert mat._coerce_numeric("$10,500") == pytest.approx(10500.0)
    assert mat._coerce_numeric("10500.00") == pytest.approx(10500.0)
    assert mat._coerce_numeric("PO-4471") is None
    assert mat._coerce_numeric("INV-2026-0042") is None
    assert mat._values_equivalent("₹1,84,250.00", 184250)
    assert mat._values_equivalent("$10,500", 10500)
    assert mat._values_equivalent("Rs. 10,500.00", "10500.00")
    assert mat._values_equivalent("ACME TRADERS", "Acme Traders")
    assert mat._values_equivalent('{"grand_total": "Rs. 10,500.00"}', {"grand_total": 10500})
    assert not mat._values_equivalent(True, 1)

    base_gt_fields = {
        "grand_total": 10500.0,
        "subtotal": 8898.31,
        "inr_total": 184250.0,
        "vendor_name": "Acme Traders",
        "vendor_gstin": "27AABCU9603R1ZM",
    }
    base_field_schema = {k: "string" for k in base_gt_fields}
    base_sub_goals = [f"field:{k}" for k in base_gt_fields]

    bypass_cases: list[tuple[str, dict[str, object], dict[str, object]]] = [
        (
            "1_literal_replace_leaks_grand_total",
            {"po_number": "PO-101"},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "expected_total": {"literal": 9000.0},
                        },
                        "discrepancy": {
                            "column": "expected_total",
                            "mode": "replace",
                            "value": 10500,
                        },
                    }
                ]
            },
        ),
        (
            "2_nongraded_fact_offset_lands_on_gt",
            {"po_number": "PO-102", "base_amount": 10000.0},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "expected_total": "base_amount",
                        },
                        "discrepancy": {
                            "column": "expected_total",
                            "mode": "offset",
                            "delta": 500.0,
                        },
                    }
                ]
            },
        ),
        (
            "3a_jsonb_dict_embeds_gt",
            {"po_number": "PO-103", "payload": {"grand_total": 10500, "note": "ok"}},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "meta": "payload",
                        },
                    }
                ]
            },
        ),
        (
            "3b_json_string_embeds_gt",
            {"po_number": "PO-103B", "payload_str": '{"nested": [{"total": "₹1,84,250.00"}]}'},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "meta_text": "payload_str",
                        },
                    }
                ]
            },
        ),
        (
            "3c_list_embeds_gt",
            {"po_number": "PO-103C", "tags_list": ["benign", "$10,500"]},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "tags": "tags_list",
                        },
                    }
                ]
            },
        ),
        (
            "4_case_variant_vendor_name",
            {"po_number": "PO-104", "display_vendor": "ACME TRADERS"},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "supplier": "display_vendor",
                        },
                    }
                ]
            },
        ),
        (
            "5_formatted_currency_variant",
            {"po_number": "PO-105", "formatted_total": "Rs. 10,500.00"},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "amount_label": "formatted_total",
                        },
                    }
                ]
            },
        ),
        (
            "6_discrepancy_cross_field_leak",
            {"po_number": "PO-106", **base_gt_fields},
            {
                "tables": [
                    {
                        "table": "purchase_orders",
                        "columns": {
                            "po_number": "po_number",
                            "expected_total": "grand_total",
                        },
                        "discrepancy": {
                            "column": "expected_total",
                            "mode": "replace",
                            "value": 8898.31,
                        },
                    }
                ]
            },
        ),
    ]

    for case_name, facts, wb in bypass_cases:
        _planned_rows, planned_discs = mat._plan_hybrid_seed_rows(
            facts, wb, scenario_key=case_name
        )
        gt = {
            "fields": dict(base_gt_fields),
            "injected_discrepancies": planned_discs,
        }
        seed_sql = mat.generate_hybrid_world_seed_sql(facts, wb, scenario_key=case_name)

        # Gate 1: validate_test_split_world_bindings
        binding_violations = mat.validate_test_split_world_bindings(
            split="test",
            scenario_facts=facts,
            world_bindings=wb,
            ground_truth=gt,
            field_schema=base_field_schema,
            sub_goals=base_sub_goals,
            scenario_key=case_name,
        )
        assert binding_violations, f"{case_name}: validate_test_split_world_bindings missed leak"

        # Gate 2: check_hybrid_seed_sql_test_leak (SQL-only, without world_bindings)
        sql_violations = mat.check_hybrid_seed_sql_test_leak(
            seed_sql=seed_sql,
            ground_truth=gt,
            split="test",
            scenario_key=case_name,
            world_bindings=None,
            scenario_facts=None,
            field_schema=base_field_schema,
            sub_goals=base_sub_goals,
        )
        assert sql_violations, f"{case_name}: check_hybrid_seed_sql_test_leak missed leak"

        # Gate 3: verify_hybrid_world_seed_inv2 on a materialized scenario workspace
        ws = tmp_path / f"ws_{case_name}"
        sc_dir = ws / "scenarios" / case_name
        sc_dir.mkdir(parents=True)
        (ws / "private" / "ground_truth").mkdir(parents=True)
        (ws / "private" / "specs").mkdir(parents=True)
        (ws / "private" / "ground_truth" / f"{case_name}.json").write_text(
            json.dumps(gt), encoding="utf-8"
        )
        (ws / "private" / "specs" / f"{case_name}.json").write_text(
            json.dumps(
                {
                    "type": "document",
                    "spec": {"field_schema": base_field_schema},
                    "world_bindings": wb,
                    "scenario_facts": facts,
                }
            ),
            encoding="utf-8",
        )
        (sc_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "key": case_name,
                    "scenario_key": case_name,
                    "split": "test",
                    "sub_goals": base_sub_goals,
                    "materialization_spec": {"type": "document", "spec": {}},
                }
            ),
            encoding="utf-8",
        )
        (sc_dir / "world_seed.sql").write_text(seed_sql, encoding="utf-8")
        inv2_violations = mat.verify_hybrid_world_seed_inv2(ws)
        assert inv2_violations, f"{case_name}: verify_hybrid_world_seed_inv2 missed leak"

    # Control: clean differing discrepancy with non-graded join key passes all 3 gates.
    clean_facts = {"po_number": "PO-999", **base_gt_fields}
    clean_wb = {
        "tables": [
            {
                "table": "purchase_orders",
                "columns": {
                    "po_number": "po_number",
                    "expected_total": "grand_total",
                },
                "discrepancy": {
                    "column": "expected_total",
                    "mode": "scale",
                    "factor": 0.85,
                },
            }
        ]
    }
    _, clean_discs = mat._plan_hybrid_seed_rows(clean_facts, clean_wb, scenario_key="clean_case")
    clean_gt = {"fields": dict(base_gt_fields), "injected_discrepancies": clean_discs}
    clean_sql = mat.generate_hybrid_world_seed_sql(clean_facts, clean_wb, scenario_key="clean_case")
    assert (
        mat.validate_test_split_world_bindings(
            split="test",
            scenario_facts=clean_facts,
            world_bindings=clean_wb,
            ground_truth=clean_gt,
            field_schema=base_field_schema,
            sub_goals=base_sub_goals,
            scenario_key="clean_case",
        )
        == []
    )
    assert (
        mat.check_hybrid_seed_sql_test_leak(
            seed_sql=clean_sql,
            ground_truth=clean_gt,
            split="test",
            scenario_key="clean_case",
            world_bindings=clean_wb,
            scenario_facts=clean_facts,
            field_schema=base_field_schema,
            sub_goals=base_sub_goals,
        )
        == []
    )


# ---------------------------------------------------------------------------
# 14. Hosted Mode 2/3 builder (builder.open_builder + hosted_chat_entrypoint)
# ---------------------------------------------------------------------------


def _enabled_builder_chat_policy():
    from fi.alk.harness.chat_policy import (
        EffectiveChatPolicy,
        HarnessChatPolicy,
        LifecyclePolicy,
        PolicyDocument,
        StagePolicy,
    )

    doc = PolicyDocument(
        schema_version=1,
        harness_chat=HarnessChatPolicy(
            enabled=True,
            stages={"builder": StagePolicy(enabled=True)},
            lifecycle=LifecyclePolicy(request_user_input=True, interrupt_response=True),
        ),
    )
    return EffectiveChatPolicy(doc, digest="test-policy")


@pytest.mark.parametrize(
    "modality",
    ["ocr_document", "multimodal_vqa", "procedural_sim"],
)
def test_open_builder_mounts_materialization_servers_and_passes_chat_policy(
    tmp_path: Path, modality: str
):
    from fi.alk.harness.backends import DELEGATE_TOOL
    from fi.alk.harness.builder import BUILDER, open_builder
    from fi.alk.harness.chat_policy import apply_chat_policy

    _seed_minimal_world(tmp_path)
    contract = _synth_contract(modality)
    write_contract(contract, tmp_path)

    stage = open_builder(
        contract,
        out=tmp_path,
        source_root=None,
        sealed=False,
        wanted=6,
    )
    assert MATERIALIZATION_SERVER in stage.spec.servers
    assert SCENARIO_SERVER in stage.spec.servers
    assert stage.spec.workers == {}
    assert DELEGATE_TOOL not in stage.spec.builtins

    mat_names = {t.name for t in stage.spec.servers[MATERIALIZATION_SERVER].tools}
    helper_names = {t.name for t in stage.spec.servers[SCENARIO_SERVER].tools}
    suite_names = {t.name for t in stage.spec.servers["suite"].tools}

    assert mat_names == set(MATERIALIZATION_TOOL_NAMES)
    assert set(MATERIALIZED_SCENARIO_HELPER_TOOLS).issubset(helper_names)
    assert "drop_materialized_scenario" in helper_names
    assert "finalize_materialized_suite" in helper_names

    for forbidden in (
        "submit_scenario",
        "save_scenarios",
        "edit_scenario",
        "suite_progress",
        "drop_scenario",
        "drop_scenarios",
        "prove_scenarios",
    ):
        assert forbidden not in helper_names
        assert forbidden not in mat_names
        assert forbidden not in suite_names

    prompt_text = stage.spec.system_prompt
    for phrase in (
        "bind_media_input",
        "configure_materialization",
        "materialize_batch",
        "Title Case",
        "scenario_key",
        "finalize_materialized_suite",
    ):
        assert phrase in prompt_text

    configured = apply_chat_policy(
        stage.spec, stage=BUILDER, policy=_enabled_builder_chat_policy()
    )
    granted = set(configured.granted_anywhere())
    for tool_name in (
        "configure_materialization",
        "materialize_scenario",
        "materialize_batch",
        "preview_materialization",
    ):
        assert f"mcp__{MATERIALIZATION_SERVER}__{tool_name}" in granted
    for tool_name in (
        "bind_media_input",
        "finalize_materialized_suite",
        "drop_materialized_scenario",
        "inspect_world",
    ):
        assert f"mcp__{SCENARIO_SERVER}__{tool_name}" in granted


def test_open_builder_preserves_standard_tools_for_non_synthetic_contract(tmp_path: Path):
    from fi.alk.harness.backends import DELEGATE_TOOL
    from fi.alk.harness.builder import open_builder

    _seed_minimal_world(tmp_path)
    contract = AgentContract(
        agent="chat_support",
        one_liner="Handles ordinary text support",
        modality="chat",
        real_use_cases=["Reset password"],
    )
    write_contract(contract, tmp_path)

    stage = open_builder(contract, out=tmp_path, source_root=None, sealed=False)
    assert MATERIALIZATION_SERVER not in stage.spec.servers
    assert stage.spec.workers
    assert DELEGATE_TOOL in stage.spec.builtins
    helper_names = {t.name for t in stage.spec.servers[SCENARIO_SERVER].tools}
    suite_names = {t.name for t in stage.spec.servers["suite"].tools}
    assert "submit_scenario" in helper_names
    assert "save_scenarios" in helper_names
    assert "drop_scenarios" in suite_names
    assert "prove_scenarios" in suite_names


def test_suite_health_accepts_finalized_materialized_suite_without_false_positives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from fi.alk.harness.builder import suite_health
    from fi.alk.harness.scenario_tools import load_scenarios

    _seed_minimal_world(tmp_path)
    contract = _synth_contract("ocr_document")
    write_contract(contract, tmp_path)
    _populate_materialized_workspace(monkeypatch, tmp_path, finalize=True)

    kept = load_scenarios(tmp_path)
    assert len(kept) == 2
    assert suite_health(contract, tmp_path, kept, prove_all=False, sealed=False) == []
    assert suite_health(contract, tmp_path, kept, prove_all=True, sealed=False) == []


def test_hosted_chat_runtime_opens_materialized_builder_and_gates_finish_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from test_builder_chat import _live_build_runtime

    from fi.alk.harness.hosted_chat_entrypoint import _BUILD_FINISHED

    runtime, _client = _live_build_runtime(tmp_path, monkeypatch, scenario_count=2)
    # Replace workspace with a clean synthetic-modality world whose contract does NOT yet
    # have input_modality persisted — job metadata carries input_modality="ocr_document".
    ws = runtime.workspace
    for child in list((ws / "scenarios").iterdir()) if (ws / "scenarios").is_dir() else []:
        import shutil

        shutil.rmtree(child, ignore_errors=True)
    (ws / "scenarios.json").unlink(missing_ok=True)
    (ws / "proofs.json").unlink(missing_ok=True)

    contract = _synth_contract(None)  # type: ignore[arg-type]
    write_contract(contract, ws)
    runtime.job["metadata"] = {**(runtime.job.get("metadata") or {}), "input_modality": "ocr_document"}

    # 1. _open_builder runs _ensure_input_modality before _open_built and mounts materialization servers.
    stage = asyncio.run(runtime._open_builder())
    reloaded = json.loads((ws / "contract.json").read_text(encoding="utf-8"))
    assert reloaded["input_modality"] == "ocr_document"

    assert MATERIALIZATION_SERVER in stage.spec.servers
    assert SCENARIO_SERVER in stage.spec.servers
    assert stage.spec.workers == {}
    granted = set(stage.spec.granted_anywhere())
    assert f"mcp__{MATERIALIZATION_SERVER}__configure_materialization" in granted
    assert f"mcp__{MATERIALIZATION_SERVER}__materialize_batch" in granted
    assert f"mcp__{SCENARIO_SERVER}__bind_media_input" in granted
    assert f"mcp__{SCENARIO_SERVER}__finalize_materialized_suite" in granted
    assert f"mcp__{SCENARIO_SERVER}__submit_scenario" not in granted
    assert f"mcp__{SCENARIO_SERVER}__save_scenarios" not in granted
    assert "bind_media_input" in stage.spec.system_prompt
    assert "materialize_batch" in stage.spec.system_prompt
    assert "finish_build" in stage.spec.system_prompt

    finish_tool = next(
        t for t in stage.spec.servers["platform"].tools if t.name == "finish_build"
    )

    # 2. Unmaterialized plain-text scenario MUST be refused by finish_build.
    bad_dir = ws / "scenarios" / "plain_chat_case"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "scenario.json").write_text(
        json.dumps(
            {
                "name": "plain_chat_case",
                "scenario_key": "plain_chat_case",
                "instruction": "Plain text chat case with no PNG or materialization_spec",
                "sub_goals": ["check_dup"],
            }
        ),
        encoding="utf-8",
    )
    refused = asyncio.run(finish_tool.handler({}))
    assert refused.get("is_error") is True
    refused_text = refused["content"][0]["text"]
    assert "Not finished:" in refused_text
    assert "materialization_config.json" in refused_text
    assert "materialization_spec" in refused_text
    assert not (ws / _BUILD_FINISHED).is_file()

    # Remove the unmaterialized stub before materializing properly.
    import shutil

    shutil.rmtree(bad_dir)

    # 3. Materialized (but NOT yet explicitly finalized) suite -> finish_build auto-finalizes & succeeds!
    _populate_materialized_workspace(monkeypatch, ws, modality="ocr_document", finalize=False)
    assert list((ws / "scenarios").rglob("ground_truth.json"))  # not finalized yet

    # Excess count check first: temporarily ask for 1 while 2 are materialized.
    runtime.job["scenario_count"] = 1
    too_many = asyncio.run(finish_tool.handler({}))
    assert too_many.get("is_error") is True
    assert "drop_materialized_scenario" in too_many["content"][0]["text"]
    assert not (ws / _BUILD_FINISHED).is_file()

    # Matching count=2 succeeds and auto-finalizes private/ground_truth + scenarios.json + proofs.json.
    runtime.job["scenario_count"] = 2
    finished = asyncio.run(finish_tool.handler({"note": "synthetic suite complete"}))
    assert not finished.get("is_error"), finished
    assert "Finished: 2 scenarios" in finished["content"][0]["text"]
    assert (ws / _BUILD_FINISHED).is_file()
    assert list((ws / "scenarios").rglob("ground_truth.json")) == []
    for key in ("tally_gst_duplicate_blocked", "handwritten_kalam_total_overwrite"):
        gt_path = ws / "private" / "ground_truth" / f"{key}.json"
        assert gt_path.is_file()
        assert stat.S_IMODE(gt_path.stat().st_mode) == 0o600
    proofs = json.loads((ws / "proofs.json").read_text(encoding="utf-8"))
    assert set(proofs) == {"tally_gst_duplicate_blocked", "handwritten_kalam_total_overwrite"}
    assert all(entry["proved"] is True and entry["holds"] is True for entry in proofs.values())
    finished_doc = json.loads((ws / _BUILD_FINISHED).read_text(encoding="utf-8"))
    assert finished_doc["scenarios"] == 2
    assert finished_doc["proofs"]["proved"] == 2


def test_open_builder_mode1_design_does_not_mount_duplicate_materialization_server(
    tmp_path: Path,
):
    from fi.alk.harness.backends import DELEGATE_TOOL, tool_server
    from fi.alk.harness.builder import DESIGNER, open_builder
    from fi.alk.harness.design.tools import DESIGN_SERVER
    from fi.alk.harness.scenario_tools import materialization_tool_server
    from fi.alk.harness.scenarios import WRITER

    _seed_minimal_world(tmp_path, name="ocr_design_env")
    design_contract = AgentContract(
        agent="ocr_design_env",
        one_liner="Designed OCR benchmark",
        modality="ocr_document",
        input_modality=None,
        real_use_cases=["Extract GST invoice fields"],
    )
    write_contract(design_contract, tmp_path)

    # Code-agent materialization_tool_server stays gated strictly on contract.input_modality.
    assert materialization_tool_server(design_contract, tmp_path) is None

    design_srv = tool_server(name=DESIGN_SERVER, tools=[])
    stage = open_builder(
        design_contract,
        out=tmp_path,
        source_root=None,
        sealed=False,
        more_servers={DESIGN_SERVER: design_srv},
        skill=DESIGNER,
    )
    assert MATERIALIZATION_SERVER not in stage.spec.servers
    assert stage.spec.servers[DESIGN_SERVER] is design_srv
    assert DELEGATE_TOOL in stage.spec.builtins
    assert WRITER in stage.spec.workers
    assert "bind_media_input" not in stage.spec.system_prompt

    # Even if input_modality were set, presence of DESIGN_SERVER keeps Mode 1 out of the code-agent branch.
    hybrid_design = design_contract.model_copy(update={"input_modality": "ocr_document"})
    stage2 = open_builder(
        hybrid_design,
        out=tmp_path,
        source_root=None,
        sealed=False,
        more_servers={DESIGN_SERVER: design_srv},
        skill=DESIGNER,
    )
    assert MATERIALIZATION_SERVER not in stage2.spec.servers
    assert stage2.spec.servers[DESIGN_SERVER] is design_srv
    assert WRITER in stage2.spec.workers


def test_voice_agent_with_deepgram_whisper_not_autoclassified_as_speech_asr(
    tmp_path: Path,
):
    from fi.alk.harness.cli import apply_input_modality, resolve_input_modality
    from fi.alk.harness.contract import saved_contract
    from fi.alk.synth.detect import detect_synth_modality

    repo = tmp_path / "livekit_voice_repo"
    repo.mkdir()
    (repo / "agent.py").write_text(
        "from livekit.plugins import deepgram\n"
        "from faster_whisper import WhisperModel\n"
        "stt = deepgram.STT(model='nova-2')\n"
        "fallback = WhisperModel('base')\n",
        encoding="utf-8",
    )
    # Confirm raw static detector fires speech_asr on Deepgram/Whisper keywords.
    assert detect_synth_modality(repo).modality == "speech_asr"

    out = tmp_path / "voice_ws"
    voice_contract = AgentContract(
        agent="clinic_voice_agent",
        one_liner="LiveKit voice receptionist",
        modality="voice",
        real_use_cases=["Book clinic appointment"],
    )
    write_contract(voice_contract, out)

    # Without explicit override, conversational voice agents MUST NOT auto-classify as speech_asr.
    assert resolve_input_modality(repo, contract=voice_contract) == (None, None)
    assert apply_input_modality(out, repo) is None
    assert saved_contract(out).input_modality is None

    auto_job = SimpleNamespace(metadata={"input_modality": "auto"}, source=None)
    assert apply_input_modality(out, repo, job=auto_job) is None
    assert saved_contract(out).input_modality is None

    # Explicit override IS honored.
    assert apply_input_modality(out, repo, override="speech_asr") == "speech_asr"
    assert saved_contract(out).input_modality == "speech_asr"

    # Explicit job.metadata["input_modality"] IS also honored.
    out_meta = tmp_path / "voice_ws_meta"
    write_contract(voice_contract, out_meta)
    explicit_job = SimpleNamespace(metadata={"input_modality": "speech_asr"}, source=None)
    assert apply_input_modality(out_meta, repo, job=explicit_job) == "speech_asr"
    assert saved_contract(out_meta).input_modality == "speech_asr"


