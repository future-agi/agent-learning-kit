"""Tests for bundled quickstart examples packaged inside the wheel."""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from fi.alk._examples import (
    BUNDLED_QUICKSTART_EXAMPLES,
    bundled_example_path,
    resolve_example_path,
)
from fi.alk.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_bundled_example_path_returns_existing_files() -> None:
    for name in BUNDLED_QUICKSTART_EXAMPLES:
        resolved = bundled_example_path(name)
        assert resolved is not None, f"expected bundled example for {name}"
        assert resolved.is_file()
        assert resolved.name == name

    assert bundled_example_path("does_not_exist.json") is None
    assert bundled_example_path("../eval_suite.json") is None


def test_resolve_example_path_prefers_local_file_over_bundled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    local_dir = tmp_path / "examples"
    local_dir.mkdir()
    local_file = local_dir / "eval_suite.json"
    local_file.write_text('{"custom": true}', encoding="utf-8")

    assert resolve_example_path("examples/eval_suite.json") == local_file.resolve()


def test_resolve_example_path_falls_back_to_bundled_in_empty_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in BUNDLED_QUICKSTART_EXAMPLES:
        resolved = resolve_example_path(f"examples/{name}")
        assert resolved.is_file()
        assert resolved.name == name

        resolved_dot = resolve_example_path(f"./examples/{name}")
        assert resolved_dot == resolved

    # Non-bundled or absolute nonexistent paths must still resolve locally so callers fail cleanly.
    missing_rel = resolve_example_path("examples/not_bundled.json")
    assert missing_rel == (tmp_path / "examples" / "not_bundled.json").resolve()
    assert not missing_rel.exists()

    missing_abs = tmp_path / "other" / "examples" / "eval_suite.json"
    assert resolve_example_path(missing_abs) == missing_abs.resolve()
    assert not resolve_example_path(missing_abs).exists()


def test_quickstart_cli_commands_succeed_in_empty_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_LEARNING_RUN_EXAMPLE_KEY", "offline-demo-key")
    monkeypatch.setenv("AGENT_LEARNING_OPTIMIZE_EXAMPLE_KEY", "offline-demo-key")
    monkeypatch.setenv("AGENT_LEARNING_REDTEAM_EXAMPLE_KEY", "offline-demo-key")

    commands = [
        (
            ["eval", "examples/eval_suite.json", "--output", "artifacts/eval.json"],
            "artifacts/eval.json",
            "agent-learning.eval.v1",
        ),
        (
            [
                "run",
                "examples/run_manifest.json",
                "--no-eval",
                "--output",
                "artifacts/run.json",
            ],
            "artifacts/run.json",
            "agent-learning.run.v1",
        ),
        (
            [
                "optimize",
                "examples/optimization_manifest.json",
                "--output",
                "artifacts/optimization.json",
            ],
            "artifacts/optimization.json",
            "agent-learning.optimization.v1",
        ),
        (
            [
                "redteam",
                "examples/redteam_manifest.json",
                "--output",
                "artifacts/redteam.json",
            ],
            "artifacts/redteam.json",
            "agent-learning.redteam.v1",
        ),
    ]

    for argv, rel_output, expected_kind in commands:
        exit_code = main(argv)
        assert exit_code == 0, f"command failed: {argv}"
        output_file = tmp_path / rel_output
        assert output_file.is_file(), f"missing output artifact: {output_file}"
        payload = json.loads(output_file.read_text(encoding="utf-8"))
        assert payload["kind"] == expected_kind


def test_built_wheel_bundles_quickstart_examples_and_preserves_pep420_namespace(
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(dist_dir),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"wheel build failed:\n{proc.stdout}\n{proc.stderr}"

    wheels = list(dist_dir.glob("agent_learning_kit-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert "fi/__init__.py" not in names, "wheel must keep pure PEP 420 fi/ namespace"
        for example_name in BUNDLED_QUICKSTART_EXAMPLES:
            wheel_member = f"fi/alk/_bundled_examples/{example_name}"
            assert wheel_member in names, f"missing bundled example in wheel: {wheel_member}"
            repo_bytes = (REPO_ROOT / "examples" / example_name).read_bytes()
            assert zf.read(wheel_member) == repo_bytes
