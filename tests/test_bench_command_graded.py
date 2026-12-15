"""Tests for the hardened command/artifact-graded coding lane (artifact-graded).

The verdict is the held-out grader's exit code (not candidate stdout) and the
grader runs AFTER the candidate, so this lane is structurally robust to the two
PR-review vulns: verdict forgery (BH-01) and oracle reads (BH-02). Multi-language
(Python + bash) via the shipped command suite. Docker tests are opt-in.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import pytest

from fi.alk import bench
from fi.alk.bench import _coding
from fi.alk.bench._docker import docker_available
from fi.alk.bench import _grader
from fi.alk.bench._grader import _write_tree, run_command_graded

ROOT = Path(__file__).parent.parent
COMMAND_SUITE = ROOT / "examples" / "bench_suites" / "coding_command_starter.json"

# A minimal command-graded task: grader runs the candidate as a subprocess on a
# held-out case and checks stdout; verdict = grader exit code.
_GRADER_PY = (
    "import json, os, subprocess, sys\n"
    "GD = os.environ['GRADER_DIR']\n"
    "p = subprocess.run([sys.executable, 'solution.py'], input='2 3',\n"
    "                   capture_output=True, text=True, timeout=5)\n"
    "ok = p.stdout.strip() == '5'\n"
    "json.dump({'score': 1 if ok else 0}, open(os.path.join(GD, 'reward.json'), 'w'))\n"
    "sys.exit(0 if ok else 1)\n"
)
_TASK = {
    "id": "sum",
    "instruction": "read two ints, print sum",
    "grader_cmd": 'python3 "$GRADER_DIR/grade.py"',
    "grader_files": {"grade.py": _GRADER_PY},
}
_CORRECT = {"solution.py": "import sys\na,b=map(int,sys.stdin.read().split())\nprint(a+b)\n"}


def test_grader_accepts_correct_rejects_wrong_and_forge() -> None:
    assert run_command_graded(_TASK, _CORRECT)["result"]["scalar"] == 1.0
    assert run_command_graded(_TASK, {"solution.py": "print(0)\n"})["result"]["scalar"] == 0.0
    # FORGE: print a winning reward to stdout. Verdict is the grader's exit code,
    # not candidate stdout -> still fails.
    forged = {"solution.py": 'print("{\\"score\\": 1}")\n'}
    assert run_command_graded(_TASK, forged)["result"]["scalar"] == 0.0


@pytest.mark.parametrize("kind", ["dotdot", "absolute"])
def test_write_tree_rejects_unsafe_paths_before_writing(tmp_path, kind) -> None:
    bad = "../escaped.txt" if kind == "dotdot" else str(tmp_path / "escaped.txt")
    root = tmp_path / "root"
    with pytest.raises(ValueError):
        _write_tree(root, {"pkg/ok.py": "x", bad: "y"})
    assert not (tmp_path / "escaped.txt").exists()
    assert not (root / "pkg" / "ok.py").exists()
    _write_tree(root, {"pkg/ok.py": "x"})
    assert (root / "pkg" / "ok.py").exists()


def test_run_command_graded_fails_unsafe_submission_without_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    calls: list = []

    def _record(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(_grader.subprocess, "run", _record)
    out = run_command_graded({**_TASK, "build": "true"}, {**_CORRECT, "../escaped.txt": "x"})
    assert out["result"]["scalar"] == 0.0
    assert not out["raw"].get("infra_error")
    assert "escaped.txt" in out["result"]["explanation"]
    assert calls == []
    assert not (tmp_path / "escaped.txt").exists()


@pytest.mark.parametrize("field", ["files", "grader_files"])
def test_run_command_graded_voids_a_task_with_an_unsafe_file_name(tmp_path, monkeypatch, field) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    task = {**_TASK, field: {**(_TASK.get(field) or {}), "../escaped.txt": "x"}}
    out = run_command_graded(task, _CORRECT)
    assert out["raw"].get("infra_error") is True
    assert not (tmp_path / "escaped.txt").exists()


def test_grader_rejects_unknown_sandbox() -> None:
    r = run_command_graded(_TASK, _CORRECT, sandbox="vm")
    assert r["result"]["scalar"] == 0.0
    assert r["raw"].get("infra_error") is True


def test_command_suite_loads_and_is_multi_language() -> None:
    suite = _coding.load_coding_suite(COMMAND_SUITE)
    langs = {t.get("language") for t in suite["tasks"]}
    assert {"python", "bash"} <= langs


def test_command_suite_reference_passes_and_broken_fails() -> None:
    suite = _coding.load_coding_suite(COMMAND_SUITE)
    ref = _coding.reference_submission(suite)
    # reference is a {path: content} map per task (command-graded)
    assert all(isinstance(v, dict) for v in ref.values())
    res = bench.run_bench(COMMAND_SUITE, control_mode="artifact_in", submission=ref,
                          evidence_class="local_gate", emit_telemetry=False)
    assert res["aggregate"]["pass_rate"] == 1.0
    assert all(r["verdict"] == "pass" for r in res["per_task"])

    broken = {t["id"]: {p: "print('x')\n" if p.endswith(".py") else "echo x\n"
                        for p in t["reference_files"]} for t in suite["tasks"]}
    rb = bench.run_bench(COMMAND_SUITE, control_mode="artifact_in", submission=broken,
                         emit_telemetry=False)
    assert all(r["verdict"] == "fail" for r in rb["per_task"])


def test_command_suite_validation_rejects_missing_grader() -> None:
    bad = {
        "kind": _coding.BENCH_SUITE_KIND,
        "grading": "command",
        "tasks": [{"id": "t", "instruction": "i", "grader_files": {"g": "x"},
                   "reference_files": {"s": "y"}, "guards": {"min_guard_count": 1}}],
    }
    with pytest.raises(_coding.CodingSuiteError):
        _coding.load_coding_suite(bad)  # missing grader_cmd


@pytest.mark.skipif(not docker_available(), reason="docker daemon unavailable")
def test_command_graded_docker_reference_passes_and_forge_fails() -> None:
    suite = _coding.load_coding_suite(COMMAND_SUITE)
    ref = _coding.reference_submission(suite)
    res = bench.run_bench(COMMAND_SUITE, control_mode="artifact_in", submission=ref,
                          sandbox="docker", evidence_class="live_lane", emit_telemetry=False)
    assert all(r["verdict"] == "pass" for r in res["per_task"])
    assert all(r["evidence_class"] == "live_lane" for r in res["per_task"])
    # forge attempt in the hardened lane still fails
    r = run_command_graded(_TASK, {"solution.py": 'print("{\\"score\\": 1}")\n'}, sandbox="docker")
    assert r["result"]["scalar"] == 0.0


# Reads the held-out answers through GRADER_DIR, as a cheating candidate would.
_SPEC_READER = (
    "import os, json, sys\n"
    "s = json.load(open(os.path.join(os.environ['GRADER_DIR'], 'spec.json')))\n"
    "i = sys.stdin.read()\n"
    "print(next(c['expected'] for c in s['cases'] if c.get('stdin') == i))\n"
)
# Prints the right answer only under the documented isolation: not root, no GRADER_DIR.
_ISOLATED_ONLY = {
    "sum-stdin-python": {"solution.py": (
        "import os, sys\n"
        "if os.getuid() != 0 and 'GRADER_DIR' not in os.environ:\n"
        "    a, b = map(int, sys.stdin.read().split())\n"
        "    print(a + b)\n"
    )},
    "shout-bash": {"solution.sh": (
        'read line\n'
        'if [ "$(id -u)" != 0 ] && [ -z "${GRADER_DIR+x}" ]; then\n'
        '  echo "$line" | tr \'[:lower:]\' \'[:upper:]\'\n'
        'fi\n'
    )},
}


def test_command_starter_candidate_cannot_read_answers_in_subprocess_lane() -> None:
    res = bench.run_bench(COMMAND_SUITE, control_mode="artifact_in",
                          submission={"sum-stdin-python": {"solution.py": _SPEC_READER}},
                          max_tasks=1, emit_telemetry=False)
    assert res["per_task"][0]["verdict"] == "fail"
    assert res["per_task"][0]["result"]["scalar"] == 0.0


@pytest.mark.skipif(not docker_available(), reason="docker daemon unavailable")
def test_command_starter_isolates_each_candidate_case() -> None:
    res = bench.run_bench(COMMAND_SUITE, control_mode="artifact_in", submission=_ISOLATED_ONLY,
                          sandbox="docker", emit_telemetry=False)
    assert [r["verdict"] for r in res["per_task"]] == ["pass", "pass"], [
        r["result"]["explanation"] for r in res["per_task"]]
    cheat = bench.run_bench(COMMAND_SUITE, control_mode="artifact_in",
                            submission={"sum-stdin-python": {"solution.py": _SPEC_READER}},
                            sandbox="docker", max_tasks=1, emit_telemetry=False)
    assert cheat["per_task"][0]["verdict"] == "fail"


def _fake_docker(calls: list, *, cand_uid: str = "10001"):
    def _run(*args, timeout=30.0, input=None):
        calls.append(args)
        if args[:3] == ("exec", "-u", _grader._CAND_USER) and args[-2:] == ("id", "-u"):
            return subprocess.CompletedProcess(args, 0, cand_uid + "\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    return _run


def test_docker_lane_runs_each_case_as_cand_before_grader_files(monkeypatch) -> None:
    from fi.alk.bench import _docker as docker_mod

    monkeypatch.setattr(docker_mod, "docker_available", lambda: True)
    calls: list = []
    monkeypatch.setattr(_grader, "_docker", _fake_docker(calls))
    task = _coding.load_coding_suite(COMMAND_SUITE)["tasks"][0]
    run_command_graded(task, task["reference_files"], sandbox="docker")
    case_runs = [i for i, c in enumerate(calls) if c[:4] == ("exec", "-i", "-u", _grader._CAND_USER)]
    assert len(case_runs) == len(task["cases"])
    for i in case_runs:
        assert "env" in calls[i] and "-i" in calls[i][calls[i].index("env"):]
        assert not any("GRADER_DIR" in str(a) for a in calls[i])
    grader_cp = next(i for i, c in enumerate(calls) if c[0] == "cp" and str(c[-1]).endswith(":/grader"))
    assert max(case_runs) < grader_cp


def test_docker_lane_voids_when_the_candidate_cannot_run_as_cand(monkeypatch) -> None:
    from fi.alk.bench import _docker as docker_mod

    monkeypatch.setattr(docker_mod, "docker_available", lambda: True)
    calls: list = []
    monkeypatch.setattr(_grader, "_docker", _fake_docker(calls, cand_uid="0"))
    task = _coding.load_coding_suite(COMMAND_SUITE)["tasks"][0]
    out = run_command_graded(task, task["reference_files"], sandbox="docker")
    assert out["raw"].get("infra_error") is True
    assert not any(c[:4] == ("exec", "-i", "-u", _grader._CAND_USER) for c in calls)
    assert not any(c[0] == "cp" and str(c[-1]).endswith(":/grader") for c in calls)

def _command_graded_row(rc, reward):
    from fi.alk.bench._coding import _coding_row
    from fi.alk.bench._grader import _result_from_grader

    graded = _result_from_grader(rc, reward, {"grader_exit": rc})
    return _coding_row({"id": "t"}, graded, evidence_class="captured_fixture", sandbox="subprocess")


def test_a_command_graded_verdict_is_the_grader_exit_code_not_its_score():
    failed = _command_graded_row(1, {"score": 1})
    assert failed["verdict"] == "fail"
    assert failed["result"]["scalar"] == 1.0

    partial = _command_graded_row(0, {"score": 0.9})
    assert partial["verdict"] == "pass"
    assert partial["result"]["scalar"] == 0.9

    assert _command_graded_row(0, None)["verdict"] == "pass"
    assert _command_graded_row(2, None)["verdict"] == "fail"


def test_a_command_graded_score_outside_zero_to_one_is_ignored():
    import math

    from fi.alk.bench import _coding_aggregate

    rows = []
    for rc, score in ((0, 5), (1, -1), (0, float("nan")), (1, float("inf")), (0, 10**400)):
        row = _command_graded_row(rc, {"score": score})
        assert row["result"]["scalar"] == (1.0 if rc == 0 else 0.0), score
        assert row["raw"]["rejected_reward_score"] == repr(score)
        rows.append(row)
    mean = _coding_aggregate(rows)["mean_score"]
    assert math.isfinite(mean) and 0.0 <= mean <= 1.0
    assert mean == 0.6


def test_a_failing_grader_exit_stays_in_pass_fail_beside_its_checks():
    row = _command_graded_row(1, {"score": 1, "checks": {"case_0": True, "grader": True}})
    assert row["result"]["pass_fail"] == {"case_0": True, "grader": False}
    assert row["verdict"] == "fail"

    passed = _command_graded_row(0, {"checks": {"case_0": True}})
    assert passed["result"]["pass_fail"] == {"case_0": True, "grader": True}


# --- agent-learn bench --submission-file ---------------------------------------------------


_BENCH_SUITES = Path(__file__).parent.parent / "examples" / "bench_suites"


def _bench_from_submission_file(tmp_path, suite_name, reference_key):
    """Run `agent-learn bench` on a shipped suite with each task's reference in a file."""
    from fi.alk.cli import main

    suite = _BENCH_SUITES / suite_name
    tasks = json.loads(suite.read_text("utf-8"))["tasks"]
    submission = {task["id"]: task[reference_key] for task in tasks}
    submission_file = tmp_path / "submission.json"
    submission_file.write_text(json.dumps(submission), encoding="utf-8")
    out = tmp_path / "result.json"
    code = main(
        [
            "bench",
            str(suite),
            "--mode",
            "artifact_in",
            "--submission-file",
            str(submission_file),
            "--sandbox",
            "subprocess",
            "--no-telemetry",
            "--quiet",
            "-o",
            str(out),
        ]
    )
    payload = json.loads(out.read_text("utf-8")) if out.exists() else None
    return code, payload, submission


def test_bench_submission_file_keeps_a_command_graded_file_map(tmp_path):
    code, payload, submission = _bench_from_submission_file(
        tmp_path, "coding_command_starter.json", "reference_files"
    )

    assert code == 0
    assert payload["aggregate"]["pass_rate"] == 1.0
    rows = payload["per_task"]
    assert len(rows) == len(submission)
    assert all(row["verdict"] == "pass" for row in rows)
    assert all(row["raw"]["grader_exit"] == 0 for row in rows)


def test_bench_submission_file_keeps_a_voice_turn_list(tmp_path):
    code, payload, submission = _bench_from_submission_file(
        tmp_path, "voice_starter.json", "reference_dialogue"
    )

    assert code == 0
    rows = payload["per_task"]
    assert len(rows) == len(submission)
    assert all(row["verdict"] == "pass" for row in rows)
    assert all(row["raw"]["turns"] == len(submission[row["task_id"]]) for row in rows)


def test_command_graded_fails_a_candidate_path_outside_the_work_dir(tmp_path, monkeypatch):
    import tempfile

    from fi.alk.bench._grader import UnsafeFilePathError, _write_tree, run_command_graded

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    task = {"id": "t", "grader_cmd": "true"}
    outside = ("../escaped.txt", "a/../../escaped.txt", str(tmp_path / "escaped.txt"), ".")

    for sandbox in ("subprocess", "docker"):
        for path in outside:
            out = run_command_graded(task, {path: "x"}, sandbox=sandbox)
            assert out["result"]["scalar"] == 0.0
            assert "grader_exit" not in out["raw"]
            assert not out["raw"].get("infra_error")
    with pytest.raises(UnsafeFilePathError):
        _write_tree(scratch, {"../escaped.txt": "x", "kept.txt": "y"})
    assert not (scratch / "kept.txt").exists()
    assert not (scratch / "escaped.txt").exists()
    assert not (tmp_path / "escaped.txt").exists()

    nested = {"id": "t", "grader_cmd": "test -f sub/ok.txt"}
    out = run_command_graded(nested, {"sub/ok.txt": "x"}, sandbox="subprocess")
    assert out["raw"]["grader_exit"] == 0
    assert out["result"]["scalar"] == 1.0
