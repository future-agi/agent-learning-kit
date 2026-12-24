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
                fields={
                    "vendor_gstin": "27AABCU9603R1ZM",
                    "invoice_number": f"INV-2026-00{idx + 1}",
                    "po_number": f"PO-44{idx + 1}",
                    "grand_total": 10000.0 + idx * 500.0,
                }
            )
            for idx, _ in enumerate(directives)
        ],
    )
    cfg_args: dict[str, object] = {
        "domain": "invoice",
        "languages": ["en"],
        "default_scan_profile": "phone_photo",
        "field_schema": {
            "vendor_gstin": "string",
            "invoice_number": "string",
            "po_number": "string",
            "grand_total": "currency",
        },
    }
    if with_world_bindings:
        cfg_args["world_bindings"] = {
            "tables": [
                {
                    "table": "purchase_orders",
                    "columns": {
                        "po_number": "po_number",
                        "vendor_gstin": "vendor_gstin",
                        "expected_total": "grand_total",
                    },
                    "defaults": {"status": "open"},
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
            "verifier_id": "portsim.v1",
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
