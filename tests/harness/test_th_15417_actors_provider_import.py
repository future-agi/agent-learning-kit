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
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS,
            evidence_seam=EvidenceSeam.TOOL_TRACE,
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
        metadata=dict(metadata),
    )
    sealed = manifest.model_copy(update={"digest": seal_bundle_v2(manifest)})
    (bundle_dir / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return sealed


def _write_minimal_certify_job(path: Path) -> None:
    job = HarnessJob.model_validate(
        {
            "job_id": "job-th-15417",
            "run_id": "run-th-15417",
            "execution": "hosted",
            "source": {
                "kind": "github",
                "repository": "commitPirate/refund-desk-tools",
                "visibility": "public",
                "commit_sha": "a" * 40,
            },
            "agent": {
                "connector": "vapi",
                "config": {},
                "secret_refs": {
                    "VAPI_API_KEY": {
                        "manager": "platform-vault",
                        "key": "secret-id",
                        "purpose": "target_provider",
                    }
                },
            },
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 1, "parallelism": 1},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
        }
    )
    path.write_text(job.model_dump_json(indent=2) + "\n", encoding="utf-8")


def test_certify_only_preserves_provider_import_and_updates_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    bundle_output = tmp_path / "bundle"
    job_path = tmp_path / "job.json"
    _write_minimal_certify_job(job_path)

    provider_import = {
        "type": "vapi",
        "source_target_id": "asst-source-123",
        "public_capability": "agent_http",
        "environment_tools": [],
        "event_path": "/provider/events",
        "tool_path": "/provider/tools",
        "target_modality": "voice",
    }
    provider_lifecycle = {"type": "vapi", "required_secrets": ["VAPI_API_KEY"]}
    _write_bundle(
        authoring / "environment-bundle",
        metadata={
            "provider_import": provider_import,
            "provider_lifecycle": provider_lifecycle,
        },
    )
    certified = authoring / "generic-harness" / "certified-bundle"
    val_record = authoring / "runtime-validation.json"
    ev_record = authoring / "generic-harness" / "runtime-evidence.json"

    async def fake_validate_and_repair(*_args: Any, **_kwargs: Any) -> None:
        rebuilt = _write_bundle(certified, metadata={"environment_plan_version": "2"})
        val_record.write_text(
            json.dumps({"bundle_digest": rebuilt.digest}), encoding="utf-8"
        )
        ev_record.write_text(
            json.dumps({"bundle_digest": rebuilt.digest}), encoding="utf-8"
        )

    monkeypatch.setattr(arv, "validate_and_repair", fake_validate_and_repair)
    monkeypatch.setattr(
        bundle_author_v2,
        "_reuse_certified_bundle",
        lambda *, authoring, **_kw: load_bundle_v2(
            authoring / "generic-harness" / "certified-bundle"
        ),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "refuse_unusable_folder",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prune_suite_to_catalogue",
        lambda *_args, **_kwargs: ([], {}),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_refresh_source_facts",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prepare_source_data_invariants",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_warn_only_source_invariants",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_drop_stale_invariants",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prune_suite_to_catalogue",
        lambda *_args, **_kwargs: ([], {}),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_persist_authored_scenario_count",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_write_rl_serve_data",
        lambda *_args, **_kwargs: None,
    )

    args = argparse.Namespace(
        job=job_path,
        source=source,
        output=authoring,
        bundle_output=bundle_output,
        target_secrets=None,
        prove_scenarios=False,
        deadline_at=None,
        agent_document=None,
    )
    rc = authoring_entrypoint._certify_only(args)
    assert rc == 0

    loaded = load_bundle_v2(certified)
    assert loaded.metadata.get("provider_import", {}).get("source_target_id") == (
        "asst-source-123"
    )
    assert loaded.metadata.get("provider_lifecycle") == provider_lifecycle
    assert json.loads(val_record.read_text(encoding="utf-8"))["bundle_digest"] == (
        loaded.digest
    )
    assert json.loads(ev_record.read_text(encoding="utf-8"))["bundle_digest"] == (
        loaded.digest
    )


def test_certify_only_keeps_new_provider_import_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    bundle_output = tmp_path / "bundle"
    job_path = tmp_path / "job.json"
    _write_minimal_certify_job(job_path)

    _write_bundle(
        authoring / "environment-bundle",
        metadata={
            "provider_import": {"type": "vapi", "source_target_id": "asst-old-111"}
        },
    )
    certified = authoring / "generic-harness" / "certified-bundle"
    recorded: dict[str, str] = {}

    async def fake_validate_and_repair(*_args: Any, **_kwargs: Any) -> None:
        rebuilt = _write_bundle(
            certified,
            metadata={
                "provider_import": {"type": "vapi", "source_target_id": "asst-new-999"}
            },
        )
        recorded["digest"] = rebuilt.digest

    monkeypatch.setattr(arv, "validate_and_repair", fake_validate_and_repair)
    monkeypatch.setattr(
        bundle_author_v2,
        "_reuse_certified_bundle",
        lambda *, authoring, **_kw: load_bundle_v2(
            authoring / "generic-harness" / "certified-bundle"
        ),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "refuse_unusable_folder",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prune_suite_to_catalogue",
        lambda *_args, **_kwargs: ([], {}),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_refresh_source_facts",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prepare_source_data_invariants",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_warn_only_source_invariants",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_drop_stale_invariants",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_prune_suite_to_catalogue",
        lambda *_args, **_kwargs: ([], {}),
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_persist_authored_scenario_count",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        authoring_entrypoint,
        "_write_rl_serve_data",
        lambda *_args, **_kwargs: None,
    )

    args = argparse.Namespace(
        job=job_path,
        source=source,
        output=authoring,
        bundle_output=bundle_output,
        target_secrets=None,
        prove_scenarios=False,
        deadline_at=None,
        agent_document=None,
    )
    rc = authoring_entrypoint._certify_only(args)
    assert rc == 0

    loaded = load_bundle_v2(certified)
    assert loaded.digest == recorded["digest"]
    assert loaded.metadata["provider_import"]["source_target_id"] == "asst-new-999"


def test_build_spec_vapi_missing_target_id_raises_typed_call_aborted(
    tmp_path: Path,
) -> None:
    with pytest.raises(CallAborted, match="vapi_target_id_unavailable") as exc_info:
        _build_spec(
            run_id="run-1",
            room_name="room-1",
            agent_name="refund-desk",
            doc={"persona": {"name": "Polite caller"}},
            livekit_url="wss://example.invalid",
            call_timeout_seconds=30.0,
            run_seconds=60.0,
            recordings_root=tmp_path,
            simulator_config={},
            environ={},
            connector="vapi",
            provider_target_id="",
        )
    exc = exc_info.value
    assert exc.code == "vapi_target_id_unavailable"
    assert _call_aborted_code(exc) == "vapi_target_id_unavailable"
    assert _CODE_DOMAIN["vapi_target_id_unavailable"] is FailureDomain.ENVIRONMENT
    assert "vapi_target_id_unavailable" in _NOT_RUN_AGAIN


def test_read_prior_provider_metadata_fails_loud_on_corrupt_manifest(
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "environment-bundle" / "manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(
        arv.RuntimeValidationError,
        match="provider_import_prior_manifest_unreadable",
    ):
        authoring_entrypoint._read_prior_provider_metadata(tmp_path)


def test_preserve_provider_metadata_fails_loud_when_certified_bundle_missing(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        arv.RuntimeValidationError,
        match="provider_import_missing_after_certify",
    ):
        arv.preserve_certified_bundle_provider_metadata(
            tmp_path,
            {"provider_import": {"type": "vapi", "source_target_id": "asst-123"}},
        )
