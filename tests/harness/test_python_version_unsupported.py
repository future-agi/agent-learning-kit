"""Regression tests for unprovisioned Python minor refusal, uv download guard, and zero-loop rejection."""

from __future__ import annotations

import asyncio
import os
import pwd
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
from fi.alk.harness.bundle_author_v2 import (
    BundleAuthorError,
    _docker_python,
    _plan_python,
)
from fi.alk.harness.bundle_v2 import SourceProcess
from fi.alk.harness.compose_discovery import has_compose_file
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.failure_reasons import (
    FailureReason,
    ReasonCode,
    classify_python_version,
    specifier_admits_minor,
)
from fi.alk.harness.generated_runtime import (
    _NATIVE_PYTHONS,
    GeneratedRuntimeError,
    _minor_in_specifier,
    _native_python_minor,
    _pyproject_admits_native_python,
    _python_language_version,
    _source_has_python_escape_hatch,
    is_hosted_sandbox_execution,
    repo_admits_shipped_python,
)
from fi.alk.harness.install_ladder import _allowed_next_pythons
from fi.alk.harness.input_requests import InputPolicy, InputType
from fi.alk.harness.job import FailureDomain, HarnessJob
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)


_HOSTED_ENV_KEYS = (
    "ALK_HOSTED_EXECUTION",
    "ALK_RUNTIME_CONFIGURATION_NAMES",
    "ALK_HOSTED_TEMPLATE_NAME",
    "UV_PYTHON_DOWNLOADS",
)


def _set_local_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _HOSTED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _set_hosted_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_local_env(monkeypatch)
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: str, requires: str
) -> None:
    _set_hosted_env(monkeypatch)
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared: str,
    requires: str,
    uv_environments: list[str],
) -> None:
    _set_hosted_env(monkeypatch)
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
    monkeypatch: pytest.MonkeyPatch,
    runtime_version: str,
    dot_python_version: str | None,
    requires: str,
    uv_environments: list[str] | None,
) -> None:
    _set_hosted_env(monkeypatch)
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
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


def test_build_process_tree_uv_python_downloads_hosted_only_and_respects_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    seen_envs: list[dict[str, str]] = []

    def fake_run(step, *, cwd, env, **kwargs):
        seen_envs.append(dict(env))
        return subprocess.CompletedProcess(step, 0, stdout="", stderr="")

    for key in (
        "ALK_HOSTED_EXECUTION",
        "ALK_RUNTIME_CONFIGURATION_NAMES",
        "ALK_HOSTED_TEMPLATE_NAME",
        "UV_PYTHON_DOWNLOADS",
    ):
        monkeypatch.delenv(key, raising=False)

    # Local run with no override leaves UV_PYTHON_DOWNLOADS unset so local uv can download Python.
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-local",
        run=fake_run,
    )
    assert "UV_PYTHON_DOWNLOADS" not in seen_envs[-1]

    # Local run drops ambient UV_PYTHON_DOWNLOADS (matching dev) so a shell's
    # "never" or "manual" does not block local uv from downloading Python,
    # while still honoring an explicit process build_environment entry.
    for ambient_value in ("never", "manual", "automatic"):
        monkeypatch.setenv("UV_PYTHON_DOWNLOADS", ambient_value)
        pr.build_process_tree(
            _source_process(build_commands=[["uv", "sync"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / f"build-local-env-{ambient_value}",
            run=fake_run,
        )
        assert "UV_PYTHON_DOWNLOADS" not in seen_envs[-1]
    pr.build_process_tree(
        _source_process(
            build_commands=[["uv", "sync"]],
            build_environment={"UV_PYTHON_DOWNLOADS": "manual"},
        ),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-local-proc-override",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "manual"
    monkeypatch.delenv("UV_PYTHON_DOWNLOADS", raising=False)

    # Hosted sandbox via ALK_HOSTED_EXECUTION=1 defaults to UV_PYTHON_DOWNLOADS=never.
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-flag",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "never"

    # Hosted sandbox still honors an explicit host UV_PYTHON_DOWNLOADS value.
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "automatic")
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-host-override",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "automatic"

    # Process build_environment takes precedence over both ambient env and hosted default.
    pr.build_process_tree(
        _source_process(
            build_commands=[["uv", "sync"]],
            build_environment={"UV_PYTHON_DOWNLOADS": "manual"},
        ),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-proc-override",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "manual"
    monkeypatch.delenv("UV_PYTHON_DOWNLOADS", raising=False)
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)

    # ALK_HOSTED_TEMPLATE_NAME alone is NOT a hosted platform signal and must not set never.
    monkeypatch.setenv("ALK_HOSTED_TEMPLATE_NAME", "alk-hosted")
    assert is_hosted_sandbox_execution() is False
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-template",
        run=fake_run,
    )
    assert "UV_PYTHON_DOWNLOADS" not in seen_envs[-1]
    monkeypatch.delenv("ALK_HOSTED_TEMPLATE_NAME", raising=False)

    # Controller sandbox marker (ALK_RUNTIME_CONFIGURATION_NAMES) defaults to never,
    # unless ALK_HOSTED_EXECUTION=0 explicitly selects local parity.
    monkeypatch.setenv("ALK_RUNTIME_CONFIGURATION_NAMES", "")
    assert is_hosted_sandbox_execution() is True
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-controller",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "never"

    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "0")
    assert is_hosted_sandbox_execution() is False
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-local-parity-override",
        run=fake_run,
    )
    assert "UV_PYTHON_DOWNLOADS" not in seen_envs[-1]
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_RUNTIME_CONFIGURATION_NAMES", raising=False)

    # require_declared_user=True (per-user hosted isolation) defaults to never.
    current_pw = pwd.getpwuid(os.getuid())
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-per-user",
        run=fake_run,
        user_resolver=lambda _name: current_pw,
        require_declared_user=True,
        chown=lambda *_args, **_kwargs: None,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "never"


def test_blocked_python_build_standalone_download_classifies_as_unsupported_without_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requires: str, stderr: str
) -> None:
    _set_hosted_env(monkeypatch)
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
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pkg_spec: str,
    transient_cause: str,
) -> None:
    _set_hosted_env(monkeypatch)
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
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
        "opaque validation failure without marker text",
        reason=py_reason,
        origin_error_type="GeneratedRuntimeError",
        origin_stage="plan",
    )
    diag = _fallback_diagnostic(exc, authoring=authoring)
    assert diag.code == "python_version_unsupported"
    assert diag.owner is RepairOwner.SOURCE

    # Structured build/runtime_unsupported origin also maps to python_version_unsupported
    # regardless of message wording.
    build_exc = RuntimeValidationError(
        "runtime",
        "opaque build error without marker text",
        reason=py_reason,
        origin_error_type="ProcessRuntimeError",
        origin_stage="build",
        origin_code="runtime_unsupported",
    )
    assert _fallback_diagnostic(build_exc, authoring=authoring).code == "python_version_unsupported"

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
            origin_error_type="GeneratedRuntimeError",
            origin_stage="plan",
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


def test_ordinary_pip_ignored_versions_failure_stays_repairable_and_preserves_ask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (source / "requirements.txt").write_text("numlike==0.58.1\n", encoding="utf-8")

    pip_stderr = (
        "ERROR: Ignored the following versions that require a different python version: "
        "0.52.0 Requires-Python >=3.6,<3.9; 0.55.2 Requires-Python >=3.7,<3.11; "
        "0.58.1 Requires-Python >=3.8,<3.12\n"
        "ERROR: Could not find a version that satisfies the requirement numlike==0.58.1\n"
        "ERROR: No matching distribution found for numlike==0.58.1\n"
    )

    with pytest.raises(pr.ProcessRuntimeError) as build_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[[".venv/bin/python", "-m", "pip", "install", "-r", "requirements.txt"]],
            ),
            source_root=source,
            build_root=tmp_path / "build",
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step, 1, stdout="", stderr=pip_stderr
            ),
        )

    assert build_exc.value.code == "build_failed"
    val_exc = RuntimeValidationError(
        "runtime",
        f"ProcessRuntimeError: {build_exc.value}",
        reason=build_exc.value.reason,
        origin_error_type="ProcessRuntimeError",
        origin_stage=build_exc.value.stage,
        origin_code=build_exc.value.code,
    )
    diag = _fallback_diagnostic(val_exc, authoring=authoring)
    assert diag.code == "generated_runtime_plan_invalid"
    assert diag.owner is RepairOwner.AUTHORING

    # Even without explicit origin metadata (for example direct reason-only wrapping),
    # a raw build_failed pip failure must stay authoring-repairable.
    reason_only_val = RuntimeValidationError(
        "runtime",
        f"ProcessRuntimeError: {build_exc.value}",
        reason=build_exc.value.reason,
    )
    assert _fallback_diagnostic(reason_only_val, authoring=authoring).code == "generated_runtime_plan_invalid"

    # With input requests enabled, RepairController still preserves ASK as before.
    ask_decision = RepairController(
        input_policy=InputPolicy.from_job(_job(input_requests_enabled=True))
    ).decide(
        CandidateObservation(
            candidate_hash="sha256:pip-fail",
            phase=RepairPhase.RUNTIME,
            diagnostics=(diag,),
        ),
        error=val_exc,
        source=source,
    )
    assert ask_decision.action is RepairAction.ASK

    # Without input requests, validate_and_repair patches the plan instead of rejecting at 0 repairs.
    repaired = False
    validate_calls = 0
    repair_calls = 0

    async def _validate(*_args: Any) -> Any:
        nonlocal validate_calls
        validate_calls += 1
        if not repaired:
            raise val_exc
        return 1

    async def _repair(*_args: Any) -> int:
        nonlocal repaired, repair_calls
        repair_calls += 1
        repaired = True
        (authoring / "contract.json").write_text(
            '{"runtime":{"version":"3.11"}}\n', encoding="utf-8"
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


def test_monorepo_with_other_compatible_package_stays_repairable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    # Plan-time: legacy/ pins ==3.10.* + .python-version 3.10, while agent/ admits >=3.12.
    source = tmp_path / "monorepo"
    (source / "legacy").mkdir(parents=True)
    (source / "agent").mkdir(parents=True)
    (source / "legacy" / "agent.py").write_text("print('old')\n", encoding="utf-8")
    (source / "legacy" / "pyproject.toml").write_text(
        '[project]\nname = "legacy"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )
    (source / "legacy" / ".python-version").write_text("3.10\n", encoding="utf-8")
    (source / "agent" / "agent.py").write_text("print('new')\n", encoding="utf-8")
    (source / "agent" / "pyproject.toml").write_text(
        '[project]\nname = "agent"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )

    with pytest.raises(
        BundleAuthorError, match="generated_runtime_python_version_unsupported"
    ) as plan_exc:
        _plan_python(
            source,
            name="agent",
            root=source / "legacy",
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert plan_exc.value.reason is None
    plan_val = RuntimeValidationError(
        "runtime", f"BundleAuthorError: {plan_exc.value}", reason=plan_exc.value.reason
    )
    assert _fallback_diagnostic(plan_val).code == "generated_runtime_plan_invalid"
    assert _classify_validation_reason(plan_val, source=source) is None

    # Build-time: root pins ==3.10.*, agent/ admits >=3.12 (or requirements.txt).
    root_mono = tmp_path / "root_mono"
    (root_mono / "agent").mkdir(parents=True)
    (root_mono / "pyproject.toml").write_text(
        '[project]\nname = "root"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )
    (root_mono / "agent" / "requirements.txt").write_text("httpx\n", encoding="utf-8")

    with pytest.raises(pr.ProcessRuntimeError) as build_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["uv", "sync", "--python", "python3.10"]],
            ),
            source_root=root_mono,
            build_root=tmp_path / "build-mono",
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step,
                2,
                stdout="",
                stderr="error: No interpreter found for Python 3.10 in managed installations or search path\n",
            ),
        )
    assert build_exc.value.code == "runtime_unsupported"
    assert build_exc.value.reason is None

    # Negative controls: another unshipped-only package or an ignored dir (.venv / node_modules)
    # must NOT keep a genuinely unsupported repository repairable.
    unshipped_only = tmp_path / "all_unshipped"
    (unshipped_only / "legacy").mkdir(parents=True)
    (unshipped_only / "old").mkdir(parents=True)
    (unshipped_only / ".venv").mkdir(parents=True)
    (unshipped_only / "node_modules" / "pkg").mkdir(parents=True)
    (unshipped_only / "legacy" / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (unshipped_only / "legacy" / "pyproject.toml").write_text(
        '[project]\nname = "legacy"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )
    (unshipped_only / "legacy" / ".python-version").write_text("3.10\n", encoding="utf-8")
    (unshipped_only / "old" / "pyproject.toml").write_text(
        '[project]\nname = "old"\nversion = "0.1.0"\nrequires-python = "==3.9.*"\n',
        encoding="utf-8",
    )
    (unshipped_only / ".venv" / "pyproject.toml").write_text(
        '[project]\nname = "venv-pkg"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    (unshipped_only / "node_modules" / "pkg" / "pyproject.toml").write_text(
        '[project]\nname = "nm-pkg"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    with pytest.raises(BundleAuthorError) as refuse_exc:
        _plan_python(
            unshipped_only,
            name="agent",
            root=unshipped_only / "legacy",
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert refuse_exc.value.reason is not None
    assert refuse_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED


@pytest.mark.parametrize(
    "compose_relpath",
    ["docker-compose.yml", "deploy/compose.yaml"],
    ids=["root_compose", "nested_deploy_compose"],
)
def test_compose_repo_with_unshipped_python_stays_repairable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compose_relpath: str
) -> None:
    _set_hosted_env(monkeypatch)
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )
    (source / ".python-version").write_text("3.10\n", encoding="utf-8")
    (source / "Dockerfile").write_text("FROM python:3.10-slim\n", encoding="utf-8")
    compose_path = source / compose_relpath
    compose_path.parent.mkdir(parents=True, exist_ok=True)
    compose_path.write_text(
        "services:\n  agent:\n    build: .\n    ports: ['8000:8000']\n",
        encoding="utf-8",
    )

    with pytest.raises(BundleAuthorError) as plan_exc:
        _plan_python(
            source,
            name="agent",
            root=source,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert plan_exc.value.reason is None

    with pytest.raises(pr.ProcessRuntimeError) as build_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["uv", "sync", "--python", "python3.10"]],
            ),
            source_root=source,
            build_root=tmp_path / "build",
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step,
                2,
                stdout="",
                stderr="error: No interpreter found for Python 3.10 in managed installations or search path\n",
            ),
        )
    assert build_exc.value.code == "runtime_unsupported"
    assert build_exc.value.reason is None


def test_dockerfile_only_or_non_compose_yaml_does_not_bypass_unshipped_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )
    (source / ".python-version").write_text("3.10\n", encoding="utf-8")
    (source / "Dockerfile").write_text("FROM python:3.10-slim\n", encoding="utf-8")
    (source / "docker-compose.example.yml").write_text(
        "# template without services mapping\nversion: '3.9'\n", encoding="utf-8"
    )

    with pytest.raises(BundleAuthorError) as plan_exc:
        _plan_python(
            source,
            name="agent",
            root=source,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert plan_exc.value.reason is not None
    assert plan_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED


def test_exact_patch_pin_in_requires_python_admits_shipped_minor_and_rejects_unshipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    from packaging.specifiers import SpecifierSet

    for shipped_spec, expected_minor, expect_generic_classifier_none in (
        ("==3.12.3", "3.12", False),
        ("==3.11.9", "3.11", False),
        ("==3.13.1", "3.13", False),
        ("==3.14.0", "3.14", True),
        ("===3.12.3", "3.12", False),
        (">=3.11,==3.12.3", "3.12", False),
        (">=3.12.1,<3.12.9", "3.12", False),
    ):
        assert specifier_admits_minor(expected_minor, SpecifierSet(shipped_spec)) is True
        assert (
            _pyproject_admits_native_python(
                {"project": {"requires-python": shipped_spec}}
            )
            is True
        )
        classified = classify_python_version(shipped_spec)
        if expect_generic_classifier_none:
            assert classified is None
        else:
            assert classified is not None
            assert classified.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

    for unshipped_spec in (
        "==3.10.12",
        "==3.15.1",
        "===3.10.12",
        ">=3.13,==3.12.3",
        "==3.12.3,!=3.12.3",
        ">3.12.3,<3.12.4",
    ):
        assert (
            _pyproject_admits_native_python(
                {"project": {"requires-python": unshipped_spec}}
            )
            is False
        )
        unshipped_reason = classify_python_version(unshipped_spec)
        assert unshipped_reason is not None
        assert unshipped_reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

    # ==3.12.3 with stale .python-version 3.10 or unrelated build error stays repairable on hosted.
    shipped_dir = tmp_path / "shipped_patch"
    shipped_dir.mkdir()
    (shipped_dir / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (shipped_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.12.3"\n',
        encoding="utf-8",
    )
    (shipped_dir / ".python-version").write_text("3.10\n", encoding="utf-8")

    with pytest.raises(BundleAuthorError) as stale_exc:
        _plan_python(
            shipped_dir,
            name="agent",
            root=shipped_dir,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert stale_exc.value.reason is None

    with pytest.raises(pr.ProcessRuntimeError) as extra_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["uv", "sync", "--python", "python3.12", "--extra", "legacyonly"]],
            ),
            source_root=shipped_dir,
            build_root=tmp_path / "build-extra",
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step,
                1,
                stdout="",
                stderr="error: Failed to build `psycopg2==2.9.9`\n  pg_config executable not found.\n",
            ),
        )
    assert extra_exc.value.code == "build_failed"
    extra_val = RuntimeValidationError(
        "runtime",
        f"ProcessRuntimeError: {extra_exc.value}",
        reason=extra_exc.value.reason,
        origin_error_type="ProcessRuntimeError",
        origin_stage=extra_exc.value.stage,
        origin_code=extra_exc.value.code,
    )
    extra_diag = _fallback_diagnostic(extra_val)
    assert extra_diag.code == "generated_runtime_plan_invalid"
    assert extra_diag.owner is RepairOwner.AUTHORING

    # ==3.10.12 with .python-version 3.10 still refuses immediately as source-owned.
    unshipped_dir = tmp_path / "unshipped_patch"
    unshipped_dir.mkdir()
    (unshipped_dir / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (unshipped_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.12"\n',
        encoding="utf-8",
    )
    (unshipped_dir / ".python-version").write_text("3.10\n", encoding="utf-8")

    with pytest.raises(BundleAuthorError) as unshipped_exc:
        _plan_python(
            unshipped_dir,
            name="agent",
            root=unshipped_dir,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert unshipped_exc.value.reason is not None
    assert unshipped_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED


@pytest.mark.parametrize(
    ("hosted", "requires", "pin", "expected_local_selector"),
    [
        (False, "==3.10.*", "3.10", "==3.10.*"),
        (False, ">=3.10,<3.11", "3.10", "<3.11,==3.10.*,>=3.10"),
        (False, "==3.15.*", "3.15", "==3.15.*"),
        (True, "==3.10.*", "3.10", None),
        (True, ">=3.10,<3.11", "3.10", None),
        (True, "==3.15.*", "3.15", None),
    ],
    ids=[
        "local_eq_310",
        "local_range_310",
        "local_eq_315",
        "hosted_eq_310",
        "hosted_range_310",
        "hosted_eq_315",
    ],
)
def test_local_lane_matches_dev_while_hosted_lane_refuses_across_plan_build_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hosted: bool,
    requires: str,
    pin: str,
    expected_local_selector: str | None,
) -> None:
    if hosted:
        _set_hosted_env(monkeypatch)
    else:
        _set_local_env(monkeypatch)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "{requires}"\n',
        encoding="utf-8",
    )
    (repo / ".python-version").write_text(f"{pin}\n", encoding="utf-8")

    pbs_stderr = (
        f"error: Failed to download https://github.com/astral-sh/python-build-standalone/"
        f"releases/download/20260401/cpython-{pin}.3+20260401-x86_64-unknown-linux-gnu.tar.gz\n"
        "  Caused by: client error (Connect): connection refused (ECONNREFUSED)\n"
    )

    if not hosted:
        # Plan layer: matches dev by emitting the requested --python selector for local uv.
        process = _plan_python(
            repo,
            name="agent",
            root=repo,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
        build_cmd = process.build_commands[0]
        assert build_cmd[build_cmd.index("--python") + 1] == expected_local_selector

        # Build layer: local leaves UV_PYTHON_DOWNLOADS unset and retries transient download errors.
        seen_envs: list[dict[str, str]] = []
        attempts = 0

        def fake_local_run(step, *, cwd, env, **kwargs):
            nonlocal attempts
            attempts += 1
            seen_envs.append(dict(env))
            return subprocess.CompletedProcess(step, 2, stdout="", stderr=pbs_stderr)

        with pytest.raises(pr.ProcessRuntimeError) as build_exc:
            pr.build_process_tree(
                _source_process(
                    working_directory=".",
                    build_commands=[["uv", "sync", "--python", expected_local_selector]],
                ),
                source_root=repo,
                build_root=tmp_path / "build-local",
                run=fake_local_run,
                build_step_network_retries=2,
                sleep=lambda _delay: None,
            )
        assert "UV_PYTHON_DOWNLOADS" not in seen_envs[0]
        assert attempts == 3
        assert build_exc.value.code == "build_failed"
        assert build_exc.value.reason is None

        # Validation layer: local keeps generated_runtime_plan_invalid identical to dev.
        val_exc = RuntimeValidationError(
            "runtime",
            "BundleAuthorError: generated_runtime_python_version_unsupported: 3.10",
            reason=FailureReason(
                code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                owner=RepairOwner.SOURCE,
                evaluated_python_refusal=True,
            ),
            origin_error_type="GeneratedRuntimeError",
            origin_stage="plan",
        )
        diag = _fallback_diagnostic(val_exc)
        assert diag.code == "generated_runtime_plan_invalid"
        assert diag.owner is RepairOwner.AUTHORING
    else:
        # Plan layer: hosted refuses with source-owned PYTHON_VERSION_UNSUPPORTED.
        with pytest.raises(
            BundleAuthorError, match="generated_runtime_python_version_unsupported"
        ) as plan_exc:
            _plan_python(
                repo,
                name="agent",
                root=repo,
                entry="agent.py",
                control=True,
                needs_secrets=False,
            )
        assert plan_exc.value.reason is not None
        assert plan_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

        # Build layer: hosted defaults UV_PYTHON_DOWNLOADS=never and skips retries on blocked CPython.
        seen_envs = []
        attempts = 0

        def fake_hosted_run(step, *, cwd, env, **kwargs):
            nonlocal attempts
            attempts += 1
            seen_envs.append(dict(env))
            return subprocess.CompletedProcess(step, 2, stdout="", stderr=pbs_stderr)

        with pytest.raises(pr.ProcessRuntimeError) as build_exc:
            pr.build_process_tree(
                _source_process(
                    working_directory=".",
                    build_commands=[["uv", "sync", "--python", f"=={pin}.*"]],
                ),
                source_root=repo,
                build_root=tmp_path / "build-hosted",
                run=fake_hosted_run,
                build_step_network_retries=2,
                sleep=lambda _delay: None,
            )
        assert seen_envs[0]["UV_PYTHON_DOWNLOADS"] == "never"
        assert attempts == 1
        assert build_exc.value.code == "runtime_unsupported"
        assert build_exc.value.reason is not None
        assert build_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

        # Validation layer: hosted routes evaluated plan/build refusals to python_version_unsupported.
        val_exc = RuntimeValidationError(
            "runtime",
            f"BundleAuthorError: {plan_exc.value}",
            reason=plan_exc.value.reason,
            origin_error_type="GeneratedRuntimeError",
            origin_stage="plan",
        )
        diag = _fallback_diagnostic(val_exc)
        assert diag.code == "python_version_unsupported"
        assert diag.owner is RepairOwner.SOURCE


@pytest.mark.parametrize(
    ("files", "workdir", "expected_admits", "expect_refusal"),
    [
        (
            {
                "agent.py": "print(1)\n",
                "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
                ".python-version": "3.15\n",
            },
            ".",
            False,
            True,
        ),
        (
            {
                "agent.py": "print(1)\n",
                "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
                ".python-version": "3.15\n",
                "docs/requirements.txt": "sphinx\n",
                "tools/pyproject.toml": "[tool.ruff]\nline-length = 100\n",
            },
            ".",
            False,
            True,
        ),
        (
            {
                "agent.py": "print(1)\n",
                "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
                ".python-version": "3.10\n",
            },
            ".",
            True,
            False,
        ),
        (
            {
                "legacy/agent.py": "print(1)\n",
                "legacy/pyproject.toml": '[project]\nname = "legacy"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
                "legacy/.python-version": "3.10\n",
                "agent/agent.py": "print(1)\n",
                "agent/pyproject.toml": '[project]\nname = "agent"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n',
            },
            "legacy",
            True,
            False,
        ),
        (
            {
                "agent.py": "print(1)\n",
                "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
                ".python-version": "3.10\n",
                "deploy/compose.yaml": "services:\n  agent:\n    build: ..\n",
            },
            ".",
            True,
            False,
        ),
    ],
    ids=[
        "unshipped_only",
        "unshipped_with_docs_and_lint_config",
        "compatible_with_stale_pin",
        "monorepo_sibling_escape_hatch",
        "compose_escape_hatch",
    ],
)
def test_plan_and_build_agree_via_repo_admits_shipped_python_on_same_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    workdir: str,
    expected_admits: bool,
    expect_refusal: bool,
) -> None:
    _set_hosted_env(monkeypatch)
    repo = tmp_path / "repo"
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    component = repo if workdir == "." else repo / workdir
    assert repo_admits_shipped_python(repo, workdir) is expected_admits
    assert repo_admits_shipped_python(repo, component) is expected_admits

    with pytest.raises(BundleAuthorError) as plan_exc:
        _plan_python(
            repo,
            name="agent",
            root=component,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )

    with pytest.raises(pr.ProcessRuntimeError) as build_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=workdir,
                build_commands=[["uv", "sync", "--python", "3.10"]],
            ),
            source_root=repo,
            build_root=tmp_path / "build",
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step,
                2,
                stdout="",
                stderr="error: No interpreter found for Python 3.10 in managed installations or search path\n",
            ),
        )

    assert build_exc.value.code == "runtime_unsupported"
    plan_code = plan_exc.value.reason.code if plan_exc.value.reason is not None else None
    build_code = build_exc.value.reason.code if build_exc.value.reason is not None else None
    assert plan_code is build_code
    if expect_refusal:
        assert plan_code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    else:
        assert plan_code is None


@pytest.mark.parametrize(
    ("extra_files", "expect_escape_hatch"),
    [
        ({"docs/requirements.txt": "sphinx\n"}, False),
        ({"examples/demo/requirements.txt": "httpx\n"}, False),
        ({"tests/fixtures/app/setup.py": "from setuptools import setup\n"}, False),
        ({"test/requirements.txt": "pytest\n"}, False),
        ({"fixtures/requirements.txt": "httpx\n"}, False),
        ({"tools/pyproject.toml": "[tool.ruff]\nline-length = 100\n"}, False),
        (
            {
                "config/pyproject.toml": (
                    "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"
                    "[tool.mypy]\nstrict = true\n"
                )
            },
            False,
        ),
        ({"agent/pyproject.toml": '[project]\nname = "agent"\nrequires-python = ">=3.12"\n'}, True),
        ({"backend/requirements.txt": "fastapi\n"}, True),
        ({"src/pyproject.toml": '[project]\nname = "app"\nrequires-python = ">=3.11"\n'}, True),
        ({"services/api/requirements.txt": "uvicorn\n"}, True),
        (
            {
                "agent/pyproject.toml": "[tool.ruff]\nline-length = 100\n",
                "agent/requirements.txt": "httpx\n",
            },
            True,
        ),
        ({"docker-compose.prod.yml": "services:\n  agent:\n    build: .\n"}, True),
    ],
    ids=[
        "docs_requirements",
        "examples_requirements",
        "tests_fixtures_setup",
        "test_requirements",
        "fixtures_requirements",
        "tool_only_ruff_pyproject",
        "tool_only_pytest_mypy_pyproject",
        "sibling_agent_pyproject",
        "sibling_backend_requirements",
        "sibling_src_pyproject",
        "sibling_services_api_requirements",
        "sibling_agent_requirements_with_ruff_pyproject",
        "variant_compose_prod_yml",
    ],
)
def test_docs_examples_tests_and_tool_only_manifests_do_not_bypass_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_files: dict[str, str],
    expect_escape_hatch: bool,
) -> None:
    _set_hosted_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )
    (repo / ".python-version").write_text("3.15\n", encoding="utf-8")
    for rel, content in extra_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    assert repo_admits_shipped_python(repo, repo) is expect_escape_hatch

    with pytest.raises(BundleAuthorError) as exc_info:
        _plan_python(
            repo,
            name="agent",
            root=repo,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    if expect_escape_hatch:
        assert exc_info.value.reason is None
    else:
        assert exc_info.value.reason is not None
        assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED


def test_minor_selection_keeps_dev_behavior_separate_from_patch_admissibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packaging.specifiers import SpecifierSet

    _set_hosted_env(monkeypatch)

    # Selection helper keeps exact dev behavior: !=3.12.0,<3.12.3 picks 3.11 (not 3.12),
    # and ==3.12.10 is NOT treated as matching 3.12 during interpreter selection.
    bounded = SpecifierSet("!=3.12.0,<3.12.3")
    assert _minor_in_specifier("3.12", bounded) is False
    assert _minor_in_specifier("3.11", bounded) is True
    assert _native_python_minor("3.10", bounded, lambda _v: True) == "3.11"

    bounded_repo = tmp_path / "bounded"
    bounded_repo.mkdir()
    (bounded_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "!=3.12.0,<3.12.3"\n',
        encoding="utf-8",
    )
    assert _docker_python(bounded_repo) == "python3.11"
    assert _allowed_next_pythons(bounded_repo, "3.12") == ["3.11"]

    patch_31210 = SpecifierSet("==3.12.10")
    assert _minor_in_specifier("3.12", patch_31210) is False
    assert _native_python_minor("3.10", patch_31210, lambda _v: True) == "3.10"

    # Hosted admissibility recognizes exact shipped-minor patch pins (e.g. ==3.12.3)
    # so hosted plan-time checks do not refuse them, while generic classify_python_version
    # preserves dev's .0 / .9999 check so ==3.12.10 still classifies and asks as on dev.
    patch_3123 = SpecifierSet("==3.12.3")
    assert _minor_in_specifier("3.12", patch_3123) is False
    assert specifier_admits_minor("3.12", patch_3123) is True
    shipped_patch_repo = tmp_path / "patch3123"
    shipped_patch_repo.mkdir()
    (shipped_patch_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.12.3"\n',
        encoding="utf-8",
    )
    assert repo_admits_shipped_python(shipped_patch_repo, shipped_patch_repo) is True
    reason_31210 = classify_python_version("==3.12.10")
    assert reason_31210 is not None
    assert reason_31210.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED


@pytest.mark.parametrize("hosted", [False, True], ids=["local", "hosted"])
def test_uninstalled_patch_pin_31210_preserves_python_version_unsupported_and_ask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hosted: bool,
) -> None:
    if hosted:
        _set_hosted_env(monkeypatch)
    else:
        _set_local_env(monkeypatch)
    repo = tmp_path / "patch31210"
    repo.mkdir()
    (repo / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.12.10"\n',
        encoding="utf-8",
    )
    if hosted:
        assert repo_admits_shipped_python(repo, repo) is True

    with pytest.raises(pr.ProcessRuntimeError) as build_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["uv", "sync", "--python", "python3.12"]],
            ),
            source_root=repo,
            build_root=tmp_path / ("build-hosted" if hosted else "build-local"),
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step,
                1,
                stdout="",
                stderr=(
                    "error: The requested interpreter resolved to Python 3.12.3, "
                    "which is incompatible with the project's Python requirement: `==3.12.10`\n"
                ),
            ),
        )
    assert build_exc.value.code == "build_failed"
    assert build_exc.value.reason is not None
    assert build_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

    val_exc = RuntimeValidationError(
        "runtime",
        f"ProcessRuntimeError: {build_exc.value}",
        reason=build_exc.value.reason,
        origin_error_type="ProcessRuntimeError",
        origin_stage=build_exc.value.stage,
        origin_code=build_exc.value.code,
    )
    diag = _fallback_diagnostic(val_exc)
    assert diag.code == "generated_runtime_plan_invalid"
    assert diag.owner is RepairOwner.AUTHORING
    decision = RepairController(
        input_policy=InputPolicy.from_job(_job(input_requests_enabled=True))
    ).decide(
        CandidateObservation(
            candidate_hash="sha256:patch31210",
            phase=RepairPhase.RUNTIME,
            diagnostics=(diag,),
        ),
        error=val_exc,
        source=repo,
    )
    assert decision.action is RepairAction.ASK
    assert decision.request is not None
    assert decision.request.subject == "python_version"


def test_uv_environments_evidence_line_is_hosted_only(tmp_path: Path) -> None:
    repo = tmp_path / "uv_env_only"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[tool.uv]\nenvironments = ["python_version == \'3.10\'"]\n',
        encoding="utf-8",
    )
    log = "Requires-Python: ==3.10.*\n"

    local_reason = pr._classify_build_step_failure(
        repo,
        ".",
        log,
        source_root=repo,
        hosted=False,
    )
    assert local_reason is not None
    assert local_reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert local_reason.evidence == ()

    hosted_reason = pr._classify_build_step_failure(
        repo,
        ".",
        log,
        missing_interpreter=True,
        source_root=repo,
        hosted=True,
    )
    assert hosted_reason is not None
    assert hosted_reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
    assert len(hosted_reason.evidence) == 1
    assert hosted_reason.evidence[0].source_path == "pyproject.toml"
    assert hosted_reason.evidence[0].line == 5


def test_structured_error_origin_classifies_without_message_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )

    py_reason = FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )

    # Chained GeneratedRuntimeError classifies by type without needing any message substring.
    try:
        try:
            raise GeneratedRuntimeError("opaque plan failure", reason=py_reason)
        except GeneratedRuntimeError as inner:
            raise RuntimeValidationError("runtime", "opaque outer message") from inner
    except RuntimeValidationError as chained_plan:
        assert _fallback_diagnostic(chained_plan).code == "python_version_unsupported"

    # Chained ProcessRuntimeError build/runtime_unsupported classifies by stage + code.
    try:
        try:
            raise pr.ProcessRuntimeError(
                "build",
                "runtime_unsupported",
                "opaque interpreter missing",
                reason=py_reason,
            )
        except pr.ProcessRuntimeError as inner:
            raise RuntimeValidationError("runtime", "opaque outer message") from inner
    except RuntimeValidationError as chained_build:
        assert _fallback_diagnostic(chained_build).code == "python_version_unsupported"

    # Chained ProcessRuntimeError build/build_failed stays repairable even if message text
    # mentions generated_runtime_python_version_unsupported or build/runtime_unsupported.
    try:
        try:
            raise pr.ProcessRuntimeError(
                "build",
                "build_failed",
                "generated_runtime_python_version_unsupported: build/runtime_unsupported",
                reason=py_reason,
            )
        except pr.ProcessRuntimeError as inner:
            raise RuntimeValidationError(
                "runtime",
                f"ProcessRuntimeError: {inner}",
                reason=inner.reason,
                origin_error_type="ProcessRuntimeError",
                origin_stage=inner.stage,
                origin_code=inner.code,
            ) from inner
    except RuntimeValidationError as build_failed_exc:
        diag = _fallback_diagnostic(build_failed_exc)
        assert diag.code == "generated_runtime_plan_invalid"
        assert diag.owner is RepairOwner.AUTHORING

    # Evaluated plan/build errors deliberately left with reason=None are not re-classified from logs.
    evaluated_none = RuntimeValidationError(
        "runtime",
        "error: No interpreter found for Python ==3.10.* in managed installations or search path",
        reason=None,
        origin_error_type="ProcessRuntimeError",
        origin_stage="build",
        origin_code="runtime_unsupported",
    )
    assert _classify_validation_reason(evaluated_none, source=repo) is None


def test_build_failed_preserves_python_version_reason_with_docs_or_compose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    for label, extra in (
        ("docs", {"docs/requirements.txt": "sphinx\n"}),
        ("compose", {"docker-compose.yml": "services:\n  agent:\n    build: .\n"}),
    ):
        repo = tmp_path / label
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
            encoding="utf-8",
        )
        for rel, content in extra.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        with pytest.raises(pr.ProcessRuntimeError) as exc_info:
            pr.build_process_tree(
                _source_process(
                    working_directory=".",
                    build_commands=[["uv", "sync", "--python", "python3.12"]],
                ),
                source_root=repo,
                build_root=tmp_path / f"build-{label}",
                run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                    step,
                    1,
                    stdout="",
                    stderr=(
                        "error: The requested interpreter resolved to Python 3.12.3, "
                        "which is incompatible with the project's Python requirement: `==3.10.*`\n"
                    ),
                ),
            )
        assert exc_info.value.code == "build_failed"
        assert exc_info.value.reason is not None
        assert exc_info.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
        # Because this is build/build_failed (not build/runtime_unsupported), it stays repairable.
        val_exc = RuntimeValidationError(
            "runtime",
            f"ProcessRuntimeError: {exc_info.value}",
            reason=exc_info.value.reason,
            origin_error_type="ProcessRuntimeError",
            origin_stage=exc_info.value.stage,
            origin_code=exc_info.value.code,
        )
        assert _fallback_diagnostic(val_exc).code == "generated_runtime_plan_invalid"


@pytest.mark.parametrize(
    ("extra_files", "expect_repairable"),
    [
        (
            {"deploy/stack.yml": "services:\n  agent:\n    build: ..\n"},
            True,
        ),
        (
            {"docker-stack.yml": "services:\n  agent:\n    build: .\n"},
            True,
        ),
        (
            {".docker/docker-compose.yml": "services:\n  agent:\n    build: ..\n"},
            True,
        ),
        (
            {".devcontainer/docker-compose.yml": "services:\n  agent:\n    build: ..\n"},
            True,
        ),
        (
            {".docker/stack.yml": "services:\n  agent:\n    build: ..\n"},
            True,
        ),
        (
            {"compose.dev.yml": "services:\n  agent:\n    build: .\n"},
            True,
        ),
        (
            {
                ".github/workflows/ci.yml": (
                    "name: CI\n"
                    "on: [push]\n"
                    "jobs:\n"
                    "  test:\n"
                    "    runs-on: ubuntu-latest\n"
                    "    services:\n"
                    "      postgres:\n"
                    "        image: postgres:16\n"
                    "    steps:\n"
                    "      - run: echo ok\n"
                )
            },
            False,
        ),
        (
            {"deploy/config.yml": "app:\n  port: 8080\n  workers: 2\n"},
            False,
        ),
        (
            {"deploy/list-services.yml": "services:\n  - agent\n  - db\n"},
            False,
        ),
        (
            {"deploy/broken.yml": "services: [unclosed\n"},
            False,
        ),
    ],
    ids=[
        "deploy_stack_yml",
        "docker_stack_yml",
        "dot_docker_compose_yml",
        "dot_devcontainer_compose_yml",
        "dot_docker_stack_yml",
        "compose_dev_yml",
        "github_workflow_without_top_level_services",
        "deploy_config_without_services",
        "yaml_with_non_mapping_services",
        "malformed_yaml",
    ],
)
def test_hosted_compose_content_and_hidden_dir_detection_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_files: dict[str, str],
    expect_repairable: bool,
) -> None:
    _set_hosted_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )
    (repo / ".python-version").write_text("3.15\n", encoding="utf-8")
    for rel, content in extra_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    assert has_compose_file(repo) is expect_repairable
    assert repo_admits_shipped_python(repo, repo) is expect_repairable

    with pytest.raises(BundleAuthorError) as plan_exc:
        _plan_python(
            repo,
            name="agent",
            root=repo,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )

    with pytest.raises(pr.ProcessRuntimeError) as build_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["uv", "sync", "--python", "==3.15.*"]],
            ),
            source_root=repo,
            build_root=tmp_path / "build",
            run=lambda step, *, cwd, env, **k: subprocess.CompletedProcess(
                step,
                2,
                stdout="",
                stderr=(
                    "error: No interpreter found for Python ==3.15.* "
                    "in managed installations or search path\n"
                ),
            ),
        )

    assert build_exc.value.code == "runtime_unsupported"
    plan_val = RuntimeValidationError(
        "runtime",
        f"BundleAuthorError: {plan_exc.value}",
        reason=plan_exc.value.reason,
        origin_error_type="GeneratedRuntimeError",
        origin_stage="plan",
    )
    build_val = RuntimeValidationError(
        "runtime",
        f"ProcessRuntimeError: {build_exc.value}",
        reason=build_exc.value.reason,
        origin_error_type="ProcessRuntimeError",
        origin_stage=build_exc.value.stage,
        origin_code=build_exc.value.code,
    )
    if expect_repairable:
        assert plan_exc.value.reason is None
        assert build_exc.value.reason is None
        assert _fallback_diagnostic(plan_val).owner is RepairOwner.AUTHORING
        assert _fallback_diagnostic(build_val).owner is RepairOwner.AUTHORING
    else:
        assert plan_exc.value.reason is not None
        assert plan_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
        assert build_exc.value.reason is not None
        assert build_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
        assert _fallback_diagnostic(plan_val).owner is RepairOwner.SOURCE
        assert _fallback_diagnostic(build_val).owner is RepairOwner.SOURCE


def test_hosted_truncated_escape_hatch_walk_fails_open_as_repairable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_hosted_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )
    (repo / ".python-version").write_text("3.15\n", encoding="utf-8")
    for idx in range(4):
        (repo / f"dir_{idx}").mkdir()

    # Exact budget (5 dirs: root + dir_0..dir_3) does not truncate and refuses.
    assert has_compose_file(repo, max_dirs=5) is False
    assert _source_has_python_escape_hatch(repo, repo, max_dirs=5) is False

    # Exceeding max_dirs in Compose walk fails open as repairable.
    assert has_compose_file(repo, max_dirs=3) is True
    assert _source_has_python_escape_hatch(repo, repo, max_dirs=3) is True

    # Exceeding cumulative YAML byte budget fails open as repairable.
    (repo / "dir_0" / "a.yml").write_text("key: " + ("x" * 128) + "\n", encoding="utf-8")
    (repo / "dir_1" / "b.yml").write_text("key: " + ("y" * 128) + "\n", encoding="utf-8")
    assert has_compose_file(repo, max_dirs=10, max_yaml_bytes=100) is True

    # Exceeding max_dirs in the Python-package walk itself also fails open as repairable.
    from fi.alk.harness import generated_runtime as gr

    monkeypatch.setattr(gr, "has_compose_file", lambda *_a, **_kw: False)
    assert _source_has_python_escape_hatch(repo, repo, max_dirs=5) is False
    assert _source_has_python_escape_hatch(repo, repo, max_dirs=3) is True

    # With COMPOSE_WALK_MAX_DIRS (4096), a 600-dir hosted 3.15-only repo is refused early
    # instead of truncating at the old 500-dir limit.
    monkeypatch.undo()
    _set_hosted_env(monkeypatch)
    repo_600 = tmp_path / "repo_600"
    repo_600.mkdir()
    (repo_600 / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (repo_600 / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )
    (repo_600 / ".python-version").write_text("3.15\n", encoding="utf-8")
    for idx in range(600):
        (repo_600 / f"sub_{idx:03d}").mkdir()

    assert _source_has_python_escape_hatch(repo_600, repo_600, max_dirs=500) is True
    assert _source_has_python_escape_hatch(repo_600, repo_600) is False
    assert repo_admits_shipped_python(repo_600, repo_600) is False
    with pytest.raises(BundleAuthorError) as refused_exc:
        _plan_python(
            repo_600,
            name="agent",
            root=repo_600,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert refused_exc.value.reason is not None
    assert refused_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED

    # End-to-end hosted plan stays repairable when the configured walk budget is exceeded.
    monkeypatch.setattr(gr, "COMPOSE_WALK_MAX_DIRS", 5)
    truncated_repo = tmp_path / "truncated"
    truncated_repo.mkdir()
    (truncated_repo / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (truncated_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )
    (truncated_repo / ".python-version").write_text("3.15\n", encoding="utf-8")
    for idx in range(10):
        (truncated_repo / f"sub_{idx:02d}").mkdir()

    assert repo_admits_shipped_python(truncated_repo, truncated_repo) is True
    with pytest.raises(BundleAuthorError) as plan_exc:
        _plan_python(
            truncated_repo,
            name="agent",
            root=truncated_repo,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    assert plan_exc.value.reason is None


@pytest.mark.parametrize(
    ("poetry_python", "expected_admits"),
    [
        ("^3.15", False),
        (">=3.15", False),
        ("~3.10", False),
        ("~3.10.4", False),
        ("^3.10,<3.11", False),
        ("3.15.*", False),
        ("3.15", False),
        ("^3.12", True),
        ("^3.10", True),
        ("~3.12", True),
        (">=3.11,<3.14", True),
        ("3.12.*", True),
        ("3.12", True),
        ("*", None),
        ("^3.10 || ^3.12", None),
        ({"version": "^3.15"}, None),
    ],
)
def test_poetry_python_constraint_admissibility_matrix(
    poetry_python: object,
    expected_admits: bool | None,
) -> None:
    doc = {"tool": {"poetry": {"name": "sib", "dependencies": {"python": poetry_python}}}}
    assert _pyproject_admits_native_python(doc) is expected_admits


@pytest.mark.parametrize(
    ("sibling_python", "expect_repairable"),
    [
        ("^3.15", False),
        ("~3.10", False),
        ("^3.12", True),
        (">=3.11,<3.14", True),
        ("^3.10 || ^3.15", True),
    ],
)
def test_hosted_poetry_sibling_escape_hatch_respects_poetry_python_constraint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sibling_python: str,
    expect_repairable: bool,
) -> None:
    _set_hosted_env(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "agent.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.15.*"\n',
        encoding="utf-8",
    )
    (repo / ".python-version").write_text("3.15\n", encoding="utf-8")

    sibling = repo / "worker"
    sibling.mkdir()
    (sibling / "pyproject.toml").write_text(
        '[tool.poetry]\nname = "worker"\nversion = "0.1.0"\n'
        f'[tool.poetry.dependencies]\npython = "{sibling_python}"\n',
        encoding="utf-8",
    )
    (sibling / "poetry.lock").write_text("# lock\n", encoding="utf-8")

    assert repo_admits_shipped_python(repo, repo) is expect_repairable
    with pytest.raises(BundleAuthorError) as plan_exc:
        _plan_python(
            repo,
            name="agent",
            root=repo,
            entry="agent.py",
            control=True,
            needs_secrets=False,
        )
    if expect_repairable:
        assert plan_exc.value.reason is None
    else:
        assert plan_exc.value.reason is not None
        assert plan_exc.value.reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
