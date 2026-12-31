"""Unit tests for SandboxedRunner, SWEBenchHarness, and SelfRepairLoop."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fi.evals.local.code import (
    SWEBenchHarness,
    SandboxResult,
    SandboxedRunner,
    SelfRepairLoop,
)
from fi.evals.local.code.swebench import SWEBENCH_ENV_VAR, parse_repo_ref


def test_sandboxed_runner_builds_isolated_docker_command_and_parses_output() -> None:
    seen_cmds: list[list[str]] = []

    def fake_exec(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        assert timeout_s == 15.0
        seen_cmds.append(cmd)
        return 0, "3 passed in 0.12s", ""

    runner = SandboxedRunner(language="python", timeout_s=15.0, executor=fake_exec)
    res = runner.run_tests("def add(a, b): return a + b\n", "assert add(1, 2) == 3\n")
    assert res.all_pass is True
    assert res.tests_passed == 3
    assert res.tests_failed == 0
    cmd = seen_cmds[0]
    assert "--network=none" in cmd
    assert "--memory=1g" in cmd
    assert "--rm" in cmd


def test_sandboxed_runner_handles_timeout_and_invalid_language() -> None:
    def timeout_exec(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout_s)

    runner = SandboxedRunner(language="javascript", timeout_s=5.0, executor=timeout_exec)
    res = runner.run_tests("while(true){}", "")
    assert res.timed_out is True
    assert res.all_pass is False
    assert res.exit_code == 124

    with pytest.raises(ValueError, match="Unsupported language"):
        SandboxedRunner(language="cobol")


def test_swebench_harness_gating_ref_validation_and_mocked_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SWEBENCH_ENV_VAR, raising=False)
    disabled = SWEBenchHarness()
    assert disabled.available is False
    res_disabled = disabled.apply_patch_and_test("org/repo@abc123", "", ["pytest"])
    assert res_disabled.all_pass is False
    assert "disabled" in res_disabled.summary

    assert parse_repo_ref("django/django@abc123") == ("django/django", "abc123")
    with pytest.raises(ValueError, match="Invalid repo_ref"):
        parse_repo_ref("not-a-valid-ref")

    calls: list[list[str]] = []

    def fake_cmd(cmd: list[str], cwd: Path, timeout_s: float) -> tuple[int, str, str]:
        _ = (cwd, timeout_s)
        calls.append(cmd)
        if cmd[0] == "pytest":
            return 0, "5 passed", ""
        return 0, "", ""

    harness = SWEBenchHarness(enabled=True, cmd_runner=fake_cmd)
    res = harness.apply_patch_and_test("django/django@deadbeef", "diff --git", ["pytest", "-q"])
    assert res.all_pass is True
    assert res.tests_passed == 5
    assert [c[0] for c in calls] == ["git", "git", "git", "pytest"]


def test_self_repair_loop_iterates_until_pass_and_records_history() -> None:
    attempts = {"n": 0}

    def fake_exec(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
        _ = (cmd, timeout_s)
        attempts["n"] += 1
        if attempts["n"] == 1:
            return 1, "1 passed, 1 failed", "AssertionError"
        return 0, "2 passed, 0 failed", ""

    def fake_repair(code: str, feedback: str, model: str) -> str:
        assert "AssertionError" in feedback
        assert model == "test-model"
        return code.replace("a - b", "a + b")

    runner = SandboxedRunner(language="python", executor=fake_exec)
    loop = SelfRepairLoop(
        model="test-model", max_iterations=3, runner=runner, repair_fn=fake_repair
    )
    out = loop.run("def add(a, b): return a - b\n", "test")
    assert out.succeeded is True
    assert out.iterations == 2
    assert out.history == [0.5, 1.0]
    assert "a + b" in out.final_code
    assert isinstance(SandboxResult("", "", 0, 1, 0, 1.0).to_dict(), dict)
