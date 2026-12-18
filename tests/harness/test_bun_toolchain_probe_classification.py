"""Tests that missing or mismatched Bun toolchain probes classify as
``runtime_unsupported`` (environment domain) rather than agent build failures."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.process_runtime import (
    BUN_TOOLCHAIN_PROBE,
    FailureDomain,
    ProcessRuntimeError,
    _toolchain_probe_unsupported,
    build_process_tree,
)


def _bun_probe_step(version: str = "1.3.14") -> list[str]:
    return ["python3", "-I", "-c", BUN_TOOLCHAIN_PROBE, version]


def _make_process(build_commands: list[list[str]]) -> SourceProcess:
    return SourceProcess(
        name="agent",
        working_directory=".",
        build_commands=build_commands,
        run_command=["bun", "run", "start"],
        user=ProcessUser.SVC_AGENT,
    )


def test_bun_probe_missing_returns_unsupported_message():
    stderr = "runtime_bun_toolchain_missing: provision pinned Bun in the certified image\n"
    assert _toolchain_probe_unsupported(_bun_probe_step(), stderr) == stderr.strip()


def test_bun_probe_version_mismatch_returns_unsupported_message():
    stderr = "runtime_bun_toolchain_version_mismatch: 1.1.38\n"
    assert _toolchain_probe_unsupported(_bun_probe_step("1.3.14"), stderr) == stderr.strip()


def test_build_process_tree_classifies_missing_bun_as_environment_runtime_unsupported(
    tmp_path: Path,
):
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="runtime_bun_toolchain_missing: provision pinned Bun in the certified image\n",
        )

    process = _make_process([_bun_probe_step(), ["bun", "install", "--frozen-lockfile"]])
    with pytest.raises(ProcessRuntimeError) as exc_info:
        build_process_tree(
            process,
            source_root=source_root,
            build_root=build_root,
            run=fake_run,
        )

    err = exc_info.value
    assert err.stage == "build"
    assert err.code == "runtime_unsupported"
    assert err.domain is FailureDomain.ENVIRONMENT
    assert "runtime_bun_toolchain_missing" in str(err)


def test_arbitrary_step_printing_bun_missing_stays_agent_build_failed(tmp_path: Path):
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="runtime_bun_toolchain_missing: spoofed by agent script\n",
        )

    process = _make_process([["python3", "-I", "-c", "import sys; sys.exit(1)"]])
    with pytest.raises(ProcessRuntimeError) as exc_info:
        build_process_tree(
            process,
            source_root=source_root,
            build_root=build_root,
            run=fake_run,
        )

    err = exc_info.value
    assert err.stage == "build"
    assert err.code == "build_failed"
    assert err.domain is FailureDomain.AGENT


def test_genuine_bun_install_failure_stays_agent_build_failed(tmp_path: Path):
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()

    calls = 0

    def fake_run(cmd, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="Bun toolchain 1.3.14\n", stderr="")
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="error: lockfile had changes, but lockfile is frozen\n",
        )

    process = _make_process([_bun_probe_step(), ["bun", "install", "--frozen-lockfile"]])
    with pytest.raises(ProcessRuntimeError) as exc_info:
        build_process_tree(
            process,
            source_root=source_root,
            build_root=build_root,
            run=fake_run,
        )

    err = exc_info.value
    assert err.stage == "build"
    assert err.code == "build_failed"
    assert err.domain is FailureDomain.AGENT
    assert calls == 2
