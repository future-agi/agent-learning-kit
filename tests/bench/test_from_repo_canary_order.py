"""Regression tests for R5-P2-1 (``ALK_VERIFIER_CANARY_ORDER=first``) and canary hygiene."""

from __future__ import annotations

import ast
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fi.alk.bench.from_repo import RepoTaskRequest, generate_tasks
from fi.alk.bench.runners._shell_exec import _scrubbed_env


def _load_stateful_fixture():
    fixture_path = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "from_repo"
        / "stateful_register.py"
    )
    spec = importlib.util.spec_from_file_location("stateful_register_fixture", fixture_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _create_clean_stateless_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=repo_dir,
            env=env,
            check=True,
            capture_output=True,
        )

    _git("init", "-b", "main")
    (repo_dir / "math_ops.py").write_text(
        "def mul(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_math_ops.py").write_text(
        "from math_ops import mul\n\ndef test_zero():\n    assert mul(0, 0) == 0\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Initial buggy math_ops")

    (repo_dir / "math_ops.py").write_text(
        "def mul(a, b):\n    return a * b\n", encoding="utf-8"
    )
    (repo_dir / "tests" / "test_math_ops.py").write_text(
        "from math_ops import mul\n\n"
        "def test_zero():\n    assert mul(0, 0) == 0\n\n"
        "def test_mul_positive():\n    assert mul(3, 4) == 12\n",
        encoding="utf-8",
    )
    _git("add", ".")
    _git("commit", "-m", "Fix mul() to multiply instead of adding inputs")
    return repo_dir


def test_canary_order_var_absent_from_scrubbed_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(i) ``ALK_VERIFIER_CANARY_ORDER`` must NEVER appear in ``_scrubbed_env()``."""
    monkeypatch.setenv("ALK_VERIFIER_CANARY_ORDER", "first")
    env_default = _scrubbed_env(tmp_path)
    assert "ALK_VERIFIER_CANARY_ORDER" not in env_default

    env_with_extra = _scrubbed_env(
        tmp_path,
        extra={
            "ALK_VERIFIER_CANARY_ORDER": "first",
            "ALK_OTHER_SECRET": "nope",
            "SAFE_VAR": "ok",
        },
    )
    assert "ALK_VERIFIER_CANARY_ORDER" not in env_with_extra
    assert "ALK_OTHER_SECRET" not in env_with_extra
    assert env_with_extra["SAFE_VAR"] == "ok"


def test_harbor_bundle_ast_has_no_writer_of_canary_order() -> None:
    """(ii) Static AST scan of ``harbor_bundle.py`` finds zero writes/references to ``ALK_VERIFIER_CANARY_ORDER``."""
    repo_root = Path(__file__).resolve().parents[2]
    harbor_path = repo_root / "src" / "fi" / "alk" / "bench" / "runners" / "harbor_bundle.py"
    source = harbor_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(harbor_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "ALK_VERIFIER_CANARY_ORDER" not in node.value, (
                f"harbor_bundle.py must never set or reference ALK_VERIFIER_CANARY_ORDER (line {node.lineno})"
            )


def test_emitted_suite_tests_dir_references_canary_order_only_in_test_sh_if(
    tmp_path: Path,
) -> None:
    """(iii) Emitted ``tests/`` dir references ``ALK_VERIFIER_CANARY_ORDER`` ONLY in ``test.sh``'s own ``if``."""
    repo = _create_clean_stateless_repo(tmp_path / "clean_repo")
    out_dir = tmp_path / "clean_out"
    res = generate_tasks(
        RepoTaskRequest(
            repo=str(repo),
            out_dir=out_dir,
            strategy="commit",
            limit=5,
            contrast_runs=1,
            seal=True,
        )
    )
    assert res.emitted == 1
    assert res.sealed is not None
    task_dir = out_dir / "tasks" / res.emitted_task_ids[0]
    tests_dir = task_dir / "tests"

    for fpath in sorted(tests_dir.rglob("*")):
        if not fpath.is_file():
            continue
        text = fpath.read_text(encoding="utf-8", errors="replace")
        matching_lines = [
            line.strip()
            for line in text.splitlines()
            if "ALK_VERIFIER_CANARY_ORDER" in line
        ]
        if fpath.name == "test.sh":
            assert len(matching_lines) == 1
            assert matching_lines[0].startswith("if ")
            assert "ALK_VERIFIER_CANARY_ORDER" in matching_lines[0]
            assert "== 'first':" in matching_lines[0]
        else:
            assert matching_lines == [], f"unexpected reference in {fpath}: {matching_lines}"


def test_stateful_register_dropped_12_of_12_runs(tmp_path: Path) -> None:
    """(iv) 12/12 runs on ``stateful_register.py`` deterministically catch and drop the stateful task."""
    fixture_mod = _load_stateful_fixture()
    repo = fixture_mod.build_stateful_register_repo(tmp_path / "stateful_repo")

    for run_idx in range(12):
        out_dir = tmp_path / f"run_{run_idx:02d}"
        res = generate_tasks(
            RepoTaskRequest(
                repo=str(repo),
                out_dir=out_dir,
                strategy="commit",
                limit=5,
                contrast_runs=1,
                seal=False,
            )
        )
        assert res.emitted == 0, f"run {run_idx}: stateful task leaked past oracle check!"
        assert res.skip_reasons.get("oracle_did_not_pass") == 1, (
            f"run {run_idx}: expected oracle_did_not_pass=1, got {res.skip_reasons}"
        )


def test_emitted_test_sh_canary_order_first_places_both_canaries_at_0_and_1(
    tmp_path: Path,
) -> None:
    """Verify ``ALK_VERIFIER_CANARY_ORDER=first`` runs cleanly on a stateless task and strips the var from pytest."""
    repo = _create_clean_stateless_repo(tmp_path / "stateless_repo")
    out_dir = tmp_path / "stateless_out"
    res = generate_tasks(
        RepoTaskRequest(
            repo=str(repo),
            out_dir=out_dir,
            strategy="commit",
            limit=5,
            contrast_runs=1,
            seal=False,
        )
    )
    assert res.emitted == 1
    task_dir = out_dir / "tasks" / res.emitted_task_ids[0]
    test_sh = task_dir / "tests" / "test.sh"
    patch_file = task_dir / "solution" / "patch.diff"
    env_repo = task_dir / "environment" / "repo"

    ws = tmp_path / "ws"
    repo_dst = ws / "repo"
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    shutil.copytree(env_repo, repo_dst, symlinks=True)
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", str(patch_file)],
        cwd=repo_dst,
        check=True,
    )

    child_env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "ALK_VERIFIER_LOG_DIR": str(logs),
        "PYTHON": sys.executable,
        "ALK_VERIFIER_CANARY_ORDER": "first",
    }
    proc = subprocess.run(
        ["bash", str(test_sh)],
        cwd=ws,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert float((logs / "reward.txt").read_text(encoding="utf-8").strip()) == 1.0

    # Also prove canaries run strictly at positions 0 and 1 when ALK_VERIFIER_CANARY_ORDER=first:
    # instrument math_ops.mul to record caller filenames and verify the env var was stripped.
    order_log = tmp_path / "call_order.txt"
    (repo_dst / "math_ops.py").write_text(
        "import inspect, os\n"
        f"_ORDER_LOG = {str(order_log)!r}\n"
        "def mul(a, b):\n"
        "    assert 'ALK_VERIFIER_CANARY_ORDER' not in os.environ\n"
        "    caller = inspect.stack()[1].filename\n"
        "    with open(_ORDER_LOG, 'a', encoding='utf-8') as fp:\n"
        "        fp.write(os.path.basename(caller) + '\\n')\n"
        "    return a * b\n",
        encoding="utf-8",
    )
    proc2 = subprocess.run(
        ["bash", str(test_sh)],
        cwd=ws,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
    callers = order_log.read_text(encoding="utf-8").splitlines()
    assert len(callers) >= 3
    assert callers[0].startswith("test_case_")
    assert callers[1].startswith("test_case_")
    assert callers[0] != callers[1]
    assert callers[2] == "test_math_ops.py"
