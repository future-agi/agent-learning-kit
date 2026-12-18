"""Unit tests for Python dependency manifest planning and runtime isolation."""

from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.bundle_author_v2 import BundleAuthorError, _plan_python
from fi.alk.harness.failure_reasons import ReasonCode, RepairOwner
from fi.alk.harness.generated_runtime import GeneratedRuntimeError, _python_install


def _plan(repo: Path, *, entry: str = "agent.py"):
    return _plan_python(
        source=repo,
        root=repo,
        name="agent",
        entry=entry,
        control=True,
        needs_secrets=False,
        port=None,
        environment={},
        depends_on=[],
        version="",
        extras=None,
        install="",
        requirements_files=None,
        run_override=None,
    )


def test_tooling_only_pyproject_uses_requirements_txt(tmp_path: Path) -> None:
    """A tooling-only pyproject.toml (e.g. ruff/pytest) must not shadow requirements.txt."""
    (tmp_path / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff]\nline-length = 100\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("httpx>=0.27\n", encoding="utf-8")

    process = _plan(tmp_path)
    flat = [" ".join(cmd) for cmd in process.build_commands]
    assert any("--requirement requirements.txt" in cmd for cmd in flat), flat
    assert not any("uv sync" in cmd for cmd in flat), flat
    assert process.run_command == [".venv/bin/python", "agent.py"]


def test_poetry_only_pyproject_with_poetry_lock_exports_into_venv(
    tmp_path: Path,
) -> None:
    """Poetry-only pyproject.toml + poetry.lock installs locked deps into .venv without empty uv sync."""
    (tmp_path / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.poetry]\nname = "demo-app"\nversion = "0.1.0"\npackage-mode = false\n\n'
        '[tool.poetry.dependencies]\npython = "^3.12"\nhttpx = "^0.27"\n',
        encoding="utf-8",
    )
    (tmp_path / "poetry.lock").write_text("# poetry lock\n", encoding="utf-8")

    process = _plan(tmp_path)
    flat = [" ".join(cmd) for cmd in process.build_commands]
    assert any("poetry export" in cmd for cmd in flat), flat
    assert any(
        "poetry-requirements.txt" in cmd and "pip install" in cmd for cmd in flat
    ), flat
    assert not any("uv sync" in cmd for cmd in flat), flat
    assert process.run_command == [".venv/bin/python", "agent.py"]


def test_setup_cfg_only_installs_into_venv(tmp_path: Path) -> None:
    """A setup.cfg-only Python project installs via pip into an isolated .venv."""
    (tmp_path / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "setup.cfg").write_text(
        "[metadata]\nname = demo\nversion = 0.1.0\n\n[options]\ninstall_requires =\n    httpx\n",
        encoding="utf-8",
    )

    process = _plan(tmp_path)
    flat = [" ".join(cmd) for cmd in process.build_commands]
    assert any("venv .venv" in cmd for cmd in flat), flat
    assert any("pip install" in cmd and "-e ." in cmd for cmd in flat), flat
    assert process.run_command == [".venv/bin/python", "agent.py"]

    manifest, strategy, install, extras = _python_install(
        tmp_path, None, ["python", "agent.py"]
    )
    assert manifest == "setup.cfg"
    assert strategy == "pip-setup-project-unlocked"
    assert install == ["RUN pip install --no-cache-dir ."]
    assert extras == []


def test_pipfile_only_is_refused_by_name(tmp_path: Path) -> None:
    """A Pipfile-only repo fails fast with an unsupported-manifest error naming Pipfile."""
    (tmp_path / "agent.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "Pipfile").write_text('[packages]\nhttpx = "*"\n', encoding="utf-8")

    with pytest.raises(BundleAuthorError) as exc_info:
        _plan(tmp_path)
    assert "Pipfile" in str(exc_info.value)
    assert exc_info.value.reason is not None
    assert exc_info.value.reason.code == ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED
    assert exc_info.value.reason.owner == RepairOwner.UNSUPPORTED

    with pytest.raises(GeneratedRuntimeError) as rt_exc:
        _python_install(tmp_path, None, ["python", "agent.py"])
    assert "Pipfile" in str(rt_exc.value)


def test_no_manifest_repo_creates_isolated_venv_instead_of_ambient_python(
    tmp_path: Path,
) -> None:
    """A Python repo with no manifest still creates .venv instead of running bare ambient python."""
    (tmp_path / "agent.py").write_text("print('ok')\n", encoding="utf-8")

    process = _plan(tmp_path)
    assert process.build_commands, "expected isolated .venv creation build command"
    assert any(".venv" in cmd for cmd in process.build_commands)
    assert process.run_command == [".venv/bin/python", "agent.py"]
