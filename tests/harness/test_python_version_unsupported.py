"""Regression tests for unprovisioned Python minor refusal, uv download guard, and zero-loop rejection."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _classify_validation_reason,
    _fallback_diagnostic,
    early_readiness_refusal,
    validate_and_repair,
)
from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _plan_python
from fi.alk.harness.bundle_v2 import SourceProcess
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.generated_runtime import (
    _NATIVE_PYTHONS,
    GeneratedRuntimeError,
    _python_language_version,
)
from fi.alk.harness.input_requests import InputPolicy, InputType
from fi.alk.harness.job import FailureDomain, HarnessJob
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)


def _job(*, input_requests_enabled: bool = False) -> HarnessJob:
    metadata: dict[str, Any] = {"generic_harness_v1": True}
    if input_requests_enabled:
        metadata["input_requests"] = {"version": 1}
    return HarnessJob.model_validate(
        {
            "job_id": "job-py-unsupported",
            "run_id": "run-py-unsupported",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "src-py"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": metadata,
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _source_process(
    *,
    working_directory: str = "svc",
    build_commands: list[list[str]] | None = None,
    build_environment: dict[str, str] | None = None,
) -> SourceProcess:
    return SourceProcess.model_validate(
        {
            "name": "agent",
            "working_directory": working_directory,
            "build_commands": build_commands if build_commands is not None else [],
            "build_environment": build_environment or {},
            "run_command": ["python3", "-m", "http.server", "8000"],
            "user": "svc-agent",
        }
    )


@pytest.mark.parametrize(
    ("declared", "requires"),
    [
        ("3.15", "==3.15.*"),
        ("3.15.3", "==3.15.*"),
        ("3.15", ">=3.15"),
        (">=3.15", ">=3.15"),
        ("3.10", "==3.10.*"),
        ("3.10", ">=3.10,<3.11"),
        ("3.10.12", "==3.10.*"),
    ],
)
def test_native_python_language_version_refuses_unprovisioned_minor_pins(
    tmp_path: Path, declared: str, requires: str
) -> None:
    if not any(ch in declared for ch in "<>=!~,*"):
        (tmp_path / ".python-version").write_text(f"{declared}\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
        encoding="utf-8",
    )

    with pytest.raises(
        GeneratedRuntimeError, match="generated_runtime_python_version_unsupported"
    ) as exc_info:
        _python_language_version(tmp_path, declared, interpreter_selector=True)

    reason = exc_info.value.reason
    assert reason is not None
    assert reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert reason.owner is RepairOwner.SOURCE
    assert reason.evidence and reason.evidence[0].source_path == "pyproject.toml"

    # Explicit user override and Docker image-tag selection remain preserved.
    assert (
        _python_language_version(
            tmp_path, declared, interpreter_selector=True, override="3.12"
        )
        == "3.12"
    )
    if not any(ch in declared for ch in "<>=!~,*"):
        assert (
            _python_language_version(tmp_path, declared, interpreter_selector=False)
            == declared
        )


@pytest.mark.parametrize(
    ("declared", "requires", "uv_environments"),
    [
        ("3.10", ">=3.10", ["python_version == '3.10'"]),
        ("3.15", ">=3.10", ["python_version >= '3.15'"]),
        ("3.12", ">=3.11,<3.13", ["python_version >= '3.14'"]),
    ],
)
def test_repo_uv_environments_excluding_all_shipped_pythons_refuses_as_source(
    tmp_path: Path, declared: str, requires: str, uv_environments: list[str]
) -> None:
    env_toml = ", ".join(f'"{item}"' for item in uv_environments)
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n'
        f"[tool.uv]\nenvironments = [{env_toml}]\n",
        encoding="utf-8",
    )

    with pytest.raises(
        GeneratedRuntimeError, match="generated_runtime_python_version_unsupported"
    ) as exc_info:
        _python_language_version(tmp_path, declared, interpreter_selector=True)

    reason = exc_info.value.reason
    assert reason is not None
    assert reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert reason.owner is RepairOwner.SOURCE
    assert reason.evidence and reason.evidence[0].source_path == "pyproject.toml"


@pytest.mark.parametrize(
    ("runtime_version", "dot_python_version", "requires", "uv_environments"),
    [
        ("3.10", None, ">=3.11", None),
        ("", "3.10", ">=3.11", None),
        ("<3.11", None, ">=3.11", None),
        ("3.10.12", None, ">=3.11", None),
        ("3.10", None, ">=3.14", None),
        ("3.11", "3.14", ">=3.11,<3.15", ["python_version >= '3.14'"]),
    ],
    ids=[
        "runtime_version_310_on_ge311",
        "stale_dot_python_version_310_on_ge311",
        "runtime_version_lt311_on_ge311",
        "runtime_version_310_patch_on_ge311",
        "runtime_version_310_on_ge314",
        "runtime_version_311_on_uv_env_ge314",
    ],
)
def test_compatible_repo_with_conflicting_runtime_version_or_stale_pin_stays_repairable(
    tmp_path: Path,
    runtime_version: str,
    dot_python_version: str | None,
    requires: str,
    uv_environments: list[str] | None,
) -> None:
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    pyproject = (
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n'
    )
    if uv_environments is not None:
        env_toml = ", ".join(f'"{item}"' for item in uv_environments)
        pyproject += f"[tool.uv]\nenvironments = [{env_toml}]\n"
    (source / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    if dot_python_version is not None:
        (source / ".python-version").write_text(
            f"{dot_python_version}\n", encoding="utf-8"
        )

    with pytest.raises(
        BundleAuthorError, match="generated_runtime_python_version_unsupported"
    ) as exc_info:
        _plan_python(
            source,
            name="agent",
            root=source,
            entry="agent.py",
            control=True,
            needs_secrets=False,
            version=runtime_version,
        )

    assert exc_info.value.reason is None

    val_exc = RuntimeValidationError(
        "runtime",
        f"BundleAuthorError: {exc_info.value}",
        reason=exc_info.value.reason,
    )
    diag = _fallback_diagnostic(val_exc, authoring=authoring)
    assert diag.code == "generated_runtime_plan_invalid"
    assert diag.owner is RepairOwner.AUTHORING

    for input_requests_enabled in (False, True):
        decision = RepairController(
            input_policy=InputPolicy.from_job(
                _job(input_requests_enabled=input_requests_enabled)
            )
        ).decide(
            CandidateObservation(
                candidate_hash="sha256:cand-repairable",
                phase=RepairPhase.RUNTIME,
                diagnostics=(diag,),
            ),
            error=val_exc,
            source=source,
        )
        assert decision.action is RepairAction.PATCH_ENVIRONMENT
        assert (
            early_readiness_refusal(
                val_exc,
                job=_job(input_requests_enabled=input_requests_enabled),
                source=source,
                authoring=authoring,
            )
            is None
        )

    # End-to-end validate_and_repair patches runtime.version and succeeds.
    current_version = runtime_version
    validate_calls = 0
    repair_calls = 0

    async def _validate(*_args: Any) -> Any:
        nonlocal validate_calls
        validate_calls += 1
        try:
            _plan_python(
                source,
                name="agent",
                root=source,
                entry="agent.py",
                control=True,
                needs_secrets=False,
                version=current_version,
            )
            return 1
        except BundleAuthorError as err:
            raise RuntimeValidationError(
                "runtime", f"BundleAuthorError: {err}", reason=err.reason
            ) from err

    async def _repair(*_args: Any) -> int:
        nonlocal current_version, repair_calls
        repair_calls += 1
        current_version = "3.14"
        (authoring / "contract.json").write_text(
            '{"runtime":{"version":"3.14"}}\n', encoding="utf-8"
        )
        return 0

    controller = RepairController()
    asyncio.run(
        validate_and_repair(
            _job(input_requests_enabled=False),
            source,
            authoring,
            validate=_validate,
            repair=_repair,
            controller=controller,
        )
    )
    assert validate_calls == 2
    assert repair_calls == 1
    assert [d.action for d in controller.history.decisions] == [
        RepairAction.PATCH_ENVIRONMENT,
        RepairAction.CERTIFY,
    ]


def test_plan_python_refuses_dot_python_version_315_with_requires_python_315(
    tmp_path: Path,
) -> None:
    (tmp_path / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / ".python-version").write_text("3.15\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )

    with pytest.raises(
        BundleAuthorError, match="generated_runtime_python_version_unsupported"
    ) as exc_info:
        _plan_python(
            tmp_path,
            name="agent",
            root=tmp_path,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )

    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert exc_info.value.reason.owner is RepairOwner.SOURCE


def test_build_process_tree_sets_uv_python_downloads_never_by_default(
    tmp_path: Path,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    seen_envs: list[dict[str, str]] = []

    def fake_run(step, *, cwd, env, **kwargs):
        seen_envs.append(dict(env))
        return subprocess.CompletedProcess(step, 0, stdout="", stderr="")

    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-default",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "never"

    pr.build_process_tree(
        _source_process(
            build_commands=[["uv", "sync"]],
            build_environment={"UV_PYTHON_DOWNLOADS": "automatic"},
        ),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-override",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "automatic"


def test_blocked_python_build_standalone_download_classifies_as_unsupported_without_retries(
    tmp_path: Path,
) -> None:
    svc = tmp_path / "source" / "svc"
    svc.mkdir(parents=True)
    (svc / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )

    attempts = 0

    def fake_run(step, *, cwd, env, **kwargs):
        nonlocal attempts
        attempts += 1
        return subprocess.CompletedProcess(
            step,
            2,
            stdout="",
            stderr=(
                "error: Failed to download https://github.com/astral-sh/python-build-standalone/"
                "releases/download/20260401/cpython-3.15.3+20260401-x86_64-unknown-linux-gnu.tar.gz\n"
                "  Caused by: client error (Connect): connection refused (ECONNREFUSED)\n"
            ),
        )

    with pytest.raises(pr.ProcessRuntimeError) as exc_info:
        pr.build_process_tree(
            _source_process(
                build_commands=[["uv", "sync", "--python", "==3.15.*"]],
            ),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            build_step_network_retries=2,
            sleep=lambda _delay: None,
        )

    assert attempts == 1
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.domain is FailureDomain.ENVIRONMENT
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert exc_info.value.reason.owner is RepairOwner.SOURCE


def test_blocked_mirrored_cpython_download_without_pyproject_classifies_as_unsupported(
    tmp_path: Path,
) -> None:
    svc = tmp_path / "source" / "svc"
    svc.mkdir(parents=True)

    attempts = 0

    def fake_run(step, *, cwd, env, **kwargs):
        nonlocal attempts
        attempts += 1
        return subprocess.CompletedProcess(
            step,
            2,
            stdout="",
            stderr=(
                "error: Failed to download https://mirror.example.com/pythons/"
                "cpython-3.15.3+20260401-x86_64-unknown-linux-gnu.tar.gz\n"
                "  Caused by: client error (Connect): connection refused (ECONNREFUSED)\n"
            ),
        )

    with pytest.raises(pr.ProcessRuntimeError) as exc_info:
        pr.build_process_tree(
            _source_process(build_commands=[["uv", "sync", "--python", "3.15"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            build_step_network_retries=2,
            sleep=lambda _delay: None,
        )

    assert attempts == 1
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.domain is FailureDomain.ENVIRONMENT
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert exc_info.value.reason.owner is RepairOwner.SOURCE


@pytest.mark.parametrize(
    ("requires", "stderr"),
    [
        (
            ">=3.11",
            "error: No interpreter found for Python 3.10 in managed installations or search path\n",
        ),
        (
            ">=3.12",
            "error: No interpreter found for Python ==3.11.*,>=3.12 in managed installations or search path\n",
        ),
        (
            ">=3.11",
            "error: Failed to download https://github.com/astral-sh/python-build-standalone/"
            "releases/download/20260401/cpython-3.10.15+20260401-x86_64-unknown-linux-gnu.tar.gz\n"
            "  Caused by: client error (Connect): connection refused (ECONNREFUSED)\n",
        ),
    ],
    ids=[
        "no_interpreter_310_on_ge311",
        "no_interpreter_311_on_ge312",
        "blocked_pbs_310_on_ge311",
    ],
)
def test_build_missing_interpreter_on_compatible_repo_stays_repairable(
    tmp_path: Path, requires: str, stderr: str
) -> None:
    svc = tmp_path / "source" / "svc"
    svc.mkdir(parents=True)
    (svc / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
        encoding="utf-8",
    )

    attempts = 0

    def fake_run(step, *, cwd, env, **kwargs):
        nonlocal attempts
        attempts += 1
        return subprocess.CompletedProcess(step, 2, stdout="", stderr=stderr)

    with pytest.raises(pr.ProcessRuntimeError) as exc_info:
        pr.build_process_tree(
            _source_process(build_commands=[["uv", "sync", "--python", "3.10"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            build_step_network_retries=2,
            sleep=lambda _delay: None,
        )

    assert attempts == 1
    assert exc_info.value.code == "runtime_unsupported"
    assert exc_info.value.domain is FailureDomain.ENVIRONMENT
    assert exc_info.value.reason is None

    val_exc = RuntimeValidationError(
        "runtime",
        f"ProcessRuntimeError: {exc_info.value}",
        reason=exc_info.value.reason,
    )
    assert (
        _classify_validation_reason(val_exc, source=tmp_path / "source") is None
    )
    diag = _fallback_diagnostic(val_exc)
    assert diag.code == "generated_runtime_plan_invalid"
    assert diag.owner is RepairOwner.AUTHORING


@pytest.mark.parametrize(
    ("pkg_spec", "transient_cause"),
    [
        ("python-dotenv==1.0.1", "client error (Connect): connection reset by peer"),
        ("python-multipart==0.0.20", "Request failed after 3 retries"),
        ("python-dateutil==2.9.0.post0", "operation timed out"),
        ("opencv-python==4.10.0.84", "connection timed out"),
        ("google-api-python-client==2.154.0", "temporary failure in name resolution"),
    ],
)
def test_pypi_packages_named_with_python_keep_transient_retries_and_build_failed(
    tmp_path: Path, pkg_spec: str, transient_cause: str
) -> None:
    svc = tmp_path / "source" / "svc"
    svc.mkdir(parents=True)
    (svc / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )

    # Transient failure on attempt 1 clears on attempt 2 -> must retry and succeed.
    attempts = 0
    transient_stderr = (
        f"error: Failed to download `{pkg_spec}`\n  Caused by: {transient_cause}\n"
    )

    def fake_transient(step, *, cwd, env, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return subprocess.CompletedProcess(
                step, 2, stdout="", stderr=transient_stderr
            )
        return subprocess.CompletedProcess(step, 0, stdout="ok", stderr="")

    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync", "--python", "python3.12"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-retry",
        run=fake_transient,
        build_step_network_retries=2,
        sleep=lambda _delay: None,
    )
    assert attempts == 2

    # Persistent egress refusal on python-named PyPI package stays build_failed (never runtime_unsupported).
    egress_attempts = 0
    egress_stderr = (
        f"error: Failed to download `{pkg_spec}`\n"
        "  Caused by: client error (Connect): connection refused (ECONNREFUSED)\n"
    )

    def fake_egress(step, *, cwd, env, **kwargs):
        nonlocal egress_attempts
        egress_attempts += 1
        return subprocess.CompletedProcess(step, 2, stdout="", stderr=egress_stderr)

    with pytest.raises(pr.ProcessRuntimeError) as exc_info:
        pr.build_process_tree(
            _source_process(build_commands=[["uv", "sync", "--python", "python3.12"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build-egress",
            run=fake_egress,
            build_step_network_retries=2,
            sleep=lambda _delay: None,
        )

    assert egress_attempts == 3
    assert exc_info.value.code == "build_failed"
    assert exc_info.value.domain is FailureDomain.ENVIRONMENT
    assert exc_info.value.reason is None


def test_python_version_unsupported_stops_validate_and_repair_immediately_or_asks_override(
    tmp_path: Path,
) -> None:
    policy = diagnostic_policy("python_version_unsupported")
    assert policy.domain is FailureDomain.AGENT
    assert policy.owner is RepairOwner.SOURCE
    assert policy.retryable is False

    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()

    py_reason = FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )
    exc = RuntimeValidationError(
        "runtime",
        "BundleAuthorError: generated_runtime_python_version_unsupported: 3.15",
        reason=py_reason,
    )
    diag = _fallback_diagnostic(exc, authoring=authoring)
    assert diag.code == "python_version_unsupported"
    assert diag.owner is RepairOwner.SOURCE

    # With InputPolicy enabled, RepairController asks for a shipped Python override before REJECT.
    ask_decision = RepairController(
        input_policy=InputPolicy.from_job(_job(input_requests_enabled=True))
    ).decide(
        CandidateObservation(
            candidate_hash="sha256:cand",
            phase=RepairPhase.RUNTIME,
            diagnostics=(diag,),
        ),
        error=exc,
        source=source,
    )
    assert ask_decision.action is RepairAction.ASK
    assert ask_decision.request is not None
    assert ask_decision.request.type is InputType.CHOOSE_BUILD_OVERRIDE
    assert ask_decision.request.subject == "python_version"
    assert ask_decision.request.options == tuple(sorted(_NATIVE_PYTHONS))

    # Without InputPolicy, validate_and_repair stops on attempt 1 with 0 repair loops and no REPAIR_EXHAUSTED.
    validate_calls = 0
    repair_calls = 0

    async def _validate(*_args: Any) -> Any:
        nonlocal validate_calls
        validate_calls += 1
        raise RuntimeValidationError(
            "runtime",
            "BundleAuthorError: generated_runtime_python_version_unsupported: 3.15",
            reason=py_reason,
        )

    async def _forbid_repair(*_args: Any) -> int:
        nonlocal repair_calls
        repair_calls += 1
        return 0

    controller = RepairController()
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validate_and_repair(
                _job(input_requests_enabled=False),
                source,
                authoring,
                validate=_validate,
                repair=_forbid_repair,
                controller=controller,
            )
        )

    assert validate_calls == 1
    assert repair_calls == 0
    assert [d.action for d in controller.history.decisions] == [RepairAction.REJECT]
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
