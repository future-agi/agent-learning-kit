"""CLI and bundled suite coverage for ``agent-learn bench`` (BH-07, ALK-22 / OME-2672).

Exercises arg dispatch, the agent/submission resolution, exit-code mapping, the
``bench``/``benchmark`` aliases, bundled suite listing/aliases, local-precedence
resolution, and wheel packaging against real shipped fixtures. Credential-free
(``--no-telemetry`` on success paths).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from fi.alk import bench
from fi.alk.cli import main

ROOT = Path(__file__).parent.parent
REPO_ROOT = ROOT
CODING = str(ROOT / "examples" / "bench_suites" / "coding_starter.json")
TASKS = str(ROOT / "examples" / "task_datasets" / "support_starter.json")


def test_bench_artifact_in_reference_exit_0(tmp_path) -> None:
    out = tmp_path / "r.json"
    code = main([
        "bench", CODING, "--mode", "artifact_in", "--reference",
        "--no-telemetry", "--quiet", "-o", str(out),
    ])
    assert code == 0
    assert out.exists()


def test_bench_benchmark_alias_exit_0(tmp_path) -> None:
    code = main([
        "benchmark", CODING, "--mode", "artifact_in", "--reference",
        "--no-telemetry", "--quiet", "-o", str(tmp_path / "r.json"),
    ])
    assert code == 0


def test_bench_artifact_in_without_submission_exit_1() -> None:
    assert main(["bench", CODING, "--mode", "artifact_in", "--no-telemetry", "--quiet"]) == 1


def test_bench_push_without_agent_exit_1() -> None:
    assert main(["bench", TASKS, "--mode", "push", "--no-telemetry", "--quiet"]) == 1


def test_bench_bad_agent_json_exit_1() -> None:
    assert main(["bench", TASKS, "--agent", "{not json", "--no-telemetry", "--quiet"]) == 1


def test_bench_pull_not_implemented_exit_2() -> None:
    # pull on a task dataset is staged -> NotImplementedError -> exit 2
    assert main([
        "bench", TASKS, "--agent", '{"type":"scripted","content":"x"}',
        "--mode", "pull", "--no-telemetry", "--quiet",
    ]) == 2


def test_list_bundled_bench_suites_includes_coding_and_codeexec() -> None:
    suites = bench.list_bundled_bench_suites()
    by_id = {row["id"]: row for row in suites}
    assert "coding" in by_id
    assert "codeexec" in by_id

    coding = by_id["coding"]
    assert coding["modality"] == "coding"
    assert coding["control_mode"] == "artifact_in"
    assert coding["grading"] == "checks"
    assert coding["task_count"] == 3
    assert coding["available"] is True

    codeexec = by_id["codeexec"]
    assert codeexec["modality"] == "coding"
    assert codeexec["control_mode"] == "artifact_in"
    assert codeexec["grading"] == "command"
    assert codeexec["task_count"] == 2
    assert codeexec["available"] is True

    coding_only = bench.list_bundled_bench_suites(modality="coding")
    assert {row["id"] for row in coding_only} == {"coding", "codeexec"}


def test_load_bundled_bench_suite_and_aliases() -> None:
    for alias in ("coding", "coding_starter", "examples/bench_suites/coding_starter.json"):
        loaded = bench.load_bench_suite(alias)
        assert loaded["name"] == "coding_starter"
        assert len(loaded["tasks"]) == 3

    for alias in ("codeexec", "coding_command_starter", "examples/bench_suites/coding_command_starter.json"):
        loaded = bench.load_bench_suite(alias)
        assert loaded["name"] == "coding_command_starter"
        assert len(loaded["tasks"]) == 2

    with pytest.raises(bench.BenchError, match="unknown bundled bench suite"):
        bench.load_bundled_bench_suite("nonexistent-suite")


def test_cli_bench_list_and_run_bundled_from_empty_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)

    # Discovery works in empty directory
    assert main(["bench", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["status"] == "listed"
    ids = {row["id"] for row in listed["suites"]}
    assert {"coding", "codeexec"} <= ids

    # Human-readable list works too
    assert main(["bench", "list"]) == 0
    text_out = capsys.readouterr().out
    assert "coding" in text_out
    assert "codeexec" in text_out

    # Reference run on "coding" passes 3/3
    coding_out = tmp_path / "coding_ref.json"
    assert main([
        "bench", "coding", "--mode", "artifact_in", "--reference",
        "--no-telemetry", "--quiet", "-o", str(coding_out),
    ]) == 0
    coding_payload = json.loads(coding_out.read_text(encoding="utf-8"))
    assert coding_payload["aggregate"]["pass_rate"] == 1.0
    assert coding_payload["aggregate"]["passed"] == 3
    assert all(row["verdict"] == "pass" for row in coding_payload["per_task"])

    # Known-wrong submission on "coding" fails 0/3 (opposite verdict)
    wrong_sub = tmp_path / "wrong_coding.json"
    wrong_sub.write_text(
        json.dumps({
            "fibonacci": "def fib(n): return -999",
            "fizzbuzz": "def fizzbuzz(n): return 'nope'",
            "is_palindrome": "def is_palindrome(s): return False if s else False",
        }),
        encoding="utf-8",
    )
    bad_out = tmp_path / "coding_bad.json"
    assert main([
        "bench", "coding", "--submission-file", str(wrong_sub),
        "--no-telemetry", "--quiet", "-o", str(bad_out),
    ]) == 0
    bad_payload = json.loads(bad_out.read_text(encoding="utf-8"))
    assert bad_payload["aggregate"]["pass_rate"] == 0.0
    assert bad_payload["aggregate"]["passed"] == 0
    assert all(row["verdict"] == "fail" for row in bad_payload["per_task"])

    # Reference run on "codeexec" passes 2/2
    exec_out = tmp_path / "codeexec_ref.json"
    assert main([
        "bench", "codeexec", "--reference",
        "--no-telemetry", "--quiet", "-o", str(exec_out),
    ]) == 0
    exec_payload = json.loads(exec_out.read_text(encoding="utf-8"))
    assert exec_payload["aggregate"]["pass_rate"] == 1.0
    assert exec_payload["aggregate"]["passed"] == 2

    # Known-wrong submission on "codeexec" fails
    wrong_exec = tmp_path / "wrong_exec.json"
    wrong_exec.write_text(
        json.dumps({
            "sum-stdin-python": {"solution.py": "print('wrong')"},
            "shout-bash": {"solution.sh": "echo wrong"},
        }),
        encoding="utf-8",
    )
    bad_exec_out = tmp_path / "codeexec_bad.json"
    assert main([
        "bench", "codeexec", "--mode", "artifact_in", "--submission-file", str(wrong_exec),
        "--no-telemetry", "--quiet", "-o", str(bad_exec_out),
    ]) == 0
    bad_exec_payload = json.loads(bad_exec_out.read_text(encoding="utf-8"))
    assert bad_exec_payload["aggregate"]["pass_rate"] == 0.0
    assert all(row["verdict"] == "fail" for row in bad_exec_payload["per_task"])


def test_user_local_file_retains_precedence_over_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    custom = tmp_path / "coding"
    suite = {
        "kind": "agent-learning.bench-suite.v1",
        "name": "custom_local_suite",
        "version": "1",
        "language": "python",
        "tasks": [
            {
                "id": "double",
                "instruction": "Return 2 * x",
                "checks": "import solution\ndef check_double():\n    assert solution.double(4) == 8\n",
                "reference_solution": "def double(x): return 2 * x\n",
                "guards": {"min_guard_count": 1},
            }
        ],
    }
    custom.write_text(json.dumps(suite), encoding="utf-8")

    resolved = bench.resolve_bench_suite_path("coding")
    assert resolved == custom.resolve()
    out = tmp_path / "custom.json"
    assert main([
        "bench", "coding", "--mode", "artifact_in", "--reference",
        "--no-telemetry", "--quiet", "-o", str(out),
    ]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["dataset_name"] == "custom_local_suite"
    assert payload["aggregate"]["passed"] == 1


def test_built_wheel_bundles_coding_bench_suites(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    uv_bin = shutil.which("uv")
    cmd = (
        [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir), str(REPO_ROOT)]
        if uv_bin is not None
        else [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(dist_dir),
            str(REPO_ROOT),
        ]
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"wheel build failed:\n{proc.stdout}\n{proc.stderr}"

    wheels = list(dist_dir.glob("agent_learning_kit-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        for entry in bench.BUNDLED_BENCH_SUITES:
            member = f"fi/alk/bench/_bundled_suites/{entry.filename}"
            assert member in names, f"missing bundled suite in wheel: {member}"
            repo_bytes = (REPO_ROOT / "examples" / "bench_suites" / entry.filename).read_bytes()
            assert zf.read(member) == repo_bytes


def test_bench_help_documents_list_and_bundled_suites(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["bench", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "list" in help_text
    assert "coding" in help_text
    assert "codeexec" in help_text
