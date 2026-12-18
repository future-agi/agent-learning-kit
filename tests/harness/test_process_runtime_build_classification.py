from __future__ import annotations

import errno
import subprocess
from pathlib import Path

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import SourceProcess
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_reasons import (
    FailureReason,
    ReasonCode,
    classify_python_version,
)


def _source_process(
    *,
    name: str = "agent",
    working_directory: str = "svc",
    build_commands: list[list[str]] | None = None,
) -> SourceProcess:
    return SourceProcess.model_validate(
        {
            "name": name,
            "working_directory": working_directory,
            "build_commands": build_commands if build_commands is not None else [],
            "run_command": ["python3", "-m", "http.server", "8000"],
            "user": "svc-agent",
        }
    )


def test_build_step_timeout_env_override_and_environment_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    seen_timeouts: list[float] = []

    def fake_run(step, *, cwd, env, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd=step, timeout=kwargs["timeout"])

    monkeypatch.setenv("ALK_BUILD_STEP_TIMEOUT_SECONDS", "900")
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            _source_process(working_directory="svc", build_commands=[["uv", "sync"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert seen_timeouts == [900.0]
    assert excinfo.value.code == "build_failed"
    assert excinfo.value.domain is pr.FailureDomain.ENVIRONMENT
    assert "900.0s timeout limit" in str(excinfo.value)

    for invalid in ("0", "-10", "not-a-number", "nan", "inf"):
        monkeypatch.setenv("ALK_BUILD_STEP_TIMEOUT_SECONDS", invalid)
        assert (
            pr._default_build_step_timeout_seconds()
            == pr._DEFAULT_BUILD_STEP_TIMEOUT_SECONDS
        )


def test_build_step_enospc_in_output_classified_as_environment(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        return subprocess.CompletedProcess(
            step,
            1,
            stdout="",
            stderr="npm error ENOSPC: no space left on device, write\n",
        )

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            _source_process(working_directory="svc", build_commands=[["npm", "ci"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert excinfo.value.code == "build_failed"
    assert excinfo.value.domain is pr.FailureDomain.ENVIRONMENT
    assert "ENOSPC" in str(excinfo.value)


def test_build_step_enospc_oserror_classified_as_environment(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            _source_process(working_directory="svc", build_commands=[["uv", "sync"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert excinfo.value.code == "build_failed"
    assert excinfo.value.domain is pr.FailureDomain.ENVIRONMENT
    assert "ENOSPC" in str(excinfo.value)


def test_uv_no_interpreter_found_classified_as_runtime_unsupported_environment(
    tmp_path: Path,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        return subprocess.CompletedProcess(
            step,
            2,
            stdout="",
            stderr=(
                "error: No interpreter found for Python 3.10 in managed installations "
                "or search path\n"
            ),
        )

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            _source_process(
                working_directory="svc",
                build_commands=[["uv", "venv", "--python", "3.10"]],
            ),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert excinfo.value.code == "runtime_unsupported"
    assert excinfo.value.domain is pr.FailureDomain.ENVIRONMENT
    msg = str(excinfo.value)
    for version in ("3.11", "3.12", "3.13", "3.14"):
        assert version in msg
    assert excinfo.value.reason == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )


def test_uv_python_downloads_disabled_classified_as_runtime_unsupported_environment(
    tmp_path: Path,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        return subprocess.CompletedProcess(
            step,
            2,
            stdout="",
            stderr=(
                "error: A managed Python download is available, but Python downloads "
                "are set to 'never'\n"
            ),
        )

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            _source_process(working_directory="svc", build_commands=[["uv", "sync"]]),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )

    assert excinfo.value.code == "runtime_unsupported"
    assert excinfo.value.domain is pr.FailureDomain.ENVIRONMENT
    msg = str(excinfo.value)
    for version in ("3.11", "3.12", "3.13", "3.14"):
        assert version in msg


def test_classify_python_version_matches_uv_no_interpreter_log() -> None:
    assert classify_python_version(
        build_log=(
            "error: No interpreter found for Python 3.10 in managed installations "
            "or search path\n"
        )
    ) == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
    )
    assert (
        classify_python_version(
            build_log=(
                "error: No interpreter found for Python 3.12 in managed installations "
                "or search path\n"
            )
        )
        is None
    )
