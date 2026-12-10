"""Explicit Python patch versions are interpreter selectors, not binary names."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import _plan_python


@pytest.mark.parametrize("requirements", [False, True])
def test_native_patch_version_runs_without_patch_named_binary(
    tmp_path: Path, requirements: bool
) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv is required to exercise native installation")
    version = ".".join(str(part) for part in sys.version_info[:3])
    (tmp_path / "agent.py").write_text("import sys; print(sys.version.split()[0])\n")
    if requirements:
        (tmp_path / "requirements.txt").write_text("")
    process = _plan_python(
        tmp_path, name="agent", root=tmp_path, entry="agent.py",
        control=True, needs_secrets=False, version=version,
    )
    environment = {
        **os.environ, "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
    }
    for command in process.build_commands:
        subprocess.run(command, cwd=tmp_path, env=environment, check=True, capture_output=True, text=True)
    result = subprocess.run(
        process.run_command, cwd=tmp_path, env=environment,
        check=True, capture_output=True, text=True,
    )
    assert result.stdout.strip() == version


@pytest.mark.parametrize("compatible", [True, False])
def test_native_minor_selector_resolves_source_patch_requirement(
    tmp_path: Path, compatible: bool
) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv is required to exercise native installation")
    major, minor, patch = sys.version_info[:3]
    declared = f"{major}.{minor}"
    requires = f">={declared}.{patch},<{major}.{minor + 1}" if compatible else f">={major}.{minor + 1}"
    (tmp_path / "agent.py").write_text("import sys; print(sys.version.split()[0])\n")
    (tmp_path / "pyproject.toml").write_text(
        f"[project]\nname='agent'\nversion='1'\nrequires-python='{requires}'\n"
    )
    process = _plan_python(
        tmp_path, name="agent", root=tmp_path, entry="agent.py",
        control=True, needs_secrets=False, version=declared,
    )
    result = subprocess.run(
        process.build_commands[0], cwd=tmp_path,
        env={**os.environ, "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
             "UV_CACHE_DIR": str(tmp_path / "uv-cache")},
        capture_output=True, text=True,
    )
    if compatible:
        assert result.returncode == 0, result.stderr
        run = subprocess.run(
            [str(tmp_path / ".venv/bin/python"), "agent.py"], cwd=tmp_path,
            check=True, capture_output=True, text=True,
        )
        assert run.stdout.strip() == f"{declared}.{patch}"
    else:
        assert result.returncode != 0
        assert "No interpreter found" in result.stderr


def test_unlocked_project_installs_when_only_other_python_split_fails(
    tmp_path: Path,
) -> None:
    """Real offline uv: project requires >=3.(minor-1), local wheel requires >=3.minor.

    ``uv sync`` fails universal resolution on the older Python split even when
    ``--python 3.<minor>`` is selected; the fallback installs cleanly into ``.venv``
    for the selected interpreter without modifying source files.
    """
    import zipfile

    if shutil.which("uv") is None:
        pytest.skip("uv is required to exercise native installation")

    major, minor = sys.version_info[:2]
    if minor < 11:
        pytest.skip("requires Python 3.11+ so minor-1 is a valid Python 3.10+ floor")
    older = f"{major}.{minor - 1}"
    current = f"{major}.{minor}"

    # Build a minimal pure-Python wheel requiring >= current Python.
    wheel_path = tmp_path / "newer_dep-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr("newer_dep/__init__.py", "VALUE = 'installed-via-fallback'\n")
        zf.writestr(
            "newer_dep-0.1.0.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: newer-dep\nVersion: 0.1.0\nRequires-Python: >={current}\n",
        )
        zf.writestr(
            "newer_dep-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr("newer_dep-0.1.0.dist-info/RECORD", "")

    project = tmp_path / "app"
    project.mkdir()
    pyproject_text = (
        "[project]\n"
        'name = "split-demo"\n'
        'version = "0.1.0"\n'
        f'requires-python = ">={older}, <{major}.{minor + 2}"\n'
        'dependencies = ["newer-dep==0.1.0"]\n'
        "\n"
        "[tool.uv.sources]\n"
        f'newer-dep = {{ path = "{wheel_path.as_posix()}" }}\n'
    )
    pyproject_path = project / "pyproject.toml"
    pyproject_path.write_text(pyproject_text, encoding="utf-8")
    agent_text = "import newer_dep; print(newer_dep.VALUE)\n"
    (project / "agent.py").write_text(agent_text, encoding="utf-8")

    process = _plan_python(
        project,
        name="agent",
        root=project,
        entry="agent.py",
        control=True,
        needs_secrets=False,
        version=current,
    )
    environment = {
        **os.environ,
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
    }
    build_result = subprocess.run(
        process.build_commands[0],
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_result.returncode == 0, build_result.stderr
    normalized_stderr = " ".join(build_result.stderr.split())
    assert (
        "the resolution failed for other Python versions" in normalized_stderr
        or "includes Python versions that are not supported by your dependencies"
        in normalized_stderr
    ), build_result.stderr
    assert (
        "uv sync: unsatisfiable only for other Python versions; installing for the selected interpreter"
        in build_result.stderr
    )

    run_result = subprocess.run(
        process.run_command,
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    assert run_result.stdout.strip() == "installed-via-fallback"
    # Source files must remain untouched.
    assert pyproject_path.read_text(encoding="utf-8") == pyproject_text
    assert (project / "agent.py").read_text(encoding="utf-8") == agent_text
