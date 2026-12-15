"""Verification for the deprecated ``ai-evaluation`` PyPI compatibility shim."""

from __future__ import annotations

import email.parser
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
            assert not any(m.endswith("/entry_points.txt") for m in members), (
                "deprecated wheel must not expose conflicting console_scripts (e.g. `fi`)"
            )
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
