"""Tests for Steps 3.1, 3.2, 3.8, and 4.5: AgentContract.surface, submit_contract merge,
soft CUA certification failures sealing eval-only, and proven input-file metadata recording."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness.authoring_runtime_validation import (
    RepairProblem,
    RuntimeValidationError,
    record_proven_input_files,
    stamp_certified_bundle_rl_eligibility,
    validate_and_repair,
)
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BUNDLE_V2_SCHEMA_VERSION,
    BundleProvenanceV2,
    BundleRuntimeV2,
    CapabilityProtocol,
    CapabilityV2,
    EnvironmentBundleV2,
    EvidenceSeam,
    ManagedEngine,
    ManagedProcess,
    ProcessUser,
    ReadinessProbeV2,
    RuntimeKindV2,
    Seed,
    load_bundle_v2,
    seal_bundle_v2,
)
from fi.alk.harness.config import SKILLS_ROOT
from fi.alk.harness.contract import (
    AgentContract,
    SurfaceNeeds,
    SurfaceSite,
    validate_contract,
)
from fi.alk.harness.cua_certification import live_site_certification_report
from fi.alk.harness.repair_controller import RepairBudgets, RepairController
from fi.alk.harness.tools import contract_tools


def _base_contract(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agent": "portal_agent",
        "one_liner": "Operates the Acme order portal.",
        "modality": "chat",
        "real_use_cases": ["Approve pending customer orders"],
        "hard_constraints": ["Never approve flagged orders."],
        "system_prompt_excerpt": "You operate the Acme order portal and never approve flagged orders.",
    }
    payload.update(overrides)
    return payload


def _submit_handler(server: Any):
    instance = server.get("instance") if isinstance(server, dict) else server
    tools = (
        getattr(instance, "_tool_list", None) or getattr(instance, "tools", None) or ()
    )
    for t in tools:
        if getattr(t, "name", None) == "submit_contract":
            return t
    raise AssertionError("submit_contract tool not found")


# ---------------------------------------------------------------------------
# Step 3.1: AgentContract.surface & validate_contract rules
# ---------------------------------------------------------------------------


def test_surface_contract_roundtrip_and_voice_legacy_compat() -> None:
    browser_contract = AgentContract.model_validate(
        _base_contract(
            environment_needs=["browser"],
            surface={
                "sites": [
                    {
                        "name": "Acme Portal",
                        "purpose": "Manage orders",
                        "host": "portal.acme.test",
                        "mode": "simulated",
                        "key_flows": ["approve_order", "refund_order"],
                    }
                ],
                "desktop_apps": [],
                "collateral_kinds": ["upload", "download"],
            },
        )
    )
    assert validate_contract(browser_contract) == []
    dumped = browser_contract.model_dump_json()
    reloaded = AgentContract.model_validate_json(dumped)
    assert reloaded.surface is not None
    assert reloaded.surface.sites[0].host == "portal.acme.test"
    assert reloaded.surface.collateral_kinds == ["upload", "download"]

    # Voice contract with surface=None remains valid
    voice = AgentContract.model_validate(
        _base_contract(modality="voice", environment_needs=[], surface=None)
    )
    assert validate_contract(voice) == []

    # Older sealed contract without surface field loads cleanly
    legacy = AgentContract.model_validate(
        _base_contract(modality="chat", environment_needs=["browser"])
    )
    assert legacy.surface is None


def test_validate_contract_surface_mismatch_and_live_host_rules() -> None:
    # Legacy origin/dev browser contract with surface=None remains valid for backwards compat
    missing_surface = AgentContract.model_validate(
        _base_contract(environment_needs=["browser"], surface=None)
    )
    assert validate_contract(missing_surface) == []

    # surface set but environment_needs is empty -> contract_surface_mismatch
    extra_surface = AgentContract.model_validate(
        _base_contract(
            environment_needs=[],
            surface=SurfaceNeeds(
                sites=[
                    SurfaceSite(
                        name="Portal", purpose="Orders", host="portal.acme.test"
                    )
                ]
            ),
        )
    )
    assert any(
        "contract_surface_mismatch" in p for p in validate_contract(extra_surface)
    )

    # browser need with empty sites -> contract_surface_mismatch
    empty_sites = AgentContract.model_validate(
        _base_contract(environment_needs=["browser"], surface=SurfaceNeeds(sites=[]))
    )
    assert any("contract_surface_mismatch" in p for p in validate_contract(empty_sites))

    # desktop need with empty sites -> valid
    desktop_ok = AgentContract.model_validate(
        _base_contract(
            environment_needs=["desktop"],
            surface=SurfaceNeeds(desktop_apps=["libreoffice"]),
        )
    )
    assert validate_contract(desktop_ok) == []

    # live site with invalid hosts (IP, loopback, bare/double wildcard, single label, local) -> contract_live_host_invalid
    for bad_host in (
        "127.0.0.1",
        "10.0.0.5",
        "intranet",
        "internal",
        "localhost",
        "*",
        "*.*",
        "*.*.acme.com",
        "*.com",
        "*.local",
        "*.internal",
        "*.localhost",
        "*.app.local",
        "*.app.internal",
        "*.app.localhost",
    ):
        bad = AgentContract.model_validate(
            _base_contract(
                environment_needs=["browser"],
                surface=SurfaceNeeds(
                    sites=[
                        SurfaceSite(
                            name="Bad", purpose="Test", host=bad_host, mode="live"
                        )
                    ]
                ),
            )
        )
        assert any("contract_live_host_invalid" in p for p in validate_contract(bad)), (
            f"expected contract_live_host_invalid for {bad_host!r}"
        )

    # live site with exact public host or valid *.domain wildcard -> valid
    for good_host in ("staging.example.com", "*.acme.com", "*.sub.acme.com"):
        live_ok = AgentContract.model_validate(
            _base_contract(
                environment_needs=["browser"],
                surface=SurfaceNeeds(
                    sites=[
                        SurfaceSite(
                            name="Public",
                            purpose="Staging",
                            host=good_host,
                            mode="live",
                        )
                    ]
                ),
            )
        )
        assert validate_contract(live_ok) == [], f"expected {good_host!r} to be valid"


# ---------------------------------------------------------------------------
# Step 3.2: submit_contract accepts surface & merges job.json metadata
# ---------------------------------------------------------------------------


def test_submit_contract_accepts_surface_and_merges_job_metadata(
    tmp_path: Path,
) -> None:
    out = tmp_path / "authoring"
    out.mkdir()
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "simulated_sites": [{"host": "portal.acme.test", "name": "Acme"}],
                    "browser_allowed_sites": ["staging.example.com"],
                }
            }
        ),
        encoding="utf-8",
    )
    server = contract_tools(out)
    submit = _submit_handler(server)

    payload = _base_contract(
        modality="browser",
        surface={
            "sites": [
                {
                    "name": "Portal",
                    "purpose": "Manage orders",
                    "host": "portal.acme.test",
                    "mode": "live",  # user metadata says simulated -> user metadata must win
                    "key_flows": ["approve_order"],
                }
            ],
            "collateral_kinds": ["upload"],
        },
    )
    # First call triggers second-look for browser modality
    first = asyncio.run(submit.handler(payload))
    assert first.get("is_error")
    text = first["content"][0]["text"]
    assert "second-look" in text
    # Extract receipt from second-look prompt
    import re

    match = re.search(r"second_look_read[\"':\s=`]+([A-Za-z0-9_-]+)", text)
    assert match, text
    receipt = match.group(1)

    second = asyncio.run(submit.handler({**payload, "second_look_read": receipt}))
    assert not second.get("is_error"), second

    saved = AgentContract.model_validate_json(
        (out / "contract.json").read_text(encoding="utf-8")
    )
    assert saved.modality == "chat"
    assert saved.environment_needs == ["browser"]
    assert saved.surface is not None
    by_host = {s.host: s for s in saved.surface.sites}
    assert set(by_host) == {"portal.acme.test", "staging.example.com"}
    assert by_host["portal.acme.test"].mode == "simulated"  # user metadata won
    assert by_host["portal.acme.test"].key_flows == ["approve_order"]
    assert by_host["staging.example.com"].mode == "live"
    assert saved.surface.collateral_kinds == ["upload"]

    skill_text = (SKILLS_ROOT / "understand-agent" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "When the agent uses a browser or desktop, fill `surface`" in skill_text


def test_submit_contract_accepts_wildcard_browser_allowed_sites(
    tmp_path: Path,
) -> None:
    import re

    out = tmp_path / "authoring_wildcard"
    out.mkdir()
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "browser_allowed_sites": ["*.acme.com"],
                }
            }
        ),
        encoding="utf-8",
    )
    server = contract_tools(out)
    submit = _submit_handler(server)

    payload = _base_contract(modality="browser")
    first = asyncio.run(submit.handler(payload))
    assert first.get("is_error")
    match = re.search(
        r"second_look_read[\"':\s=`]+([A-Za-z0-9_-]+)",
        first["content"][0]["text"],
    )
    assert match, first
    second = asyncio.run(
        submit.handler({**payload, "second_look_read": match.group(1)})
    )
    assert not second.get("is_error"), second

    saved = AgentContract.model_validate_json(
        (out / "contract.json").read_text(encoding="utf-8")
    )
    assert saved.surface is not None
    assert len(saved.surface.sites) == 1
    assert saved.surface.sites[0].host == "*.acme.com"
    assert saved.surface.sites[0].mode == "live"
    assert saved.surface.sites[0].name == "acme"
    assert validate_contract(saved) == []


# ---------------------------------------------------------------------------
# Step 3.8: Soft certification failures seal eval-only with rl_eligible: false
# ---------------------------------------------------------------------------


def _make_minimal_certified_bundle(authoring: Path) -> Path:
    certified = authoring / "generic-harness" / "certified-bundle"
    certified.mkdir(parents=True, exist_ok=True)
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="demo-cua",
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS, evidence_seam=EvidenceSeam.TOOL_TRACE
        ),
        processes=[
            ManagedProcess(
                name="world-db",
                engine=ManagedEngine.POSTGRES,
                version="16",
                user=ProcessUser.SVC_DATA,
            )
        ],
        seed=Seed(stores=[]),
        capabilities={
            "world_db": CapabilityV2(
                protocol=CapabilityProtocol.POSTGRES,
                service="world-db",
                container_port=5432,
                configuration_name="WORLD_DATABASE_URL",
            )
        },
        readiness=[ReadinessProbeV2(capability="world_db", timeout_seconds=30)],
        files=[],
        provenance=BundleProvenanceV2(
            source_kind="repo",
            source_digest="0" * 64,
            generator="test",
            generator_version="1",
        ),
        metadata={"environment_needs": ["browser"]},
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (certified / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return certified


def test_soft_only_after_budget_seals_eval_only_with_rl_ineligible(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    _make_minimal_certified_bundle(authoring)
    cert_path = authoring / "generic-harness" / "cua-certification.json"
    cert_path.write_text(
        json.dumps(
            {
                "schema_version": "alk.cua-certification.v1",
                "certified": False,
                "checks": [],
            }
        ),
        encoding="utf-8",
    )

    attempts = 0

    async def validate(_job, _src, _auth):
        nonlocal attempts
        attempts += 1
        raise RuntimeValidationError(
            "environment",
            "cua_certification_failed:zero_action_baseline",
            severity="soft",
            soft_problems=(
                RepairProblem(
                    code="cua_certification_failed:zero_action_baseline",
                    detail="baseline passed prematurely",
                    severity="soft",
                ),
            ),
        )

    async def repair(_phase, _guidance):
        return 0

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    controller = RepairController(
        RepairBudgets(compiler_candidates=0, environment_patches=1, scenario_patches=0)
    )
    outcome = asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=validate,
            repair=repair,
            controller=controller,
        )
    )
    assert attempts >= 1
    assert outcome.rl_eligible is False
    assert outcome.rl_blocked_reason == "cua_certification_failed"
    assert len(outcome.soft_failures) == 1
    assert (
        outcome.soft_failures[0].code == "cua_certification_failed:zero_action_baseline"
    )

    certified_bundle = authoring / "generic-harness" / "certified-bundle"
    assert (certified_bundle / "cua-certification.json").is_file()
    loaded = load_bundle_v2(certified_bundle)
    assert loaded.metadata["rl_eligible"] is False
    assert loaded.metadata["rl_blocked_reason"] == "cua_certification_failed"


def test_hard_plus_soft_problem_still_fails(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()

    async def validate(_job, _src, _auth):
        raise RuntimeValidationError(
            "environment",
            "hard failure alongside soft failure",
            severity="hard",
            soft_problems=(
                RepairProblem(code="hard_break", detail="db broken", severity="hard"),
                RepairProblem(
                    code="cua_certification_failed:reset_idempotency",
                    detail="leaked",
                    severity="soft",
                ),
            ),
        )

    async def repair(_phase, _guidance):
        return 0

    with pytest.raises(RuntimeValidationError, match="hard failure"):
        asyncio.run(
            validate_and_repair(
                None, source, authoring, validate=validate, repair=repair
            )
        )


def test_voice_job_produces_no_soft_path(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()

    async def validate(_job, _src, _auth):
        return 3

    outcome = asyncio.run(
        validate_and_repair(None, source, authoring, validate=validate)
    )
    assert outcome.rl_eligible is True
    assert outcome.soft_failures == ()
    assert outcome.rl_blocked_reason is None


def test_live_site_certification_marks_not_run_and_rl_ineligible(
    tmp_path: Path,
) -> None:
    authoring = tmp_path / "authoring"
    _make_minimal_certified_bundle(authoring)
    cert_path = authoring / "generic-harness" / "cua-certification.json"
    report = live_site_certification_report(
        environment="live-demo", surface="browser", output=cert_path
    )
    assert report.certified is False
    assert all(
        c.status.value == "not_run" and c.detail == "live_site" for c in report.checks
    )

    stamp_certified_bundle_rl_eligibility(
        authoring, rl_eligible=False, rl_blocked_reason="live_site"
    )
    loaded = load_bundle_v2(authoring / "generic-harness" / "certified-bundle")
    assert loaded.metadata["rl_eligible"] is False
    assert loaded.metadata["rl_blocked_reason"] == "live_site"
    assert (
        authoring / "generic-harness" / "certified-bundle" / "cua-certification.json"
    ).is_file()


# ---------------------------------------------------------------------------
# Step 4.5: record_proven_input_files stats files and flags missing ones
# ---------------------------------------------------------------------------


def test_record_proven_input_files_writes_bytes_and_sha256_and_flags_missing(
    tmp_path: Path,
) -> None:
    authoring_doc = (
        tmp_path / "authoring" / "scenarios" / "upload_invoice" / "scenario.json"
    )
    bundle_doc = tmp_path / "bundle" / "scenarios" / "upload_invoice" / "scenario.json"
    for p in (authoring_doc, bundle_doc):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(
                {
                    "name": "upload_invoice",
                    "surface_task": {
                        "category": "file_cross_app",
                        "input_files": [
                            {
                                "name": "invoice.csv",
                                "target": "workspace",
                                "content_description": "Invoice CSV",
                            }
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )

    csv_content = "id,amount\nINV-1,4200\n"

    class _FakeWorld:
        def __init__(self, files: dict[tuple[str, str], str]) -> None:
            self._files = files

        def read_file(self, workspace: str, path: str) -> str:
            if (workspace, path) not in self._files:
                raise FileNotFoundError(f"{workspace}/{path}")
            return self._files[(workspace, path)]

    proven = record_proven_input_files(
        authoring_doc,
        _FakeWorld({("desktop", "invoice.csv"): csv_content}),
        bundle_doc_path=bundle_doc,
        scenario_key="upload_invoice",
    )
    expected_sha = hashlib.sha256(csv_content.encode("utf-8")).hexdigest()
    assert len(proven) == 1
    assert proven[0]["bytes"] == len(csv_content.encode("utf-8"))
    assert proven[0]["sha256"] == expected_sha

    for p in (authoring_doc, bundle_doc):
        saved = json.loads(p.read_text(encoding="utf-8"))
        entry = saved["surface_task"]["input_files"][0]
        assert entry["bytes"] == len(csv_content.encode("utf-8"))
        assert entry["sha256"] == expected_sha

    # Missing file -> hard RuntimeValidationError with surface_input_file_missing
    with pytest.raises(
        RuntimeValidationError, match="surface_input_file_missing"
    ) as exc_info:
        record_proven_input_files(
            authoring_doc,
            _FakeWorld({}),
            scenario_key="upload_invoice",
        )
    assert exc_info.value.severity == "hard"


# ---------------------------------------------------------------------------
# Bug 2 regression: soft cua_certification_failed never routes to world_ir_patch
# ---------------------------------------------------------------------------


def test_validate_and_repair_never_runs_world_ir_patch_on_soft_cua_certification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from fi.alk.harness import repair_authoring
    from fi.alk.harness.authoring_runtime_validation import (
        _cua_certification_repair_phase,
    )

    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    _make_minimal_certified_bundle(authoring)

    # Seed a real world.sqlite + source-model.json + world-ir.json so the default
    # environment repair branch WOULD have invoked request_world_ir_patch before the fix.
    db_path = authoring / "world.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE tickets (id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO tickets VALUES ('TKT-101', 'open')")
        conn.commit()
    finally:
        conn.close()
    original_db_bytes = db_path.read_bytes()

    gh_dir = authoring / "generic-harness"
    gh_dir.mkdir(parents=True, exist_ok=True)
    (gh_dir / "source-model.json").write_text("{}", encoding="utf-8")
    (gh_dir / "world-ir.json").write_text("{}", encoding="utf-8")
    (gh_dir / "cua-certification.json").write_text(
        json.dumps(
            {
                "schema_version": "alk.cua-certification.v1",
                "certified": False,
                "checks": [],
            }
        ),
        encoding="utf-8",
    )

    world_ir_called = False

    async def _forbid_world_ir_patch(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal world_ir_called
        world_ir_called = True
        raise AssertionError(
            "request_world_ir_patch must never be called for soft cua_certification_failed"
        )

    monkeypatch.setattr(
        repair_authoring, "request_world_ir_patch", _forbid_world_ir_patch
    )

    async def validate(_job: Any, _src: Path, _auth: Path) -> int:
        raise RuntimeValidationError(
            "environment",
            "cua_certification_failed:reset_idempotency: reset leaks: cookies_leaked:1",
            severity="soft",
            soft_problems=(
                RepairProblem(
                    code="cua_certification_failed:reset_idempotency",
                    detail="reset leaks: cookies_leaked:1",
                    severity="soft",
                ),
            ),
        )

    job = SimpleNamespace(metadata={"generic_harness_v1": True}, scenario_count=1)
    controller = RepairController(
        RepairBudgets(compiler_candidates=0, environment_patches=2, scenario_patches=1)
    )
    outcome = asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=validate,
            repair=None,  # production default repair closure
            controller=controller,
        )
    )

    assert world_ir_called is False
    assert outcome.rl_eligible is False
    assert outcome.rl_blocked_reason == "cua_certification_failed"
    assert len(outcome.soft_failures) == 1
    assert outcome.soft_failures[0].code == "cua_certification_failed:reset_idempotency"

    # world.sqlite must be byte-for-byte untouched with zero sentinel tables added
    assert db_path.read_bytes() == original_db_bytes
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert tables == ["tickets"]

    loaded = load_bundle_v2(authoring / "generic-harness" / "certified-bundle")
    assert loaded.metadata["rl_eligible"] is False
    assert loaded.metadata["rl_blocked_reason"] == "cua_certification_failed"

    # Verify repair phase routing classifies scenario-fixable cert checks vs runtime leaks
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:zero_action_baseline",
                    detail="baseline passed prematurely",
                    severity="soft",
                ),
                RepairProblem(
                    code="cua_certification_failed:reference_rollout",
                    detail="empty_solution",
                    severity="soft",
                ),
                RepairProblem(
                    code="cua_certification_failed:reset_idempotency",
                    detail="cannot verify DB reset: world state digest did not change during dirtying step",
                    severity="soft",
                ),
            ]
        )
        == "scenarios"
    )
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:reset_idempotency",
                    detail="reset leaks: cookies_leaked:1",
                    severity="soft",
                )
            ]
        )
        == "environment"
    )
    # Bug #28: expects_no_mutation cap exceeded routes to scenarios repair (not dead-end environment).
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:reset_idempotency",
                    detail="expects_no_mutation cap exceeded: 2/3 no-mutation scenario(s)",
                    severity="soft",
                ),
                RepairProblem(
                    code="cua_certification_failed:zero_action_baseline",
                    detail="expects_no_mutation cap exceeded: 2/3 no-mutation scenario(s)",
                    severity="soft",
                ),
            ]
        )
        == "scenarios"
    )
    # clone_integrity precedence: combined with expects_no_mutation cap exceeded STILL routes to environment.
    assert (
        _cua_certification_repair_phase(
            [
                RepairProblem(
                    code="cua_certification_failed:clone_integrity",
                    detail="clone failed",
                    severity="soft",
                ),
                RepairProblem(
                    code="cua_certification_failed:reset_idempotency",
                    detail="expects_no_mutation cap exceeded: 2/3 no-mutation scenario(s)",
                    severity="soft",
                ),
            ]
        )
        == "environment"
    )
