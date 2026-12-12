"""Tests for InstallLadderAdapter, for_context gating, and ALK-2 ASK interplay."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import authoring_runtime_validation as arv
from fi.alk.harness import input_requests, install_ladder, kit_adapt
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import (
    _NPM_INSTALL,
    _NPM_INSTALL_PINNED_UNLOCKED,
    EnvironmentPlanV2,
)
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.diagnostics import HarnessDiagnostic, RepairOwner
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.install_ladder import (
    ARMED,
    TIERS,
    InstallLadderAdapter,
    Tier,
    TierId,
    for_context,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.process_runtime import PortPlan, SpawnContext


def _ctx(
    tmp_path: Path,
    *,
    exc: RuntimeValidationError,
    alk_features: dict[str, Any] | None = None,
) -> kit_adapt.AdaptContext:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir(exist_ok=True)
    authoring.mkdir(exist_ok=True)
    metadata: dict[str, Any] = {"generic_harness_v1": True}
    if alk_features is not None:
        metadata["alk_features"] = alk_features
    job = SimpleNamespace(metadata=metadata, scenario_count=1)
    return kit_adapt.AdaptContext(
        job=job,
        source=source,
        authoring=authoring,
        exc=exc,
        diagnostics=exc.diagnostics,
        validate=lambda *_a: asyncio.sleep(0),
        headroom=lambda: 600.0,
    )


def _build_error(
    detail: str, *, process_evidence: str = "", reason: FailureReason | None = None
) -> RuntimeValidationError:
    err = RuntimeValidationError(
        "runtime",
        detail,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="runtime",
                code="tool_schema_mismatch",
                message="build failed",
            ),
        ),
        reason=reason,
    )
    err.process_evidence = process_evidence
    return err


def _empty_port_plan() -> PortPlan:
    return PortPlan(
        ordinals={},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )


def _spawn_context(
    tmp_path: Path,
    *,
    runtime_validation: bool = True,
    kit_root: Path | None = None,
    job_metadata: dict[str, Any] | None = None,
) -> SpawnContext:
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    return SpawnContext(
        work_directory=work,
        port_plan=_empty_port_plan(),
        credentials={},
        secret_values={},
        secret_purposes={},
        runtime_validation=runtime_validation,
        kit_root=kit_root,
        job_metadata=job_metadata or {},
    )


def test_adapter_arms_only_on_build_failed_with_trigger(tmp_path: Path) -> None:
    adapter = InstallLadderAdapter()
    assert adapter.name == "install_ladder"
    assert adapter.feature == "install_ladder"
    assert adapter.requires_isolation is True

    exc = _build_error(
        "ProcessRuntimeError: build/build_failed (agent): build step exited 1: EUSAGE",
        process_evidence="npm error code EUSAGE\nnpm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.",
    )
    ctx = _ctx(tmp_path, exc=exc, alk_features={"install_ladder": True})
    assert adapter.applies(ctx) is True

    adapted = asyncio.run(adapter(ctx))
    assert adapted == kit_adapt.Adapted("install_ladder")
    armed_file = ctx.authoring / "generic-harness" / ARMED
    assert armed_file.is_file()
    assert json.loads(armed_file.read_text(encoding="utf-8")) == {"armed": True}

    # Once already armed, applies returns False so the adapter does not loop.
    assert adapter.applies(ctx) is False


@pytest.mark.parametrize(
    ("detail", "evidence"),
    [
        # runtime_unsupported is never armed
        (
            "ProcessRuntimeError: build/runtime_unsupported (agent): python3.9 not found",
            "No matching distribution found",
        ),
        # timeout is never armed
        (
            "ProcessRuntimeError: build/build_failed (agent): build step exceeded the 600.0s timeout: EUSAGE",
            "npm error code EUSAGE",
        ),
        # transient network failure is never armed
        (
            "ProcessRuntimeError: build/build_failed (agent): build step exited 1: connection reset",
            "npm error code EUSAGE\nconnection reset",
        ),
        # non-build stage is never armed
        (
            "ProcessRuntimeError: spawn/spawn_failed (agent): crashed",
            "npm error code ERESOLVE",
        ),
        # empty process_evidence is never armed
        (
            "ProcessRuntimeError: build/build_failed (agent): build step exited 1: EUSAGE",
            "",
        ),
        # unmatched evidence is never armed
        (
            "ProcessRuntimeError: build/build_failed (agent): build step exited 1: syntax error",
            "SyntaxError: unexpected token",
        ),
    ],
)
def test_adapter_never_arms_on_unsupported_timeout_network_or_unmatched(
    tmp_path: Path, detail: str, evidence: str
) -> None:
    adapter = InstallLadderAdapter()
    ctx = _ctx(
        tmp_path,
        exc=_build_error(detail, process_evidence=evidence),
        alk_features={"install_ladder": True},
    )
    assert adapter.applies(ctx) is False


def test_for_context_gating_and_feature_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kit_root = tmp_path / "authoring" / "generic-harness"
    kit_root.mkdir(parents=True)
    (kit_root / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")

    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_INSTALL_LADDER", raising=False)

    # FIXED_USER -> None even when feature is on.
    monkeypatch.setattr(
        install_ladder, "isolation_mode", lambda: IsolationMode.FIXED_USER
    )
    monkeypatch.setenv("ALK_FEATURE_INSTALL_LADDER", "1")
    assert for_context(_spawn_context(tmp_path, kit_root=kit_root)) is None

    # PER_USER + feature off -> None.
    monkeypatch.setattr(
        install_ladder, "isolation_mode", lambda: IsolationMode.PER_USER
    )
    monkeypatch.delenv("ALK_FEATURE_INSTALL_LADDER", raising=False)
    assert for_context(_spawn_context(tmp_path, kit_root=kit_root)) is None

    # PER_USER + runtime_validation=False -> None even when feature is on.
    monkeypatch.setenv("ALK_FEATURE_INSTALL_LADDER", "1")
    assert (
        for_context(
            _spawn_context(tmp_path, runtime_validation=False, kit_root=kit_root)
        )
        is None
    )

    # PER_USER + armed missing -> None.
    empty_kit = tmp_path / "empty-kit"
    empty_kit.mkdir()
    assert for_context(_spawn_context(tmp_path, kit_root=empty_kit)) is None

    # PER_USER + runtime_validation=True + armed + env flag -> Ladder returned and records TIERS.
    ladder = for_context(_spawn_context(tmp_path, kit_root=kit_root))
    assert ladder is not None
    ladder.record(
        "agent",
        Tier(
            id=TierId.NPM_UNLOCKED,
            reset=("node_modules",),
            commands=(
                (
                    "env",
                    "COREPACK_ENV_FILE=0",
                    "corepack",
                    "npm",
                    "install",
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    "--no-package-lock",
                ),
            ),
        ),
        _NPM_INSTALL,
    )
    recorded = json.loads((kit_root / TIERS).read_text(encoding="utf-8"))
    assert recorded == {
        "agent": {"tier": "npm_unlocked", "failed_step": list(_NPM_INSTALL)}
    }

    # Feature enabled via job.metadata["alk_features"] (without env var) -> Ladder returned!
    monkeypatch.delenv("ALK_FEATURE_INSTALL_LADDER", raising=False)
    ctx_meta = _spawn_context(
        tmp_path,
        kit_root=kit_root,
        job_metadata={"alk_features": {"install_ladder": True}},
    )
    assert for_context(ctx_meta) is not None

    # Feature enabled via work_directory/job.json (when SpawnContext.job_metadata is empty).
    work2 = tmp_path / "work2"
    work2.mkdir()
    (work2 / "job.json").write_text(
        json.dumps({"metadata": {"alk_features": {"install_ladder": True}}}),
        encoding="utf-8",
    )
    ctx_job_json = SpawnContext(
        work_directory=work2,
        port_plan=_empty_port_plan(),
        credentials={},
        secret_values={},
        secret_purposes={},
        runtime_validation=True,
        kit_root=kit_root,
    )
    assert for_context(ctx_job_json) is not None

    # ALK_FEATURES_FORCE_OFF=1 wins over job.metadata.
    monkeypatch.setenv("ALK_FEATURES_FORCE_OFF", "1")
    assert for_context(ctx_meta) is None


def test_ladder_runs_before_alk2_ask_and_asks_only_when_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the ladder on, npm_lockfile_out_of_sync arms the ladder first and only
    triggers ALK-2's ASK if the ladder is exhausted on the subsequent pass."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")

    req_path = tmp_path / "run" / "input-request.json"
    ans_path = tmp_path / "run" / "input-answer.json"
    monkeypatch.setattr(input_requests, "REQUEST_PATH", req_path)
    monkeypatch.setattr(input_requests, "ANSWER_PATH", ans_path)
    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_INSTALL_LADDER", raising=False)

    job = SimpleNamespace(
        metadata={
            "generic_harness_v1": True,
            "alk_features": {"install_ladder": True},
            "input_requests": {"version": 1, "warm_seconds": 60},
        },
        scenario_count=1,
    )

    calls = [0]

    async def validate_ladder_exhausts(_job: Any, _src: Path, cur_auth: Path) -> int:
        calls[0] += 1
        if calls[0] == 1:
            assert not (cur_auth / "generic-harness" / ARMED).exists()
        else:
            # Pass 2 runs with the ladder armed; simulate ladder exhaustion.
            assert (cur_auth / "generic-harness" / ARMED).is_file()
        raise _build_error(
            "ProcessRuntimeError: build/build_failed (agent): build step exited 1: EUSAGE",
            process_evidence="npm error code EUSAGE\nnpm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.",
            reason=FailureReason(
                code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
                owner=RepairOwner.SOURCE,
            ),
        )

    now = [0.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(input_requests.time, "monotonic", lambda: now[0])

    async def fast_timeout_sleeper(dt: float) -> None:
        now[0] += dt

    with pytest.raises(input_requests.AwaitingInput) as exc_info:
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=validate_ladder_exhausts,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
                sleeper=fast_timeout_sleeper,
            )
        )

    # Pass 1 armed the ladder (did NOT ask); Pass 2 exhausted the ladder and fell through to ASK!
    assert calls[0] == 2
    assert exc_info.value.request.subject == "node_lockfile"
    assert (
        exc_info.value.request.reason_code == ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC.value
    )
    assert (authoring / "generic-harness" / ARMED).is_file()


def test_winning_tier_triggers_revalidation_and_seals_promoted_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 regression test: when Pass 2 succeeds via the ladder and records
    install-tiers.json, validate_and_repair MUST re-validate Pass 3 so promote()
    seals the winning argv into certified-bundle before certification."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")

    monkeypatch.setattr(kit_adapt, "isolation_mode", lambda: IsolationMode.PER_USER)
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.delenv("ALK_FEATURES_ALL", raising=False)
    monkeypatch.delenv("ALK_FEATURE_INSTALL_LADDER", raising=False)

    job = SimpleNamespace(
        metadata={
            "generic_harness_v1": True,
            "alk_features": {"install_ladder": True},
        },
        scenario_count=1,
    )

    base_plan = EnvironmentPlanV2(
        packaging="hosted_process",
        control_service="agent",
        processes=(
            SourceProcess(
                name="agent",
                user=ProcessUser.SVC_AGENT,
                working_directory=".",
                build_commands=[
                    ["python3", "-I", "-c", "print('node probe')"],
                    list(_NPM_INSTALL),
                ],
                run_command=["node", "index.js"],
            ),
        ),
        capabilities={},
        readiness=(),
    )

    pass_commands: list[list[list[str]]] = []

    async def fake_validate(_job: Any, _src: Path, cur_auth: Path) -> int:
        # Mirror author_bundle_v2 -> install_ladder.promote(plan, authoring)
        compiled_plan = install_ladder.promote(base_plan, cur_auth)
        cmds = list(compiled_plan.processes[0].build_commands)
        pass_commands.append(cmds)

        # Pass 1: tier 0 npm ci fails with EUSAGE (not armed yet).
        if len(pass_commands) == 1:
            assert cmds[1] == list(_NPM_INSTALL)
            raise _build_error(
                "ProcessRuntimeError: build/build_failed (agent): build step exited 1: EUSAGE",
                process_evidence="npm error code EUSAGE\nnpm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.",
            )

        # Pass 2: compiled with tier 0 (no install-tiers.json yet); ladder rescues build
        # and writes install-tiers.json, then freezes tier-0 bundle.
        bundle_dir = tmp_path / f"bundle-pass-{len(pass_commands)}"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "manifest.json").write_text(
            json.dumps({"processes": [{"name": "agent", "build_commands": cmds}]}),
            encoding="utf-8",
        )
        if len(pass_commands) == 2:
            assert (cur_auth / "generic-harness" / ARMED).is_file()
            assert cmds[1] == list(_NPM_INSTALL)
            (cur_auth / "generic-harness" / TIERS).write_text(
                json.dumps(
                    {
                        "agent": {
                            "tier": TierId.NPM_UNLOCKED.value,
                            "failed_step": list(_NPM_INSTALL),
                        }
                    }
                ),
                encoding="utf-8",
            )
            arv._freeze_certified_bundle(bundle_dir, cur_auth)
            return 1

        # Pass 3: promote() has sealed NPM_UNLOCKED into the compiled bundle!
        assert cmds[1] == list(_NPM_INSTALL_PINNED_UNLOCKED)
        arv._freeze_certified_bundle(bundle_dir, cur_auth)
        return 1

    asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=lambda *_a, **_kw: asyncio.sleep(0),
        )
    )

    assert len(pass_commands) == 3
    frozen_manifest = json.loads(
        (
            authoring / "generic-harness" / "certified-bundle" / "manifest.json"
        ).read_text(encoding="utf-8")
    )
    assert frozen_manifest["processes"][0]["build_commands"][1] == list(
        _NPM_INSTALL_PINNED_UNLOCKED
    )


def test_sealed_runtime_proof_provider_disables_install_ladder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sealed proofs must never consult or arm the install ladder."""
    authoring = tmp_path / "authoring"
    kit_root = authoring / "generic-harness"
    kit_root.mkdir(parents=True)
    (kit_root / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}", encoding="utf-8")

    job = SimpleNamespace(
        metadata={"alk_features": {"install_ladder": True}},
        agent=SimpleNamespace(secret_refs={}),
    )
    monkeypatch.setattr(
        install_ladder, "isolation_mode", lambda: IsolationMode.PER_USER
    )
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_INSTALL_LADDER", "1")

    validation_provider = arv._runtime_provider(
        job, secrets, authoring, local_runtime=True, generic=True
    )
    assert validation_provider._kit_root == kit_root

    sealed_proof_provider = arv._runtime_provider(
        job,
        secrets,
        authoring,
        local_runtime=True,
        generic=True,
        allow_install_ladder=False,
    )
    assert sealed_proof_provider._kit_root is None
    assert (
        for_context(
            _spawn_context(
                tmp_path,
                runtime_validation=True,
                kit_root=sealed_proof_provider._kit_root,
                job_metadata={"alk_features": {"install_ladder": True}},
            )
        )
        is None
    )


def test_validate_once_enables_ladder_while_prove_on_sealed_runtime_disables_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0/P2 regression test: validate_once must leave allow_install_ladder enabled
    (kit_root set), while prove_on_sealed_runtime must pass allow_install_ladder=False."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}", encoding="utf-8")

    job = SimpleNamespace(
        job_id="job-1",
        metadata={"generic_harness_v1": True, "alk_features": {"install_ladder": True}},
        agent=SimpleNamespace(secret_refs={}, mode=None),
        runtime=SimpleNamespace(cpu_units=1, memory_mb=512),
        security=None,
    )

    class _CapturedProvider(BaseException):
        def __init__(self, kwargs: dict[str, Any], kit_root: Path | None) -> None:
            self.kwargs = kwargs
            self.kit_root = kit_root

    real_runtime_provider = arv._runtime_provider

    def spy_runtime_provider(*args: Any, **kwargs: Any):
        provider = real_runtime_provider(*args, **kwargs)
        raise _CapturedProvider(dict(kwargs), provider._kit_root)

    monkeypatch.setattr(arv, "_runtime_provider", spy_runtime_provider)
    monkeypatch.setattr(
        arv, "detect_unsupported_voice_transport", lambda *_a, **_kw: None
    )

    # 1. validate_once must construct the provider with allow_install_ladder enabled (kit_root set).
    with pytest.raises(_CapturedProvider) as validate_cap:
        asyncio.run(
            arv.validate_once(
                job,
                source,
                authoring,
                secrets_path=secrets,
                local_runtime=True,
            )
        )
    assert validate_cap.value.kwargs.get("allow_install_ladder", True) is True
    assert validate_cap.value.kit_root == authoring / "generic-harness"

    # 2. prove_on_sealed_runtime must pass allow_install_ladder=False (kit_root=None).
    bundle = authoring / "environment-bundle"
    bundle.mkdir(parents=True)
    (bundle / "contract.json").write_text("{}", encoding="utf-8")
    fake_manifest = SimpleNamespace(
        runtime=SimpleNamespace(kind=arv.bundle_v2.RuntimeKindV2.PROCESS),
        capabilities={arv.live_proof.TOOL_PROXY: object()},
    )
    monkeypatch.setattr(arv.bundle_v2, "load_bundle_v2", lambda _p: fake_manifest)
    monkeypatch.setattr(
        arv.AgentContract,
        "model_validate_json",
        classmethod(lambda cls, _raw: object()),
    )

    with pytest.raises(_CapturedProvider) as proof_cap:
        asyncio.run(
            arv.prove_on_sealed_runtime(
                job,
                source,
                authoring,
                secrets_path=secrets,
                local_runtime=True,
            )
        )
    assert proof_cap.value.kwargs.get("allow_install_ladder") is False
    assert proof_cap.value.kit_root is None


def test_recorded_tier_revalidation_respects_deadline_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a passing validation records install-tiers.json with exhausted deadline
    headroom, validate_and_repair fails typed instead of running past deadline_at."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")

    now = [1000.0]
    monkeypatch.setattr(arv, "_wall_clock", lambda: now[0])
    monkeypatch.setattr(arv, "_held_clock", lambda: now[0])

    job = SimpleNamespace(
        metadata={
            "generic_harness_v1": True,
            "alk_features": {"install_ladder": True},
        },
        scenario_count=1,
    )

    calls = [0]

    async def validate_records_tier_at_deadline(
        _job: Any, _src: Path, cur_auth: Path
    ) -> int:
        calls[0] += 1
        now[0] += 50.0
        tiers_file = cur_auth / "generic-harness" / TIERS
        tiers_file.parent.mkdir(parents=True, exist_ok=True)
        tiers_file.write_text(
            json.dumps(
                {
                    "agent": {
                        "tier": TierId.NPM_UNLOCKED.value,
                        "failed_step": list(_NPM_INSTALL),
                    }
                }
            ),
            encoding="utf-8",
        )
        return 1

    # Deadline is already past (now + DEADLINE_MARGIN_SECONDS + last_validation) after pass 1.
    with pytest.raises(
        RuntimeValidationError,
        match="build deadline headroom exhausted before sealing",
    ):
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=validate_records_tier_at_deadline,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
                deadline_at=1060.0,
            )
        )
    assert calls[0] == 1


def test_adapter_arms_on_spawn_import_error_for_poetry1_pyproject_and_not_pep621(
    tmp_path: Path,
) -> None:
    """Live E2B V-5b regression: uv 0.13+ exits 0 with an empty .venv on Poetry 1.x
    ([tool.poetry], no [project]), so the first failure is spawn_failed/ModuleNotFoundError."""
    adapter = InstallLadderAdapter()
    poetry_toml = (
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        '[tool.poetry.dependencies]\npython = "^3.12"\nuvicorn = "^0.30"\n'
        '[build-system]\nrequires = ["poetry-core"]\n'
        'build-backend = "poetry.core.masonry.api"\n'
    )

    # 1. Poetry 1.x at repo root + depends_on/spawn_failed + ModuleNotFoundError -> arms.
    case1 = tmp_path / "poetry_root"
    (case1 / "source").mkdir(parents=True)
    (case1 / "source" / "pyproject.toml").write_text(poetry_toml, encoding="utf-8")
    exc_uvicorn = _build_error(
        "ProcessRuntimeError: depends_on/spawn_failed (agent): ModuleNotFoundError: No module named 'uvicorn'",
    )
    assert adapter.applies(_ctx(case1, exc=exc_uvicorn)) is True

    # 2. Poetry 1.x in a nested subfolder + ModuleNotFoundError only in process_evidence -> arms.
    case2 = tmp_path / "poetry_nested"
    (case2 / "source" / "services" / "agent").mkdir(parents=True)
    (case2 / "source" / "services" / "agent" / "pyproject.toml").write_text(
        poetry_toml, encoding="utf-8"
    )
    exc_evidence_only = _build_error(
        "ProcessRuntimeError: spawn/spawn_failed (agent): exited with code 1",
        process_evidence="Traceback:\nModuleNotFoundError: No module named 'fastapi'\n",
    )
    assert adapter.applies(_ctx(case2, exc=exc_evidence_only)) is True

    # 3. Normal PEP 621 pyproject.toml (has [project]) -> MUST NOT arm.
    case3 = tmp_path / "pep621"
    (case3 / "source").mkdir(parents=True)
    (case3 / "source" / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["uvicorn"]\n',
        encoding="utf-8",
    )
    assert adapter.applies(_ctx(case3, exc=exc_uvicorn)) is False

    # 4. uv workspace root without [project] -> MUST NOT arm.
    case4 = tmp_path / "uv_workspace"
    (case4 / "source").mkdir(parents=True)
    (case4 / "source" / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n'
        '[build-system]\nrequires = ["hatchling"]\n',
        encoding="utf-8",
    )
    assert adapter.applies(_ctx(case4, exc=exc_uvicorn)) is False

    # 5. Poetry 1.x but NO ModuleNotFoundError/ImportError -> MUST NOT arm.
    exc_key_error = _build_error(
        "ProcessRuntimeError: depends_on/spawn_failed (agent): KeyError: 'API_KEY'",
    )
    assert adapter.applies(_ctx(case1, exc=exc_key_error)) is False

    # 6. Poetry 1.x but runtime_unsupported -> MUST NOT arm.
    exc_unsupported = _build_error(
        "ProcessRuntimeError: build/runtime_unsupported (agent): ImportError",
        process_evidence="ImportError: python3.9 not available",
    )
    assert adapter.applies(_ctx(case1, exc=exc_unsupported)) is False


def test_soft_only_outcome_after_recorded_tier_revalidates_before_sealing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 regression test: when a pass records install-tiers.json and then raises a
    soft-only error (e.g. CUA certification soft outcome), validate_and_repair MUST
    re-validate the promoted bundle before any seal_soft_outcome return."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")

    job = SimpleNamespace(
        metadata={
            "generic_harness_v1": True,
            "alk_features": {"install_ladder": True},
        },
        scenario_count=1,
    )
    base_plan = EnvironmentPlanV2(
        packaging="hosted_process",
        control_service="agent",
        processes=(
            SourceProcess(
                name="agent",
                user=ProcessUser.SVC_AGENT,
                working_directory=".",
                build_commands=[
                    ["python3", "-I", "-c", "print('node probe')"],
                    list(_NPM_INSTALL),
                ],
                run_command=["node", "index.js"],
            ),
        ),
        capabilities={},
        readiness=(),
    )

    passes: list[list[list[str]]] = []

    async def fake_validate(_job: Any, _src: Path, cur_auth: Path) -> int:
        compiled = install_ladder.promote(base_plan, cur_auth)
        cmds = list(compiled.processes[0].build_commands)
        passes.append(cmds)

        bundle_dir = tmp_path / f"soft-bundle-{len(passes)}"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "manifest.json").write_text(
            json.dumps({"processes": [{"name": "agent", "build_commands": cmds}]}),
            encoding="utf-8",
        )
        if len(passes) == 1:
            tiers_file = cur_auth / "generic-harness" / TIERS
            tiers_file.parent.mkdir(parents=True, exist_ok=True)
            tiers_file.write_text(
                json.dumps(
                    {
                        "agent": {
                            "tier": TierId.NPM_UNLOCKED.value,
                            "failed_step": list(_NPM_INSTALL),
                        }
                    }
                ),
                encoding="utf-8",
            )
        arv._freeze_certified_bundle(bundle_dir, cur_auth)
        raise RuntimeValidationError(
            "runtime",
            "cua_certification_failed: soft check",
            diagnostics=(
                HarnessDiagnostic.create(
                    stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    component="cua",
                    code="tool_schema_mismatch",
                    message="soft failure",
                ),
            ),
            severity="soft",
        )

    monkeypatch.setattr(
        arv, "stamp_certified_bundle_rl_eligibility", lambda *_a, **_kw: None
    )

    outcome = asyncio.run(
        validate_and_repair(
            job,
            source,
            authoring,
            validate=fake_validate,
            repair=lambda *_a, **_kw: asyncio.sleep(0),
        )
    )
    assert outcome is not None
    assert len(passes) == 2
    assert passes[0][1] == list(_NPM_INSTALL)
    assert passes[1][1] == list(_NPM_INSTALL_PINNED_UNLOCKED)
    frozen_manifest = json.loads(
        (
            authoring / "generic-harness" / "certified-bundle" / "manifest.json"
        ).read_text(encoding="utf-8")
    )
    assert frozen_manifest["processes"][0]["build_commands"][1] == list(
        _NPM_INSTALL_PINNED_UNLOCKED
    )


def test_recorder_merges_multi_process_tiers_without_overwriting_earlier_winners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When process A wins a tier and process B later wins a tier, install-tiers.json
    must preserve process A's recorded tier alongside process B's."""
    kit_root = tmp_path / "authoring" / "generic-harness"
    kit_root.mkdir(parents=True)
    (kit_root / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")

    monkeypatch.setattr(
        install_ladder, "isolation_mode", lambda: IsolationMode.PER_USER
    )
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_INSTALL_LADDER", "1")

    ladder = for_context(_spawn_context(tmp_path, kit_root=kit_root))
    assert ladder is not None

    node_tier = Tier(
        id=TierId.NPM_UNLOCKED,
        reset=("node_modules",),
        commands=(tuple(_NPM_INSTALL_PINNED_UNLOCKED),),
    )
    py_tier = Tier(
        id=TierId.UV_PIP_PROJECT,
        reset=(".venv",),
        commands=(
            (
                "uv",
                "--no-config",
                "venv",
                "--allow-existing",
                "--python",
                "python3.12",
                ".venv",
            ),
            (
                "uv",
                "--no-config",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                ".",
            ),
        ),
    )
    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]

    ladder.record("frontend", node_tier, _NPM_INSTALL)
    ladder.record("backend", py_tier, uv_step)

    recorded = json.loads((kit_root / TIERS).read_text(encoding="utf-8"))
    assert recorded == {
        "frontend": {
            "tier": TierId.NPM_UNLOCKED.value,
            "failed_step": list(_NPM_INSTALL),
        },
        "backend": {
            "tier": TierId.UV_PIP_PROJECT.value,
            "failed_step": uv_step,
        },
    }


def test_recorder_node_continuation_vs_ignore_and_resolve_and_cross_manager_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: recorder preserves original tier-0 failed_step ONLY for a true
    Node continuation, never gluing a stale npm/pnpm entry onto a fresh tier-0 step."""
    from fi.alk.harness.bundle_author_v2 import _PNPM_INSTALL

    monkeypatch.setattr(
        install_ladder, "isolation_mode", lambda: IsolationMode.PER_USER
    )
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_INSTALL_LADDER", "1")

    legacy_tier = Tier(
        id=TierId.NPM_UNLOCKED_LEGACY_PEERS,
        reset=("node_modules",),
        commands=((*_NPM_INSTALL_PINNED_UNLOCKED, "--legacy-peer-deps"),),
    )
    unlocked_tier = Tier(
        id=TierId.NPM_UNLOCKED,
        reset=("node_modules",),
        commands=(tuple(_NPM_INSTALL_PINNED_UNLOCKED),),
    )

    # 1. ALK-2 node_lockfile=ignore_and_resolve: tier 0 is now _NPM_INSTALL_PINNED_UNLOCKED.
    kit1 = tmp_path / "case1" / "generic-harness"
    kit1.mkdir(parents=True)
    (kit1 / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")
    ladder_t0 = for_context(_spawn_context(tmp_path / "w1", kit_root=kit1))
    assert ladder_t0 is not None
    ladder_t0.record("agent", unlocked_tier, _NPM_INSTALL)

    ladder_override = for_context(
        _spawn_context(
            tmp_path / "w1b",
            kit_root=kit1,
            job_metadata={
                "input_requests": {"version": 1},
                "build_overrides": {"node_lockfile": "ignore_and_resolve"},
            },
        )
    )
    assert ladder_override is not None
    ladder_override.record("agent", legacy_tier, _NPM_INSTALL_PINNED_UNLOCKED)
    rec1 = json.loads((kit1 / TIERS).read_text(encoding="utf-8"))
    assert rec1["agent"] == {
        "tier": TierId.NPM_UNLOCKED_LEGACY_PEERS.value,
        "failed_step": list(_NPM_INSTALL_PINNED_UNLOCKED),
    }

    # 2. Stale pnpm_unfrozen entry followed by npm ERESOLVE -> does NOT glue pnpm failed_step.
    kit2 = tmp_path / "case2" / "generic-harness"
    kit2.mkdir(parents=True)
    (kit2 / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")
    (kit2 / TIERS).write_text(
        json.dumps(
            {
                "agent": {
                    "tier": TierId.PNPM_UNFROZEN.value,
                    "failed_step": list(_PNPM_INSTALL),
                }
            }
        ),
        encoding="utf-8",
    )
    ladder2 = for_context(_spawn_context(tmp_path / "w2", kit_root=kit2))
    assert ladder2 is not None
    ladder2.record("agent", legacy_tier, _NPM_INSTALL)
    rec2 = json.loads((kit2 / TIERS).read_text(encoding="utf-8"))
    assert rec2["agent"] == {
        "tier": TierId.NPM_UNLOCKED_LEGACY_PEERS.value,
        "failed_step": list(_NPM_INSTALL),
    }

    # 3. True Node continuation (no ignore_and_resolve): npm ci -> npm_unlocked -> legacy_peers
    #    keeps original tier-0 failed_step (_NPM_INSTALL).
    kit3 = tmp_path / "case3" / "generic-harness"
    kit3.mkdir(parents=True)
    (kit3 / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")
    ladder3 = for_context(_spawn_context(tmp_path / "w3", kit_root=kit3))
    assert ladder3 is not None
    ladder3.record("agent", unlocked_tier, _NPM_INSTALL)
    ladder3.record("agent", legacy_tier, _NPM_INSTALL_PINNED_UNLOCKED)
    rec3 = json.loads((kit3 / TIERS).read_text(encoding="utf-8"))
    assert rec3["agent"] == {
        "tier": TierId.NPM_UNLOCKED_LEGACY_PEERS.value,
        "failed_step": list(_NPM_INSTALL),
    }


def test_chained_python_tier_and_unsealed_ladder_recovery_fail_closed_in_one_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1/P2 regression: chaining a Python tier onto a promoted Python step refuses to
    overwrite install-tiers.json and sets USED_MARKER so validate_and_repair fails closed
    in 1 round instead of certifying an unpromoted bundle or oscillating 8 times."""
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    kit_root = authoring / "generic-harness"
    source.mkdir()
    kit_root.mkdir(parents=True)
    (source / "pyproject.toml").write_text(
        '[tool.poetry]\nname = "demo"\n', encoding="utf-8"
    )
    (kit_root / ARMED).write_text(json.dumps({"armed": True}), encoding="utf-8")

    uv_step = ["uv", "sync", "--no-cache", "--python", "python3.12", "--no-dev"]
    promoted_pip = [
        "uv",
        "--no-config",
        "pip",
        "install",
        "--no-cache",
        "--python",
        ".venv/bin/python",
        ".",
    ]
    initial_tiers = {
        "agent": {
            "tier": TierId.UV_PIP_PROJECT.value,
            "failed_step": uv_step,
        }
    }
    (kit_root / TIERS).write_text(
        json.dumps(initial_tiers, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        install_ladder, "isolation_mode", lambda: IsolationMode.PER_USER
    )
    monkeypatch.delenv("ALK_FEATURES_FORCE_OFF", raising=False)
    monkeypatch.setenv("ALK_FEATURE_INSTALL_LADDER", "1")

    job = SimpleNamespace(
        metadata={"generic_harness_v1": True, "alk_features": {"install_ladder": True}},
        scenario_count=1,
    )

    py_next = Tier(
        id=TierId.PY_NEXT_VERSION,
        reset=(".venv",),
        commands=(
            (
                "uv",
                "--no-config",
                "venv",
                "--allow-existing",
                "--python",
                "python3.13",
                ".venv",
            ),
            (
                "uv",
                "--no-config",
                "pip",
                "install",
                "--no-cache",
                "--python",
                ".venv/bin/python",
                ".",
            ),
        ),
    )

    calls = [0]

    async def validate_chained_python(_job: Any, _src: Path, cur_auth: Path) -> int:
        calls[0] += 1
        ladder = for_context(
            _spawn_context(tmp_path / "work", kit_root=cur_auth / "generic-harness")
        )
        assert ladder is not None
        # Promoted pip step fails and chains py_next_version -> recorder must NOT overwrite
        # install-tiers.json and MUST touch USED_MARKER.
        ladder.record("agent", py_next, promoted_pip)
        return 1

    with pytest.raises(
        RuntimeValidationError,
        match="install ladder recovered but promotion did not seal the tier",
    ):
        asyncio.run(
            validate_and_repair(
                job,
                source,
                authoring,
                validate=validate_chained_python,
                repair=lambda *_a, **_kw: asyncio.sleep(0),
            )
        )

    assert calls[0] == 1
    assert json.loads((kit_root / TIERS).read_text(encoding="utf-8")) == initial_tiers
    assert (kit_root / install_ladder.USED_MARKER).is_file()
