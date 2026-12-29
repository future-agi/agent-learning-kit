"""Regression tests for TH-16776: pre-spawn runtime isolation/cache OSError diagnostics and infra fail-fast."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import (
    authoring_runtime_validation,
    bundle_author_v2,
    process_preflight,
    process_runtime as pr,
    user_files,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.process_runtime import PortPlan, ProcessRuntimeError
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)


def _agent_process() -> SourceProcess:
    return SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        build_commands=(),
        run_command=("python3", "app.py"),
        environment={},
    )


def _port_plan() -> PortPlan:
    return PortPlan(
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )


def _fake_runner(*_args, **_kwargs):
    raise AssertionError("runner must not be called when pre-spawn isolation/cache fails")


def test_spawn_source_process_preserves_sanitized_oserror_and_infrastructure_domain_on_isolation_failure(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")

    secret_host_path = "/private/var/run/secret-tenant-token/runtime/app.py"

    def fail_copy(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device", secret_host_path)

    monkeypatch.setattr(user_files, "copy_tree", fail_copy)

    with caplog.at_level(logging.WARNING, logger=pr.__name__):
        with pytest.raises(ProcessRuntimeError) as exc_info:
            pr.spawn_source_process(
                _agent_process(),
                build_dir=build_dir,
                world_dir=world_dir,
                world_index=0,
                port_plan=_port_plan(),
                configuration_addresses={},
                secret_values={},
                secret_purposes={},
                runner=_fake_runner,
                user_resolver=lambda _name: None,
            )

    err = exc_info.value
    assert err.stage == "spawn"
    assert err.code == "spawn_failed"
    assert err.domain is FailureDomain.INFRASTRUCTURE
    msg = str(err)
    assert "could not isolate runtime files" in msg
    assert "step=copy_tree" in msg
    assert "ENOSPC" in msg
    assert "No space left on device" in msg
    assert secret_host_path not in msg
    assert any("could not isolate runtime files" in rec.message or "isolate runtime files" in rec.message for rec in caplog.records)


def test_spawn_source_process_preserves_sanitized_oserror_and_infrastructure_domain_on_cache_failure(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")

    secret_cache_path = "/private/var/run/secret-tenant-token/.alk-runtime/cache"
    from fi.alk.harness import runtime_files

    def fail_caches(_runtime_dir: Path):
        raise PermissionError(errno.EACCES, "Permission denied", secret_cache_path)

    monkeypatch.setattr(runtime_files, "prepare_runtime_environment", fail_caches)

    with caplog.at_level(logging.WARNING, logger=pr.__name__):
        with pytest.raises(ProcessRuntimeError) as exc_info:
            pr.spawn_source_process(
                _agent_process(),
                build_dir=build_dir,
                world_dir=world_dir,
                world_index=0,
                port_plan=_port_plan(),
                configuration_addresses={},
                secret_values={},
                secret_purposes={},
                runner=_fake_runner,
                user_resolver=lambda _name: None,
            )

    err = exc_info.value
    assert err.stage == "spawn"
    assert err.code == "spawn_failed"
    assert err.domain is FailureDomain.INFRASTRUCTURE
    msg = str(err)
    assert "could not prepare runtime caches" in msg
    assert "step=prepare_runtime_environment" in msg
    assert "EACCES" in msg
    assert "Permission denied" in msg
    assert secret_cache_path not in msg
    assert any("prepare runtime caches" in rec.message for rec in caplog.records)


def test_validation_fails_fast_as_non_retryable_infrastructure_on_spawn_infra_error(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "agent": "demo",
                "modality": "chat",
                "data_store": {"kind": "none"},
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["python3", "app.py"],
                    "interface": {"kind": "command", "protocol": "fi.alk"},
                },
            }
        ),
        encoding="utf-8",
    )

    class _FakeProvider:
        async def provision(self, *_args, **_kwargs):
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                "could not isolate runtime files (step=copy_tree, OSError[ENOSPC]: No space left on device)",
                process="agent",
                domain=FailureDomain.INFRASTRUCTURE,
            )

        async def close(self, **_kwargs):
            return None

    fake_manifest = SimpleNamespace(
        runtime=SimpleNamespace(kind=SimpleNamespace(value="process"), control_service="agent")
    )
    monkeypatch.setattr(
        bundle_author_v2,
        "author_bundle_v2",
        lambda **_kwargs: fake_manifest,
    )
    monkeypatch.setattr(
        process_preflight,
        "preflight_bundle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "_runtime_provider",
        lambda *_args, **_kwargs: _FakeProvider(),
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "check_unsupported_voice_transport",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "_source_masks",
        lambda *_args, **_kwargs: asyncio.sleep(0, result=frozenset()),
    )

    job = SimpleNamespace(
        metadata={"generic_harness_v1": True},
        scenario_count=1,
        source=SimpleNamespace(kind=SimpleNamespace(value="local"), subfolder=None),
        agent=SimpleNamespace(mode=None, secret_refs={}),
        seed=0,
    )

    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc_info:
        asyncio.run(
            authoring_runtime_validation.validate_once(
                job,
                source,
                authoring,
                secrets_path=secrets_file,
                readiness_only=True,
                local_runtime=False,
            )
        )

    val_err = exc_info.value
    assert val_err.phase == "infrastructure"
    assert len(val_err.diagnostics) == 1
    diag = val_err.diagnostics[0]
    assert diag.code == "runtime_spawn_infrastructure_failed"
    assert diag.domain is FailureDomain.INFRASTRUCTURE
    assert diag.owner is RepairOwner.INFRASTRUCTURE
    assert diag.retryable is False
    assert val_err.failure is not None
    assert val_err.failure.domain is FailureDomain.INFRASTRUCTURE
    assert val_err.failure.code == "spawn_failed"
    assert val_err.failure.retryable is False
    assert val_err.reason is None

    controller = RepairController()
    decision = controller.decide(
        CandidateObservation(
            candidate_hash="sha256:test",
            phase=RepairPhase.RUNTIME,
            diagnostics=val_err.diagnostics,
        ),
        error=val_err,
    )
    assert decision.action is RepairAction.REJECT
    assert controller.history.runtime_patches_used == 0
    assert controller.history.environment_patches_used == 0

    refusal = authoring_runtime_validation.early_readiness_refusal(
        val_err,
        job=job,
        source=source,
        authoring=authoring,
    )
    assert refusal is not None
    assert refusal.domain is FailureDomain.INFRASTRUCTURE
    assert refusal.code == "spawn_failed"
    assert refusal.retryable is False


@pytest.mark.parametrize(
    "exc",
    [
        ProcessRuntimeError(
            "depends_on",
            "spawn_failed",
            "agent exited before ready",
            process="agent",
            domain=FailureDomain.AGENT,
            reason=FailureReason(
                code=ReasonCode.AGENT_CRASHED_ON_START,
                owner=RepairOwner.AGENT,
            ),
        ),
        ProcessRuntimeError(
            "build",
            "build_failed",
            "pip install failed",
            process="agent",
            domain=FailureDomain.AGENT,
        ),
        ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "Credential file could not be materialized",
            process="agent",
            domain=FailureDomain.AGENT,
        ),
    ],
    ids=["post-spawn-agent-crash", "customer-build-failed", "agent-domain-spawn-failed"],
)
def test_validation_preserves_agent_crash_and_build_failed_classification(
    tmp_path: Path, monkeypatch, exc: ProcessRuntimeError
) -> None:
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (authoring / "contract.json").write_text(
        json.dumps(
            {
                "agent": "demo",
                "modality": "chat",
                "data_store": {"kind": "none"},
                "runtime": {
                    "language": "python",
                    "execution": "native",
                    "command": ["python3", "app.py"],
                    "interface": {"kind": "command", "protocol": "fi.alk"},
                },
            }
        ),
        encoding="utf-8",
    )

    class _FakeProvider:
        async def provision(self, *_args, **_kwargs):
            raise exc

        async def close(self, **_kwargs):
            return None

    fake_manifest = SimpleNamespace(
        runtime=SimpleNamespace(kind=SimpleNamespace(value="process"), control_service="agent")
    )
    monkeypatch.setattr(
        bundle_author_v2,
        "author_bundle_v2",
        lambda **_kwargs: fake_manifest,
    )
    monkeypatch.setattr(
        process_preflight,
        "preflight_bundle",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "_runtime_provider",
        lambda *_args, **_kwargs: _FakeProvider(),
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "check_unsupported_voice_transport",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        authoring_runtime_validation,
        "_source_masks",
        lambda *_args, **_kwargs: asyncio.sleep(0, result=frozenset()),
    )

    job = SimpleNamespace(
        metadata={"generic_harness_v1": True},
        scenario_count=1,
        source=SimpleNamespace(kind=SimpleNamespace(value="local"), subfolder=None),
        agent=SimpleNamespace(mode=None, secret_refs={}),
        seed=0,
    )

    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as exc_info:
        asyncio.run(
            authoring_runtime_validation.validate_once(
                job,
                source,
                authoring,
                secrets_path=secrets_file,
                readiness_only=True,
                local_runtime=False,
            )
        )

    val_err = exc_info.value
    assert val_err.phase == "runtime"
    assert not any(
        d.code == "runtime_spawn_infrastructure_failed" for d in val_err.diagnostics
    )
    assert val_err.failure is None
    if exc.reason is not None:
        assert val_err.reason == exc.reason
