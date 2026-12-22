from __future__ import annotations

import ast
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sdk-smoke.yml"
SELF_REL_PATH = "tests/test_benchmark_ci_coverage.py"
TAU_TEST_REL_PATH = "tests/test_tau_upstream_runtime.py"
BENCHMARK_STEP_NAME = "Run benchmark tests"
MAIN_SUITE_STEP_NAME = "Run engine + dispatch + acceptance tests"

BENCHMARK_TEST_FILENAME_RE = re.compile(
    r"(?:(?:^|_)bench|toolbench|(?:^|_)tau2?_|bfcl|swe_|task_dataset_shipped)",
    re.IGNORECASE,
)

EXPLICIT_OPT_IN_BENCHMARK_TESTS: dict[str, str] = {
    "tests/test_bench_docker_lane.py": (
        "Opt-in live Docker Hub container lane (python:3.11-slim); "
        "Docker argv hardening is covered offline in tests/test_bench_artifact_in.py."
    ),
}

EXPLICIT_OPT_IN_DESELECTED_TESTS: dict[str, str] = {
    "tests/test_bench_command_graded.py::"
    "test_command_graded_docker_reference_passes_and_forge_fails": (
        "Opt-in live Docker Hub container test (python:3.11-slim); "
        "the remaining 5 subprocess tests in test_bench_command_graded.py run in CI."
    ),
    "tests/bench/test_airops_crews_pax.py::"
    "test_airops_solver_highspy_mip_solve_when_installed": (
        "Opt-in HiGHS MIP solver test (requires optional highspy extra not installed in kit-tests)."
    ),
    "tests/bench/test_portsim_v3_v5.py::test_berth_solver_live_cpsat": (
        "Opt-in OR-Tools CP-SAT solver test (requires optional bench-or extra not installed in kit-tests)."
    ),
    "tests/synth/test_procedural_factory.py::test_portsim_real_cpsat_solve_end_to_end": (
        "Opt-in OR-Tools CP-SAT procedural synthesis test (requires optional bench-or extra not installed in kit-tests)."
    ),
    "tests/synth/test_procedural_factory.py::test_airops_real_highs_solve_end_to_end": (
        "Opt-in HiGHS MIP procedural synthesis test (requires optional highspy extra not installed in kit-tests)."
    ),
}

MIN_OFFLINE_TAU_UPSTREAM_TESTS = 11

_FORBIDDEN_PYTEST_FLAGS = frozenset({"--ignore", "--ignore-glob", "-k", "-m"})
_VALUE_TAKING_FLAGS = frozenset({"--deselect", "--ignore", "--ignore-glob", "-k", "-m"})
_BENCHMARK_HARNESS_MODULES = frozenset(
    {"benchmark_world_dispatch", "benchmark_mcp_proxy"}
)


def _is_benchmark_module(name: str) -> bool:
    if name == "fi.alk.bench":
        return True
    if name.startswith("fi.alk.bench."):
        return name != "fi.alk.bench._docker" and not name.startswith(
            "fi.alk.bench._docker."
        )
    return any(
        name == f"fi.alk.harness.{mod}" or name.startswith(f"fi.alk.harness.{mod}.")
        for mod in _BENCHMARK_HARNESS_MODULES
    )


def _imports_benchmark_module(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_is_benchmark_module(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "fi.alk.bench":
                if any(alias.name != "_docker" for alias in node.names):
                    return True
            elif module == "fi.alk":
                if any(alias.name == "bench" for alias in node.names):
                    return True
            elif module == "fi.alk.harness":
                if any(
                    alias.name in _BENCHMARK_HARNESS_MODULES for alias in node.names
                ):
                    return True
            elif _is_benchmark_module(module):
                return True
    return False


def _discover_benchmark_test_files() -> set[str]:
    discovered: set[str] = set()
    for path in (REPO_ROOT / "tests").rglob("test_*.py"):
        if BENCHMARK_TEST_FILENAME_RE.search(path.name) or _imports_benchmark_module(
            path
        ):
            discovered.add(path.relative_to(REPO_ROOT).as_posix())
    return discovered


def _load_workflow() -> dict:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _find_unique_step(kit_tests: dict, name: str) -> dict:
    steps = [
        step
        for step in kit_tests.get("steps", [])
        if isinstance(step, dict) and step.get("name") == name
    ]
    assert len(steps) == 1, f"expected 1 step named {name!r}, found {len(steps)}"
    return steps[0]


def _parse_pytest_invocations(run_script: str) -> list[dict[str, list[str]]]:
    cleaned_lines = [
        line for line in run_script.splitlines() if not line.lstrip().startswith("#")
    ]
    joined = "\n".join(cleaned_lines).replace("\\\n", " ")
    invocations: list[dict[str, list[str]]] = []
    for segment in re.split(r"&&|\|\||[;|\n]", joined):
        tokens = segment.split()
        if not tokens:
            continue
        if tokens[:3] == ["python", "-m", "pytest"]:
            args = tokens[3:]
        elif tokens[0] == "pytest":
            args = tokens[1:]
        else:
            continue

        flags: list[str] = []
        deselects: list[str] = []
        files: list[str] = []
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok == "--deselect" and idx + 1 < len(args):
                flags.append(tok)
                deselects.append(args[idx + 1])
                idx += 2
                continue
            if tok.startswith("--deselect="):
                flags.append("--deselect")
                deselects.append(tok.split("=", 1)[1])
                idx += 1
                continue
            if tok in _VALUE_TAKING_FLAGS and idx + 1 < len(args):
                flags.append(tok)
                idx += 2
                continue
            if tok.startswith("-"):
                flags.append(tok)
            elif tok.endswith(".py"):
                files.append(tok)
            idx += 1
        invocations.append({"flags": flags, "deselects": deselects, "files": files})
    return invocations


def _top_level_function_exists(nodeid: str) -> bool:
    rel_path, func_name = nodeid.split("::", 1)
    target = REPO_ROOT / rel_path
    if not target.is_file():
        return False
    tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == func_name
        for node in tree.body
    )


def test_filename_discovery_regex_precision() -> None:
    for should_match in (
        "test_bench.py",
        "test_benchmark_ci_coverage.py",
        "test_bfcl_and_toolbench.py",
        "test_shell_and_swe_benchmarks.py",
        "test_tau_upstream_runtime.py",
        "test_tau2_cli.py",
        "test_task_dataset_shipped.py",
    ):
        assert BENCHMARK_TEST_FILENAME_RE.search(should_match), should_match

    for should_not_match in (
        "test_workbench.py",
        "test_adaptation_workbench.py",
        "test_plateau_metrics.py",
        "test_tasks_schema.py",
        "test_rewardhack_detector.py",
    ):
        assert not BENCHMARK_TEST_FILENAME_RE.search(should_not_match), should_not_match


def test_every_benchmark_test_file_is_wired_in_ci_or_explicitly_excluded() -> None:
    workflow = _load_workflow()
    kit_tests = workflow["jobs"]["kit-tests"]
    bench_step = _find_unique_step(kit_tests, BENCHMARK_STEP_NAME)
    main_step = _find_unique_step(kit_tests, MAIN_SUITE_STEP_NAME)

    # Guard must also run in the main suite so deleting the benchmark step cannot silence it.
    assert SELF_REL_PATH in main_step["run"].split()

    invocations = _parse_pytest_invocations(bench_step["run"])
    assert len(invocations) == 2, f"expected 2 pytest invocations, got {invocations}"
    offline_inv, tau_inv = invocations

    for inv in invocations:
        assert "--color=no" in inv["flags"]
        assert "-rs" in inv["flags"]
        for flag in inv["flags"]:
            base_flag = flag.split("=", 1)[0]
            assert (
                base_flag not in _FORBIDDEN_PYTEST_FLAGS
                and not base_flag.startswith(("-k", "-m"))
            ), f"forbidden pytest filter flag {flag!r} in {BENCHMARK_STEP_NAME!r}"

    offline_files = set(offline_inv["files"])
    tau_files = set(tau_inv["files"])
    assert SELF_REL_PATH in offline_files
    assert TAU_TEST_REL_PATH not in offline_files
    assert tau_files == {TAU_TEST_REL_PATH}
    assert tau_inv["deselects"] == []
    assert set(offline_inv["deselects"]) == set(EXPLICIT_OPT_IN_DESELECTED_TESTS)

    wired_files = offline_files | tau_files
    excluded_files = set(EXPLICIT_OPT_IN_BENCHMARK_TESTS)
    discovered_files = _discover_benchmark_test_files()

    assert wired_files.isdisjoint(excluded_files)
    assert discovered_files == wired_files | excluded_files, (
        f"unwired={sorted(discovered_files - (wired_files | excluded_files))}, "
        f"stale={sorted((wired_files | excluded_files) - discovered_files)}"
    )

    for rel_path in sorted(wired_files | excluded_files):
        assert (REPO_ROOT / rel_path).is_file(), f"missing test file {rel_path}"

    for nodeid in EXPLICIT_OPT_IN_DESELECTED_TESTS:
        assert _top_level_function_exists(nodeid), f"missing deselected test {nodeid}"


def test_benchmark_ci_step_is_blocking_unfiltered_and_keeps_tau_offline_floor() -> None:
    workflow = _load_workflow()
    triggers = workflow.get("on") if "on" in workflow else workflow.get(True)
    assert isinstance(triggers, dict)
    for event in ("push", "pull_request"):
        assert event in triggers
        event_cfg = triggers[event]
        if isinstance(event_cfg, dict):
            assert "paths" not in event_cfg
            assert "paths-ignore" not in event_cfg

    kit_tests = workflow["jobs"]["kit-tests"]
    assert "if" not in kit_tests
    assert not kit_tests.get("continue-on-error")

    bench_step = _find_unique_step(kit_tests, BENCHMARK_STEP_NAME)
    assert "if" not in bench_step
    assert not bench_step.get("continue-on-error")
    assert bench_step.get("shell") == "bash"

    tau_path = REPO_ROOT / TAU_TEST_REL_PATH
    tau_tree = ast.parse(tau_path.read_text(encoding="utf-8"), filename=str(tau_path))
    undecorated_offline = [
        node.name
        for node in tau_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
        and not any("skip" in ast.unparse(dec).lower() for dec in node.decorator_list)
    ]
    assert len(undecorated_offline) >= MIN_OFFLINE_TAU_UPSTREAM_TESTS, (
        f"expected >= {MIN_OFFLINE_TAU_UPSTREAM_TESTS} offline tau tests, "
        f"found {len(undecorated_offline)}"
    )


@pytest.mark.parametrize(
    ("offline_out", "tau_out", "expected_rc"),
    [
        (
            "150 passed, 1 deselected in 4.20s",
            (
                "SKIPPED [1] tests/test_tau_upstream_runtime.py:570: "
                "ALK_TAU_BENCH_PATH is not set to a local tau-bench checkout\n"
                "SKIPPED [1] tests/test_tau_upstream_runtime.py:615: "
                "ALK_TAU2_BENCH_PATH is not set to a local tau2-bench checkout\n"
                "SKIPPED [1] tests/test_tau_upstream_runtime.py:2177: "
                "local tau2-bench checkout (c339866) not present\n"
                "11 passed, 10 skipped in 1.10s"
            ),
            0,
        ),
        (
            (
                "SKIPPED [1] tests/test_bench.py:12: accidental skip\n"
                "149 passed, 1 skipped, 1 deselected in 4.10s"
            ),
            "11 passed in 1.00s",
            1,
        ),
        (
            "150 passed, 1 deselected in 4.20s",
            (
                "SKIPPED [1] tests/test_tau_upstream_runtime.py:570: "
                "ALK_TAU_BENCH_PATH is not set to a local tau-bench checkout\n"
                "SKIPPED [1] tests/test_tau_upstream_runtime.py:240: "
                "unexpected skip reason\n"
                "10 passed, 11 skipped in 1.10s"
            ),
            1,
        ),
    ],
    ids=["clean_pass", "offline_unexpected_skip", "tau_unexpected_skip"],
)
def test_benchmark_ci_skip_guard_behavior(
    tmp_path: Path, offline_out: str, tau_out: str, expected_rc: int
) -> None:
    workflow = _load_workflow()
    bench_step = _find_unique_step(workflow["jobs"]["kit-tests"], BENCHMARK_STEP_NAME)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "python"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *test_tau_upstream_runtime.py*) printf "%s\\n" "$FAKE_TAU_OUT" ;;\n'
        '  *) printf "%s\\n" "$FAKE_OFF_OUT" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "RUNNER_TEMP": str(tmp_path),
        "FAKE_OFF_OUT": offline_out,
        "FAKE_TAU_OUT": tau_out,
    }
    proc = subprocess.run(
        ["bash", "-c", bench_step["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == expected_rc, (
        f"expected rc={expected_rc}, got {proc.returncode}; "
        f"stdout={proc.stdout!r}; stderr={proc.stderr!r}"
    )
