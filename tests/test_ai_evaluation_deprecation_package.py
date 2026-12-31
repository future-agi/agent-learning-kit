"""Verification for the deprecated ``ai-evaluation`` PyPI compatibility shim."""

from __future__ import annotations

import configparser
import email.parser
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile

from packaging.version import Version

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "packages" / "ai-evaluation"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _build_package(out_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    subprocess.run(
        ["uv", "build", str(PKG_DIR), "--out-dir", str(out_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    wheels = sorted(out_dir.glob("ai_evaluation-*.whl"))
    sdists = sorted(out_dir.glob("ai_evaluation-*.tar.gz"))
    assert len(wheels) == 1, f"expected 1 wheel, got {wheels}"
    assert len(sdists) == 1, f"expected 1 sdist, got {sdists}"
    return wheels[0], sdists[0]


def test_ai_evaluation_wheel_and_sdist_ship_zero_fi_files_and_deprecation_metadata() -> None:
    with tempfile.TemporaryDirectory(prefix="ai-eval-pkg-") as tmp:
        out = pathlib.Path(tmp) / "dist"
        wheel_path, sdist_path = _build_package(out)

        with zipfile.ZipFile(wheel_path) as zf:
            members = zf.namelist()
            fi_members = [m for m in members if m == "fi" or m.startswith("fi/")]
            assert fi_members == [], f"deprecated wheel must ship zero fi/ files: {fi_members}"
            # The only console script is the `fi` retirement notice, which replaces the crashing
            # `fi` of ai-evaluation<=1.1.0. It lives in ai_evaluation, never in fi/.
            entry_points_name = next(
                m for m in members if m.endswith(".dist-info/entry_points.txt")
            )
            entry_points = configparser.ConfigParser()
            entry_points.read_string(zf.read(entry_points_name).decode("utf-8"))
            assert entry_points.sections() == ["console_scripts"]
            assert dict(entry_points["console_scripts"]) == {"fi": "ai_evaluation._fi_cli:main"}
            metadata_name = next(m for m in members if m.endswith(".dist-info/METADATA"))
            raw_meta = zf.read(metadata_name).decode("utf-8")

        parsed = email.parser.Parser().parsestr(raw_meta)
        assert parsed["Name"] == "ai-evaluation"
        assert Version(parsed["Version"]) > Version("1.1.0")
        classifiers = parsed.get_all("Classifier", [])
        assert "Development Status :: 7 - Inactive" in classifiers
        requires = parsed.get_all("Requires-Dist", [])
        assert "agent-learning-kit>=0.3.9" in requires
        extras = set(parsed.get_all("Provides-Extra", []))
        assert {"nli", "embeddings", "feedback", "temporal", "celery", "ray", "all"} <= extras
        body = parsed.get_payload()
        assert "agent-learning-kit" in body and "deprecated" in body.lower()

        with tarfile.open(sdist_path, "r:gz") as tf:
            sdist_members = tf.getnames()
            fi_sdist = [
                m
                for m in sdist_members
                if "/fi/" in f"/{m}/" or "/src/fi/" in f"/{m}/"
            ]
            assert fi_sdist == [], f"deprecated sdist must ship zero fi/ files: {fi_sdist}"


def test_ai_evaluation_imports_deprecation_warning_and_coinstalls_cleanly_with_futureagi() -> None:
    with tempfile.TemporaryDirectory(prefix="ai-eval-coinstall-") as tmp:
        tmp_path = pathlib.Path(tmp)
        shim_wheel, _ = _build_package(tmp_path / "shim-dist")
        subprocess.run(
            ["uv", "build", str(REPO_ROOT), "--wheel", "--out-dir", str(tmp_path / "alk-dist")],
            check=True,
            capture_output=True,
            text=True,
        )
        alk_wheel = next((tmp_path / "alk-dist").glob("agent_learning_kit-*.whl"))

        from scripts.check_fi_namespace_coinstall import build_synthetic_futureagi_wheel

        sdk_dir = tmp_path / "sdk-dist"
        sdk_dir.mkdir()
        sdk_wheel = build_synthetic_futureagi_wheel(sdk_dir)

        venv_dir = tmp_path / "venv"
        venv.create(venv_dir, with_pip=True)
        py_exe = str(venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))

        subprocess.run(
            [
                py_exe,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-index",
                str(sdk_wheel),
                str(alk_wheel),
                str(shim_wheel),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        check_code = (
            "import warnings\n"
            "import fi, fi.client, fi.alk, fi._alk_internal\n"
            "assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'\n"
            "with warnings.catch_warnings(record=True) as caught:\n"
            "    warnings.simplefilter('always', DeprecationWarning)\n"
            "    import ai_evaluation\n"
            "assert ai_evaluation.DEPRECATED_BY == 'agent-learning-kit'\n"
            "assert '--force-reinstall --no-deps agent-learning-kit' in ai_evaluation.MIGRATION_COMMAND\n"
            "assert any(issubclass(w.category, DeprecationWarning) and 'agent-learning-kit' in str(w.message) for w in caught)\n"
        )
        proc = subprocess.run(
            [py_exe, "-I", "-c", check_code],
            check=True,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0


def test_ai_evaluation_fi_script_prints_retirement_notice_without_fi_package() -> None:
    """The stub's `fi` script works with no fi/ files installed (as after an in-place upgrade)."""
    with tempfile.TemporaryDirectory(prefix="ai-eval-fi-notice-") as tmp:
        tmp_path = pathlib.Path(tmp)
        shim_wheel, _ = _build_package(tmp_path / "dist")
        venv_dir = tmp_path / "venv"
        venv.create(venv_dir, with_pip=True)
        bin_dir = venv_dir / ("Scripts" if sys.platform == "win32" else "bin")
        subprocess.run(
            [
                str(bin_dir / "python"), "-m", "pip", "install",
                "--no-deps", "--no-index", str(shim_wheel),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        fi_exe = str(bin_dir / ("fi.exe" if sys.platform == "win32" else "fi"))
        empty_cwd = tmp_path / "empty"
        empty_cwd.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

        def run_fi(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [fi_exe, *args], cwd=empty_cwd, env=env, capture_output=True, text=True, check=False
            )

        info_calls = (
            (), ("--help",), ("-h",), ("--version",), ("-v",), ("run", "--help"), ("init", "--help")
        )
        for args in info_calls:
            proc = run_fi(*args)
            assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
            assert "retired 'ai-evaluation' package" in proc.stdout, (args, proc.stdout)
            assert "--force-reinstall --no-deps agent-learning-kit" in proc.stdout
            assert "Traceback" not in proc.stderr, (args, proc.stderr)

        for args in (("run", "eval.yaml"), ("run", "eval.yaml", "-v")):
            proc = run_fi(*args)
            assert proc.returncode == 1, (args, proc.stdout, proc.stderr)
            assert proc.stdout == ""
            assert "retired 'ai-evaluation' package" in proc.stderr
            assert "Traceback" not in proc.stderr
