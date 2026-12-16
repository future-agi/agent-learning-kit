"""Packaging and isolated-venv smoke tests for ``fi.cli`` and ``fi.cli.output``."""

from __future__ import annotations

import importlib.metadata
import os
import pathlib
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile

from typer.testing import CliRunner

from fi.cli.main import _resolve_cli_version, app

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _build_alk_artifacts(out_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    subprocess.run(
        ["uv", "build", str(REPO_ROOT), "--out-dir", str(out_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    wheels = sorted(out_dir.glob("agent_learning_kit-*.whl"))
    sdists = sorted(out_dir.glob("agent_learning_kit-*.tar.gz"))
    assert len(wheels) == 1, f"expected 1 wheel, got {wheels}"
    assert len(sdists) == 1, f"expected 1 sdist, got {sdists}"
    return wheels[0], sdists[0]


def test_wheel_and_sdist_ship_fi_cli_output_and_module_entrypoint() -> None:
    """Ensure build config and .gitignore never strip ``fi/cli/output/`` or ``__main__.py``."""
    with tempfile.TemporaryDirectory(prefix="alk-cli-pkg-") as tmp:
        wheel_path, sdist_path = _build_alk_artifacts(pathlib.Path(tmp) / "dist")

        required_wheel_members = {
            "fi/cli/__init__.py",
            "fi/cli/__main__.py",
            "fi/cli/main.py",
            "fi/cli/output/__init__.py",
            "fi/cli/output/formatters.py",
            "fi/cli/output/reporters.py",
        }
        with zipfile.ZipFile(wheel_path) as zf:
            members = set(zf.namelist())
            missing = sorted(required_wheel_members - members)
            assert not missing, f"built wheel missing required CLI modules: {missing}"
            entry_points_name = next(
                (m for m in members if m.endswith(".dist-info/entry_points.txt")),
                None,
            )
            assert entry_points_name is not None, "wheel missing dist-info/entry_points.txt"
            entry_points = zf.read(entry_points_name).decode("utf-8")
            assert "alk = fi.alk.cli:main" in entry_points
            assert "agent-learn = fi.alk.cli:main" in entry_points

        with tarfile.open(sdist_path, "r:gz") as tf:
            sdist_members = set(tf.getnames())
        for rel in (
            "src/fi/cli/__main__.py",
            "src/fi/cli/output/__init__.py",
            "src/fi/cli/output/formatters.py",
            "src/fi/cli/output/reporters.py",
        ):
            assert any(name == rel or name.endswith("/" + rel) for name in sdist_members), (
                f"built sdist missing {rel}"
            )


def test_fi_cli_specs_and_shim_coinstall_resolve_inside_clean_venv() -> None:
    """Verify ``fi.cli.output`` and ``fi.cli.__main__`` resolve solely from the installed wheel."""
    from scripts.check_fi_namespace_coinstall import build_synthetic_futureagi_wheel

    with tempfile.TemporaryDirectory(prefix="alk-cli-coinstall-") as tmp:
        tmp_path = pathlib.Path(tmp)
        alk_wheel, _ = _build_alk_artifacts(tmp_path / "alk-dist")
        subprocess.run(
            ["uv", "build", str(REPO_ROOT / "packages" / "ai-evaluation"), "--wheel", "--out-dir", str(tmp_path / "shim-dist")],
            check=True,
            capture_output=True,
            text=True,
        )
        shim_wheel = next((tmp_path / "shim-dist").glob("ai_evaluation-*.whl"))
        sdk_dir = tmp_path / "sdk-dist"
        sdk_dir.mkdir()
        sdk_wheel = build_synthetic_futureagi_wheel(sdk_dir)

        orders = [
            [sdk_wheel, alk_wheel, shim_wheel],
            [alk_wheel, shim_wheel, sdk_wheel],
        ]
        for idx, wheels in enumerate(orders):
            venv_dir = tmp_path / f"venv-{idx}"
            empty_cwd = tmp_path / f"empty-cwd-{idx}"
            empty_cwd.mkdir()
            venv.create(venv_dir, with_pip=True)
            py_exe = str(venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))

            subprocess.run(
                [py_exe, "-m", "pip", "install", "--no-deps", "--no-index", *(str(w) for w in wheels)],
                check=True,
                capture_output=True,
                text=True,
            )
            probe = (
                "import pathlib, sysconfig\n"
                "purelib = pathlib.Path(sysconfig.get_paths()['purelib']).resolve()\n"
                "for rel in (\n"
                "    'fi/cli/__init__.py',\n"
                "    'fi/cli/__main__.py',\n"
                "    'fi/cli/main.py',\n"
                "    'fi/cli/output/__init__.py',\n"
                "    'fi/cli/output/formatters.py',\n"
                "    'fi/cli/output/reporters.py',\n"
                "):\n"
                "    target = (purelib / rel).resolve()\n"
                "    assert target.is_file() and target.is_relative_to(purelib), f'missing {rel} under {purelib}'\n"
                "import fi\n"
                "assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'\n"
            )
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            proc = subprocess.run(
                [py_exe, "-I", "-c", probe],
                cwd=str(empty_cwd),
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_cli_version_and_module_entrypoint(monkeypatch) -> None:
    """``--version`` resolves ``agent-learning-kit`` first and ``python -m fi.cli`` invokes main()."""
    def _fake_version(dist_name: str) -> str:
        if dist_name == "agent-learning-kit":
            return "9.9.9"
        raise importlib.metadata.PackageNotFoundError(dist_name)

    monkeypatch.setattr(importlib.metadata, "version", _fake_version)
    assert _resolve_cli_version() == ("agent-learning-kit", "9.9.9")

    runner = CliRunner()
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0, res.output
    assert "agent-learning-kit version 9.9.9" in res.output

    help_res = runner.invoke(app, ["--help"])
    assert help_res.exit_code == 0, help_res.output
    for subcmd in ("init", "run", "list", "validate", "view", "export", "config"):
        assert subcmd in help_res.output

    monkeypatch.setattr(sys, "argv", ["fi.cli", "--version"])
    try:
        runpy.run_module("fi.cli", run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0


def test_installed_wheel_cli_help_and_version_from_empty_cwd() -> None:
    """When dependencies are available from wheel/cache, verify full isolated execution."""
    uv_bin = shutil.which("uv")
    assert uv_bin is not None
    with tempfile.TemporaryDirectory(prefix="alk-cli-e2e-") as tmp:
        tmp_path = pathlib.Path(tmp)
        alk_wheel, _ = _build_alk_artifacts(tmp_path / "dist")
        venv_dir = tmp_path / "venv"
        empty_cwd = tmp_path / "empty-cwd"
        empty_cwd.mkdir()

        subprocess.run([uv_bin, "venv", str(venv_dir), "--python", sys.executable], check=True, capture_output=True, text=True)
        py_exe = str(venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
        alk_exe = str(venv_dir / ("Scripts/alk.exe" if sys.platform == "win32" else "bin/alk"))

        install = subprocess.run(
            [uv_bin, "pip", "install", "--offline", "--python", py_exe, str(alk_wheel)],
            check=False,
            capture_output=True,
            text=True,
        )
        if install.returncode != 0:
            if os.environ.get("ALK_REQUIRE_WHEEL_SMOKE") == "1":
                subprocess.run(
                    [uv_bin, "pip", "install", "--python", py_exe, str(alk_wheel)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            else:
                return

        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        for cmd in (
            [py_exe, "-I", "-c", "from fi.cli.output import format_results, ResultReporter; import fi.cli.main"],
            [py_exe, "-I", "-m", "fi.cli", "--help"],
            [py_exe, "-I", "-m", "fi.cli.main", "--help"],
            [py_exe, "-I", "-m", "fi.cli.main", "--version"],
            [alk_exe, "--help"],
        ):
            proc = subprocess.run(cmd, check=False, cwd=str(empty_cwd), env=env, capture_output=True, text=True)
            assert proc.returncode == 0, f"{cmd} failed: stdout={proc.stdout}\nstderr={proc.stderr}"
            if "--version" in cmd:
                assert "agent-learning-kit version " in proc.stdout
