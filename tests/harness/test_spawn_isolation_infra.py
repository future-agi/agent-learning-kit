"""Regression tests for pre-spawn runtime isolation/cache OSError diagnostics and infra retries."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import (
    authoring_runtime_validation,
    bundle_author_v2,
    failure_record,
    hosted_entrypoint,
    hosted_scheduler,
    process_preflight,
    process_runtime as pr,
    user_files,
)
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_SCHEMA_VERSION,
    BundleProvenanceV2,
    BundleRuntimeV2,
    EnvironmentBundleV2,
    EvidenceSeam,
    ProcessUser,
    RuntimeKindV2,
    SourceProcess,
)
from fi.alk.harness.diagnostics import (
    DiagnosticLocation,
    HarnessDiagnostic,
    RepairOwner,
)
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.job import FailureDomain, HarnessStage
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


def _two_process_manifest() -> EnvironmentBundleV2:
    return EnvironmentBundleV2(
        schema_version=BUNDLE_V2_SCHEMA_VERSION,
        digest="sha256:" + ("0" * 64),
        name="demo",
        runtime=BundleRuntimeV2(
            kind=RuntimeKindV2.PROCESS,
            control_service="agent",
            evidence_seam=EvidenceSeam.TOOL_TRACE,
        ),
        processes=[
            _agent_process(),
            SourceProcess(
                name="helper",
                user=ProcessUser.SVC_TOOLS,
                working_directory=".",
                build_commands=(),
                run_command=("python3", "helper.py"),
                environment={},
            ),
        ],
        provenance=BundleProvenanceV2(
            source_kind="local",
            source_digest="0" * 64,
        ),
    )


def _fake_runner(*_args, **_kwargs):
    raise AssertionError("runner must not be called when pre-spawn isolation/cache fails")


def _setup_validation_stubs(tmp_path: Path, monkeypatch, exc: Exception):
    source = tmp_path / "src"
    authoring = tmp_path / "authoring"
    source.mkdir(exist_ok=True)
    authoring.mkdir(exist_ok=True)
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
        runtime=SimpleNamespace(
            kind=SimpleNamespace(value="process"), control_service="agent"
        )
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
    return job, source, authoring, secrets_file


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
        raise OSError(errno.EIO, "Input/output error", secret_host_path)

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
    assert len(err.diagnostics) == 1
    diag = err.diagnostics[0]
    assert diag.code == "runtime_spawn_infrastructure_failed"
    assert diag.domain is FailureDomain.INFRASTRUCTURE
    assert diag.owner is RepairOwner.INFRASTRUCTURE
    assert diag.retryable is True
    assert diag.location is not None
    assert diag.location.process == "agent"
    assert secret_host_path not in diag.redacted_message
    msg = str(err)
    assert "could not isolate runtime files" in msg
    assert "step=copy_tree" in msg
    assert "EIO" in msg
    assert "Input/output error" in msg
    assert secret_host_path not in msg
    assert any("isolate runtime files" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    ("target", "expected_prefix", "expected_step", "exc_factory"),
    [
        (
            "isolation",
            "could not isolate runtime files: platform disk space limit (ENOSPC): ",
            "step=copy_tree",
            lambda secret: OSError(errno.ENOSPC, "No space left on device", secret),
        ),
        (
            "isolation",
            "could not isolate runtime files: platform disk space limit (ENOSPC): ",
            "step=copy_tree",
            lambda _secret: OSError("No space left on device"),
        ),
        (
            "cache",
            "could not prepare runtime caches: platform disk space limit (ENOSPC): ",
            "step=prepare_runtime_environment",
            lambda secret: OSError(errno.ENOSPC, "No space left on device", secret),
        ),
    ],
    ids=[
        "isolation-enospc-errno",
        "isolation-disk-full-text",
        "cache-enospc-errno",
    ],
)
def test_spawn_source_process_classifies_enospc_as_repairable_environment(
    tmp_path: Path,
    monkeypatch,
    caplog,
    target: str,
    expected_prefix: str,
    expected_step: str,
    exc_factory,
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")

    secret_host_path = "/private/var/run/secret-tenant-token/runtime/app.py"
    if target == "isolation":
        monkeypatch.setattr(
            user_files,
            "copy_tree",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                exc_factory(secret_host_path)
            ),
        )
    else:
        from fi.alk.harness import runtime_files

        monkeypatch.setattr(
            runtime_files,
            "prepare_runtime_environment",
            lambda _runtime_dir: (_ for _ in ()).throw(exc_factory(secret_host_path)),
        )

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
                runtime_validation=True,
            )

    err = exc_info.value
    assert err.stage == "spawn"
    assert err.code == "spawn_failed"
    assert err.domain is FailureDomain.ENVIRONMENT
    assert err.diagnostics == ()
    msg = str(err)
    assert expected_prefix in msg
    assert expected_step in msg
    assert "No space left on device" in msg
    assert secret_host_path not in msg
    assert any(
        ("isolate runtime files" if target == "isolation" else "prepare runtime caches")
        in rec.message
        for rec in caplog.records
    )

    job, source, authoring, secrets_file = _setup_validation_stubs(
        tmp_path, monkeypatch, err
    )
    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as val_info:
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

    val_err = val_info.value
    assert val_err.phase == "runtime"
    assert val_err.diagnostics == ()
    assert val_err.failure is None
    assert val_err.reason is None
    controller = RepairController()
    fallback = authoring_runtime_validation._fallback_diagnostic(
        val_err, authoring=authoring
    )
    decision = controller.decide(
        CandidateObservation(
            candidate_hash="sha256:test",
            phase=RepairPhase.RUNTIME,
            diagnostics=(fallback,),
        ),
        error=val_err,
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT
    assert (
        authoring_runtime_validation.early_readiness_refusal(
            val_err, job=job, source=source, authoring=authoring
        )
        is None
    )


@pytest.mark.parametrize(
    ("target", "expected_prefix", "expected_step", "expect_errno_name", "exc_factory"),
    [
        (
            "isolation",
            "could not isolate runtime files (",
            "step=copy_tree",
            True,
            lambda secret: OSError(errno.ENOSPC, "No space left on device", secret),
        ),
        (
            "isolation",
            "could not isolate runtime files (",
            "step=copy_tree",
            False,
            lambda _secret: OSError("No space left on device"),
        ),
        (
            "cache",
            "could not prepare runtime caches (",
            "step=prepare_runtime_environment",
            True,
            lambda secret: OSError(errno.ENOSPC, "No space left on device", secret),
        ),
    ],
    ids=[
        "real-run-isolation-enospc-errno",
        "real-run-isolation-disk-full-text",
        "real-run-cache-enospc-errno",
    ],
)
def test_spawn_source_process_keeps_enospc_as_infrastructure_on_real_run(
    tmp_path: Path,
    monkeypatch,
    caplog,
    target: str,
    expected_prefix: str,
    expected_step: str,
    expect_errno_name: bool,
    exc_factory,
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")

    secret_host_path = "/private/var/run/secret-tenant-token/runtime/app.py"
    if target == "isolation":
        monkeypatch.setattr(
            user_files,
            "copy_tree",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                exc_factory(secret_host_path)
            ),
        )
    else:
        from fi.alk.harness import runtime_files

        monkeypatch.setattr(
            runtime_files,
            "prepare_runtime_environment",
            lambda _runtime_dir: (_ for _ in ()).throw(exc_factory(secret_host_path)),
        )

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
                runtime_validation=False,
            )

    err = exc_info.value
    assert err.stage == "spawn"
    assert err.code == "spawn_failed"
    assert err.domain is FailureDomain.INFRASTRUCTURE
    assert len(err.diagnostics) == 1
    diag = err.diagnostics[0]
    assert diag.code == "runtime_spawn_infrastructure_failed"
    assert diag.domain is FailureDomain.INFRASTRUCTURE
    assert diag.owner is RepairOwner.INFRASTRUCTURE
    assert diag.retryable is True
    assert secret_host_path not in diag.redacted_message
    msg = str(err)
    assert expected_prefix in msg
    assert expected_step in msg
    assert "No space left on device" in msg
    if expect_errno_name:
        assert "ENOSPC" in msg
    assert "platform disk space limit" not in msg
    assert secret_host_path not in msg
    assert any(
        ("isolate runtime files" if target == "isolation" else "prepare runtime caches")
        in rec.message
        for rec in caplog.records
    )

    # Both hosted run-side readers must keep real-run ENOSPC retryable as infrastructure.
    assert (
        hosted_entrypoint._process_runtime_error_domain(err)
        is FailureDomain.INFRASTRUCTURE
    )
    resolved = hosted_scheduler._resolve_2f_domain(err.code, err.domain)
    assert resolved == ("spawn_failed", FailureDomain.INFRASTRUCTURE)
    assert resolved[1] not in hosted_scheduler._SECTION_2F_NEVER_RETRIED


@pytest.mark.parametrize("context_runtime_validation", [True, False], ids=["validation", "real-run"])
@pytest.mark.parametrize("failing_process", ["agent", "helper"], ids=["control", "non-control"])
@pytest.mark.parametrize("target", ["isolation", "cache"], ids=["isolation", "cache"])
def test_spawn_world_splits_enospc_between_validation_lane_and_real_run(
    tmp_path: Path,
    monkeypatch,
    context_runtime_validation: bool,
    failing_process: str,
    target: str,
) -> None:
    manifest = _two_process_manifest()
    work_dir = tmp_path / "work"
    for proc in manifest.processes:
        bdir = pr.build_tree_dir(work_dir, proc.name)
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "app.py").write_text("print('hi')\n", encoding="utf-8")
        (bdir / "helper.py").write_text("print('helper')\n", encoding="utf-8")

    secret_host_path = f"/private/var/run/secret-tenant-token/{failing_process}/file"
    real_copy_tree = user_files.copy_tree
    from fi.alk.harness import runtime_files

    real_prepare = runtime_files.prepare_runtime_environment
    real_spawn_source = pr.spawn_source_process
    recorded_flags: list[tuple[str, bool, bool]] = []

    def spy_spawn_source(process, *args, **kwargs):
        recorded_flags.append(
            (
                process.name,
                bool(kwargs.get("runtime_validation", False)),
                bool(kwargs.get("validation_lane", False)),
            )
        )
        return real_spawn_source(process, *args, **kwargs)

    def fail_target_copy(src: Path, dst: Path, *args, **kwargs):
        if src.name == failing_process:
            raise OSError(errno.ENOSPC, "No space left on device", secret_host_path)
        return real_copy_tree(src, dst, *args, **kwargs)

    def fail_target_caches(runtime_dir: Path):
        if runtime_dir.parent.name == failing_process:
            raise OSError(errno.ENOSPC, "No space left on device", secret_host_path)
        return real_prepare(runtime_dir)

    monkeypatch.setattr(pr, "spawn_source_process", spy_spawn_source)
    if target == "isolation":
        monkeypatch.setattr(user_files, "copy_tree", fail_target_copy)
    else:
        monkeypatch.setattr(
            runtime_files, "prepare_runtime_environment", fail_target_caches
        )

    def _runner(argv, *, cwd, env, log_path, user=None, group=None):
        del env, log_path, user, group
        if Path(cwd).parent.name == failing_process:
            raise AssertionError(
                f"runner must not be called when {failing_process} fails pre-spawn"
            )
        return SimpleNamespace(pid=1, is_running=lambda: True)

    plan = PortPlan(
        ordinals={"agent": 0, "helper": 1},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=2,
        degraded_reason=None,
    )
    context = pr.SpawnContext(
        work_directory=work_dir,
        port_plan=plan,
        credentials={},
        secret_values={},
        secret_purposes={},
        runner=_runner,
        user_resolver=lambda _name: None,
        runtime_validation=context_runtime_validation,
    )

    with pytest.raises(ProcessRuntimeError) as exc_info:
        pr.spawn_world(manifest, world_index=0, context=context)

    err = exc_info.value
    assert err.stage == "spawn"
    assert err.code == "spawn_failed"
    assert err.process == failing_process
    assert secret_host_path not in str(err)
    assert "ENOSPC" in str(err)
    assert "No space left on device" in str(err)

    # Confirm spawn_world kept runtime_validation scoped to the control service while
    # forwarding validation_lane=context.runtime_validation to every process.
    recorded_by_name = {name: (rv, vl) for name, rv, vl in recorded_flags}
    assert failing_process in recorded_by_name
    for name, (rv, vl) in recorded_by_name.items():
        assert rv is (context_runtime_validation and name == "agent")
        assert vl is context_runtime_validation

    if context_runtime_validation:
        assert err.domain is FailureDomain.ENVIRONMENT
        assert err.diagnostics == ()
        assert "platform disk space limit (ENOSPC)" in str(err)
    else:
        assert err.domain is FailureDomain.INFRASTRUCTURE
        assert len(err.diagnostics) == 1
        diag = err.diagnostics[0]
        assert diag.code == "runtime_spawn_infrastructure_failed"
        assert diag.domain is FailureDomain.INFRASTRUCTURE
        assert diag.owner is RepairOwner.INFRASTRUCTURE
        assert diag.retryable is True
        assert diag.location is not None
        assert diag.location.process == failing_process
        assert "platform disk space limit" not in str(err)
        assert (
            hosted_entrypoint._process_runtime_error_domain(err)
            is FailureDomain.INFRASTRUCTURE
        )
        resolved = hosted_scheduler._resolve_2f_domain(err.code, err.domain)
        assert resolved == ("spawn_failed", FailureDomain.INFRASTRUCTURE)
        assert resolved[1] not in hosted_scheduler._SECTION_2F_NEVER_RETRIED


@pytest.mark.parametrize(
    ("target", "expected_step"),
    [
        ("isolation", "step=copy_tree"),
        ("cache", "step=prepare_runtime_environment"),
    ],
    ids=["isolation-edquot", "cache-edquot"],
)
def test_spawn_source_process_edquot_matches_build_time_infrastructure_domain(
    tmp_path: Path, monkeypatch, target: str, expected_step: str
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")

    secret_host_path = "/private/var/run/secret-tenant-token/runtime/app.py"

    def fail_quota(*_args, **_kwargs):
        raise OSError(errno.EDQUOT, "Disk quota exceeded", secret_host_path)

    if target == "isolation":
        monkeypatch.setattr(user_files, "copy_tree", fail_quota)
    else:
        from fi.alk.harness import runtime_files

        monkeypatch.setattr(runtime_files, "prepare_runtime_environment", fail_quota)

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
            runtime_validation=True,
        )

    err = exc_info.value
    assert err.stage == "spawn"
    assert err.code == "spawn_failed"
    assert err.domain is FailureDomain.INFRASTRUCTURE
    assert len(err.diagnostics) == 1
    diag = err.diagnostics[0]
    assert diag.code == "runtime_spawn_infrastructure_failed"
    assert diag.domain is FailureDomain.INFRASTRUCTURE
    assert diag.owner is RepairOwner.INFRASTRUCTURE
    assert diag.retryable is True
    assert expected_step in str(err)
    assert "EDQUOT" in str(err)
    assert "platform disk space limit" not in str(err)
    assert secret_host_path not in str(err)
    assert secret_host_path not in diag.redacted_message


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
    assert len(err.diagnostics) == 1
    diag = err.diagnostics[0]
    assert diag.code == "runtime_spawn_infrastructure_failed"
    assert diag.domain is FailureDomain.INFRASTRUCTURE
    assert diag.owner is RepairOwner.INFRASTRUCTURE
    assert diag.retryable is True
    assert secret_cache_path not in diag.redacted_message
    msg = str(err)
    assert "could not prepare runtime caches" in msg
    assert "step=prepare_runtime_environment" in msg
    assert "EACCES" in msg
    assert "Permission denied" in msg
    assert secret_cache_path not in msg
    assert any("prepare runtime caches" in rec.message for rec in caplog.records)


def _assert_non_regular_file_stays_repairable(
    tmp_path: Path,
    monkeypatch,
    *,
    build_dir: Path,
    world_dir: Path,
) -> None:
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
    assert err.domain is None
    assert err.diagnostics == ()
    msg = str(err)
    assert "step=copy_tree, PermissionError[EPERM]: not a folder, file or link" in msg
    assert "<path>" not in msg
    assert str(build_dir) not in msg

    job, source, authoring, secrets_file = _setup_validation_stubs(
        tmp_path, monkeypatch, err
    )
    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as val_info:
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

    val_err = val_info.value
    assert val_err.phase == "runtime"
    assert val_err.diagnostics == ()
    assert val_err.failure is None
    controller = RepairController()
    fallback = authoring_runtime_validation._fallback_diagnostic(
        val_err, authoring=authoring
    )
    decision = controller.decide(
        CandidateObservation(
            candidate_hash="sha256:test",
            phase=RepairPhase.RUNTIME,
            diagnostics=(fallback,),
        ),
        error=val_err,
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT
    assert (
        authoring_runtime_validation.early_readiness_refusal(
            val_err, job=job, source=source, authoring=authoring
        )
        is None
    )


def test_spawn_source_process_keeps_build_non_regular_file_error_repairable(
    tmp_path: Path, monkeypatch
) -> None:
    build_dir = tmp_path / "build"
    world_dir = tmp_path / "world"
    build_dir.mkdir()
    world_dir.mkdir()
    (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")
    os.mkfifo(build_dir / "f")

    _assert_non_regular_file_stays_repairable(
        tmp_path, monkeypatch, build_dir=build_dir, world_dir=world_dir
    )


def test_spawn_source_process_keeps_build_unix_socket_error_repairable(
    tmp_path: Path, monkeypatch
) -> None:
    # Keep the Unix socket path short so bind() stays well below AF_UNIX sun_path limits.
    with tempfile.TemporaryDirectory(prefix="alks-") as short_root:
        build_dir = Path(short_root) / "b"
        world_dir = Path(short_root) / "w"
        build_dir.mkdir()
        world_dir.mkdir()
        (build_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(build_dir / "s"))
        finally:
            sock.close()

        _assert_non_regular_file_stays_repairable(
            tmp_path, monkeypatch, build_dir=build_dir, world_dir=world_dir
        )


@pytest.mark.parametrize(
    "open_errno",
    [errno.ENXIO, errno.EOPNOTSUPP],
    ids=["linux-enxio", "macos-eopnotsupp"],
)
def test_copy_tree_normalizes_socket_open_errors_to_non_regular_file_error(
    tmp_path: Path, monkeypatch, open_errno: int
) -> None:
    build_dir = tmp_path / "build"
    dest_dir = tmp_path / "dest"
    build_dir.mkdir()
    (build_dir / "s").write_text("placeholder\n", encoding="utf-8")

    real_open = os.open

    def fake_open(path, flags, *args, **kwargs):
        if path == "s" and kwargs.get("dir_fd") is not None:
            raise OSError(open_errno, os.strerror(open_errno), "s")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fake_open)

    with pytest.raises(PermissionError) as exc_info:
        user_files.copy_tree(build_dir, dest_dir, ignore=frozenset())

    assert user_files.is_non_regular_file_error(exc_info.value)
    assert exc_info.value.filename == "s"


def test_format_os_error_preserves_short_filenames_and_omits_host_paths() -> None:
    fifo_err = PermissionError(errno.EPERM, "not a folder, file or link", "f")
    assert pr._format_os_error(fifo_err, step="copy_tree") == (
        "step=copy_tree, PermissionError[EPERM]: not a folder, file or link"
    )

    sock_err = PermissionError(errno.EPERM, "not a folder, file or link", "s")
    assert pr._format_os_error(sock_err, step="copy_tree") == (
        "step=copy_tree, PermissionError[EPERM]: not a folder, file or link"
    )

    enospc_err = OSError(
        errno.ENOSPC, "No space left on device", "/private/var/run/secret/app.py"
    )
    enospc_msg = pr._format_os_error(enospc_err, step="copy_tree")
    assert enospc_msg == "step=copy_tree, OSError[ENOSPC]: No space left on device"
    assert "/private/var/run/secret" not in enospc_msg

    xdev_err = OSError(
        errno.EXDEV, "Invalid cross-device link", "/secret/src", None, "/secret/dst"
    )
    xdev_msg = pr._format_os_error(xdev_err, step="copy_tree")
    assert xdev_msg == "step=copy_tree, OSError[EXDEV]: Invalid cross-device link"
    assert "/secret/src" not in xdev_msg
    assert "/secret/dst" not in xdev_msg

    empty_strerror_err = OSError(errno.EIO, "", "/secret/host/path")
    empty_msg = pr._format_os_error(empty_strerror_err, step="copy_tree")
    assert empty_msg == f"step=copy_tree, OSError[EIO]: {os.strerror(errno.EIO)}"
    assert "/secret/host/path" not in empty_msg

    custom_err = OSError("runtime directory must not be a symlink")
    assert pr._format_os_error(custom_err, step="check_runtime_dir") == (
        "step=check_runtime_dir, OSError: runtime directory must not be a symlink"
    )


def test_validation_retries_transient_spawn_infra_error_without_runtime_repair(
    tmp_path: Path, monkeypatch
) -> None:
    msg = (
        "could not isolate runtime files "
        "(step=copy_tree, OSError[EIO]: Input/output error)"
    )
    diag = HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="process_runtime",
        code="runtime_spawn_infrastructure_failed",
        message=msg,
        location=DiagnosticLocation(process="agent"),
    )
    assert (
        authoring_runtime_validation._find_spawn_infrastructure_diagnostic((diag,))
        is diag
    )
    assert (
        authoring_runtime_validation._find_spawn_infrastructure_diagnostic(())
        is None
    )
    spawn_exc = ProcessRuntimeError(
        "spawn",
        "spawn_failed",
        msg,
        process="agent",
        domain=FailureDomain.INFRASTRUCTURE,
        diagnostics=(diag,),
    )
    job, source, authoring, secrets_file = _setup_validation_stubs(
        tmp_path, monkeypatch, spawn_exc
    )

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
    assert val_err.diagnostics[0].code == "runtime_spawn_infrastructure_failed"
    assert val_err.diagnostics[0].domain is FailureDomain.INFRASTRUCTURE
    assert val_err.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert val_err.diagnostics[0].retryable is True
    assert val_err.failure is not None
    assert val_err.failure.domain is FailureDomain.INFRASTRUCTURE
    assert val_err.failure.code == "spawn_failed"
    assert val_err.failure.retryable is True
    assert val_err.reason is None

    rec = failure_record.record(
        val_err.phase, val_err, path=tmp_path / "failure.json"
    )
    assert rec is not None
    assert rec["domain"] == "harness"

    controller = RepairController()
    obs = CandidateObservation(
        candidate_hash="sha256:test",
        phase=RepairPhase.RUNTIME,
        diagnostics=val_err.diagnostics,
    )
    assert controller.decide(obs, error=val_err).action is RepairAction.RETRY_INFRASTRUCTURE
    assert controller.decide(obs, error=val_err).action is RepairAction.RETRY_INFRASTRUCTURE
    assert controller.decide(obs, error=val_err).action is RepairAction.REJECT
    assert controller.history.runtime_patches_used == 0
    assert controller.history.environment_patches_used == 0

    assert (
        authoring_runtime_validation.early_readiness_refusal(
            val_err, job=job, source=source, authoring=authoring
        )
        is None
    )

    # End-to-end validate_and_repair: transient filesystem error recovers on retry with 0 repairs.
    attempts = 0
    repairs: list[tuple[str, str]] = []

    async def transient_validate(_job, _source, _authoring):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise val_err
        return authoring_runtime_validation.ValidationOutcome(1)

    async def record_repair(phase, guidance):
        repairs.append((phase, guidance))
        return 0

    async def no_sleep(_seconds):
        return None

    outcome = asyncio.run(
        authoring_runtime_validation.validate_and_repair(
            job,
            source,
            authoring,
            validate=transient_validate,
            repair=record_repair,
            sleeper=no_sleep,
        )
    )
    assert isinstance(outcome, authoring_runtime_validation.ValidationRepairOutcome)
    assert attempts == 3
    assert repairs == []

    # Persistent filesystem error rejects after 2 retries with 0 repairs and no authoring REPAIR_EXHAUSTED.
    persistent_attempts = 0

    async def persistent_validate(_job, _source, _authoring):
        nonlocal persistent_attempts
        persistent_attempts += 1
        raise authoring_runtime_validation.RuntimeValidationError(
            val_err.phase,
            str(val_err),
            diagnostics=val_err.diagnostics,
            failure=val_err.failure,
        )

    with pytest.raises(authoring_runtime_validation.RuntimeValidationError) as persist_info:
        asyncio.run(
            authoring_runtime_validation.validate_and_repair(
                job,
                source,
                authoring,
                validate=persistent_validate,
                repair=record_repair,
                sleeper=no_sleep,
            )
        )
    assert persistent_attempts == 3
    assert repairs == []
    assert persist_info.value.phase == "infrastructure"
    assert persist_info.value.failure is not None
    assert persist_info.value.failure.domain is FailureDomain.INFRASTRUCTURE
    assert persist_info.value.reason is None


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
        ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "fixed port 8000 is already in use",
            process="agent",
            domain=FailureDomain.INFRASTRUCTURE,
        ),
        ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "cannot read .mcp.json: No such file or directory",
            process="agent",
            domain=FailureDomain.INFRASTRUCTURE,
        ),
        ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "world-db: preparing data dir: Device or resource busy",
            process="world-db",
            domain=FailureDomain.INFRASTRUCTURE,
        ),
    ],
    ids=[
        "post-spawn-agent-crash",
        "customer-build-failed",
        "agent-domain-spawn-failed",
        "port-conflict-spawn-infra",
        "stdio-mcp-rewrite-spawn-infra",
        "managed-engine-spawn-infra",
    ],
)
def test_validation_preserves_unrelated_spawn_and_agent_errors(
    tmp_path: Path, monkeypatch, exc: ProcessRuntimeError
) -> None:
    job, source, authoring, secrets_file = _setup_validation_stubs(
        tmp_path, monkeypatch, exc
    )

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

    fallback = authoring_runtime_validation._fallback_diagnostic(
        val_err, authoring=authoring
    )
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="sha256:test",
            phase=RepairPhase.RUNTIME,
            diagnostics=(fallback,),
        ),
        error=val_err,
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT
    assert (
        authoring_runtime_validation.early_readiness_refusal(
            val_err, job=job, source=source, authoring=authoring
        )
        is None
    )
