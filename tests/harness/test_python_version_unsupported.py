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
from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _plan_python
from fi.alk.harness.bundle_v2 import SourceProcess
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.failure_reasons import (
    FailureReason,
    ReasonCode,
    classify_python_version,
)
from fi.alk.harness.generated_runtime import (
    _NATIVE_PYTHONS,
    GeneratedRuntimeError,
    _minor_in_specifier,
    _pyproject_admits_native_python,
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

    # Local run honors an explicit host UV_PYTHON_DOWNLOADS value.
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "automatic")
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-local-env",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "automatic"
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

    # Hosted image marker (ALK_HOSTED_TEMPLATE_NAME) also defaults to never, unless ALK_HOSTED_EXECUTION=0.
    monkeypatch.setenv("ALK_HOSTED_TEMPLATE_NAME", "alk-hosted")
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-hosted-template",
        run=fake_run,
    )
    assert seen_envs[-1]["UV_PYTHON_DOWNLOADS"] == "never"

    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "0")
    pr.build_process_tree(
        _source_process(build_commands=[["uv", "sync"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build-local-parity-override",
        run=fake_run,
    )
    assert "UV_PYTHON_DOWNLOADS" not in seen_envs[-1]
    monkeypatch.delenv("ALK_HOSTED_EXECUTION", raising=False)
    monkeypatch.delenv("ALK_HOSTED_TEMPLATE_NAME", raising=False)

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


def test_ordinary_pip_ignored_versions_failure_stays_repairable_and_preserves_ask(
    tmp_path: Path,
) -> None:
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
    )
    diag = _fallback_diagnostic(val_exc, authoring=authoring)
    assert diag.code == "generated_runtime_plan_invalid"
    assert diag.owner is RepairOwner.AUTHORING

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
) -> None:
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
    tmp_path: Path, compose_relpath: str
) -> None:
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


def test_dockerfile_only_or_example_compose_does_not_bypass_unshipped_refusal(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text("print('hi')\n", encoding="utf-8")
    (source / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = "==3.10.*"\n',
        encoding="utf-8",
    )
    (source / ".python-version").write_text("3.10\n", encoding="utf-8")
    (source / "Dockerfile").write_text("FROM python:3.10-slim\n", encoding="utf-8")
    (source / "docker-compose.example.yml").write_text("services: {}\n", encoding="utf-8")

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
) -> None:
    from packaging.specifiers import SpecifierSet

    for shipped_spec, expected_minor in (
        ("==3.12.3", "3.12"),
        ("==3.11.9", "3.11"),
        ("==3.13.1", "3.13"),
        ("==3.14.0", "3.14"),
        ("===3.12.3", "3.12"),
        (">=3.11,==3.12.3", "3.12"),
        (">=3.12.1,<3.12.9", "3.12"),
    ):
        assert _minor_in_specifier(expected_minor, SpecifierSet(shipped_spec)) is True
        assert (
            _pyproject_admits_native_python(
                {"project": {"requires-python": shipped_spec}}
            )
            is True
        )
        assert classify_python_version(shipped_spec) is None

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

    # ==3.12.3 with stale .python-version 3.10 or unrelated build error stays repairable.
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
    assert extra_exc.value.reason is None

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
