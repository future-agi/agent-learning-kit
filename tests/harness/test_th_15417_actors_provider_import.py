from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import authoring_entrypoint, bundle_author_v2
from fi.alk.harness import authoring_runtime_validation as arv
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
from fi.alk.harness.call_runner import _build_spec
from fi.alk.harness.hosted_scheduler import (
    _CODE_DOMAIN,
    _NOT_RUN_AGAIN,
    CallAborted,
    FailureDomain,
    _call_aborted_code,
)
from fi.alk.harness.job import HarnessJob


def _write_bundle(bundle_dir: Path, *, metadata: dict[str, Any]) -> EnvironmentBundleV2:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    manifest = EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + "0" * 64,
        name="refund-desk-tools",
        runtime=BundleRuntimeV2(kind=RuntimeKindV2.PROCESS, evidence_seam=EvidenceSeam.TOOL_TRACE),
        processes=[ManagedProcess(name="world-db", engine=ManagedEngine.POSTGRES, version="16", user=ProcessUser.SVC_DATA)],
        seed=Seed(stores=[]),
        capabilities={"world_db": CapabilityV2(protocol=CapabilityProtocol.POSTGRES, service="world-db", container_port=5432, configuration_name="WORLD_DATABASE_URL")},
        readiness=[ReadinessProbeV2(capability="world_db", timeout_seconds=30)],
        files=[],
        provenance=BundleProvenanceV2(source_kind="repo", source_digest="0" * 64, generator="test", generator_version="1"),
        metadata=dict(metadata),
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle_dir / BUNDLE_V2_MANIFEST).write_text(json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return sealed


def _certify_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, argparse.Namespace]:
    source, authoring, bundle_output, job_path = tmp_path / "source", tmp_path / "authoring", tmp_path / "bundle", tmp_path / "job.json"
    source.mkdir()
    job = HarnessJob.model_validate({
        "job_id": "job-th-15417", "run_id": "run-th-15417", "execution": "hosted",
        "source": {"kind": "github", "repository": "commitPirate/refund-desk-tools", "visibility": "public", "commit_sha": "a" * 40},
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {"VAPI_API_KEY": {"manager": "platform-vault", "key": "secret-id", "purpose": "target_provider"}}},
        "runtime": {"isolation": "dedicated_vm", "cpu_units": 1, "parallelism": 1},
        "scenario_count": 1, "metadata": {"generic_harness_v1": True},
    })
    job_path.write_text(job.model_dump_json(indent=2) + "\n", encoding="utf-8")
    certified = authoring / "generic-harness" / "certified-bundle"

    async def fake_validate(*_a: Any, validate: Any, **_kw: Any) -> None:
        rebuilt = _write_bundle(certified, metadata={"environment_plan_version": "2"})
        # As validation does: the prior provider records are sealed in before the digest is recorded.
        rebuilt = arv.seal_provider_metadata(certified, rebuilt, validate.keywords.get("provider_metadata"))
        (authoring / "runtime-validation.json").write_text(json.dumps({"bundle_digest": rebuilt.digest}), encoding="utf-8")
        (authoring / "generic-harness" / "runtime-evidence.json").write_text(json.dumps({"bundle_digest": rebuilt.digest}), encoding="utf-8")

    monkeypatch.setattr(arv, "validate_and_repair", fake_validate)
    monkeypatch.setattr(bundle_author_v2, "_reuse_certified_bundle", lambda *, authoring, **_kw: load_bundle_v2(authoring / "generic-harness" / "certified-bundle"))
    for name, value in (
        ("refuse_unusable_folder", False),
        ("_prune_suite_to_catalogue", ([], {})),
        ("_refresh_source_facts", []),
        ("_prepare_source_data_invariants", []),
        ("_warn_only_source_invariants", False),
        ("_drop_stale_invariants", []),
        ("_persist_authored_scenario_count", None),
        ("_write_rl_serve_data", None),
    ):
        monkeypatch.setattr(authoring_entrypoint, name, lambda *_a, _v=value, **_kw: _v)
    return authoring, argparse.Namespace(job=job_path, source=source, output=authoring, bundle_output=bundle_output, target_secrets=None, prove_scenarios=False, deadline_at=None, agent_document=None)


def test_certify_only_preserves_provider_import_and_updates_digests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    authoring, args = _certify_args(tmp_path, monkeypatch)
    provider_import = {"type": "vapi", "source_target_id": "asst-source-123", "public_capability": "agent_http", "environment_tools": [], "event_path": "/provider/events", "tool_path": "/provider/tools", "target_modality": "voice"}
    provider_lifecycle = {"type": "vapi", "required_secrets": ["VAPI_API_KEY"]}
    _write_bundle(authoring / "environment-bundle", metadata={"provider_import": provider_import, "provider_lifecycle": provider_lifecycle})
    assert authoring_entrypoint._certify_only(args) == 0
    loaded = load_bundle_v2(authoring / "generic-harness" / "certified-bundle")
    assert loaded.metadata["provider_import"]["source_target_id"] == "asst-source-123"
    assert loaded.metadata["provider_lifecycle"] == provider_lifecycle
    assert json.loads((authoring / "runtime-validation.json").read_text(encoding="utf-8"))["bundle_digest"] == loaded.digest
    assert json.loads((authoring / "generic-harness" / "runtime-evidence.json").read_text(encoding="utf-8"))["bundle_digest"] == loaded.digest


def test_certify_only_fails_loud_on_corrupt_prior_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    authoring, args = _certify_args(tmp_path, monkeypatch)
    manifest_path = authoring / "environment-bundle" / BUNDLE_V2_MANIFEST
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(arv.RuntimeValidationError, match="provider_import_prior_manifest_unreadable"):
        authoring_entrypoint._certify_only(args)


def test_build_spec_vapi_missing_target_id_raises_typed_call_aborted(tmp_path: Path) -> None:
    with pytest.raises(CallAborted, match="vapi_target_id_unavailable") as exc_info:
        _build_spec(run_id="run-1", room_name="room-1", agent_name="refund-desk", doc={"persona": {"name": "Polite caller"}}, livekit_url="wss://example.invalid", call_timeout_seconds=30.0, run_seconds=60.0, recordings_root=tmp_path, simulator_config={}, environ={}, connector="vapi", provider_target_id="")
    assert exc_info.value.code == "vapi_target_id_unavailable"
    assert _call_aborted_code(exc_info.value) == "vapi_target_id_unavailable"
    assert _CODE_DOMAIN["vapi_target_id_unavailable"] is FailureDomain.ENVIRONMENT
    assert "vapi_target_id_unavailable" in _NOT_RUN_AGAIN
