"""Regression tests verifying agent-learning-kit and futureagi co-install cleanly under fi/."""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_fi_namespace_coinstall as coinstall


def _build_alk_wheel(out_dir: pathlib.Path) -> pathlib.Path:
    """Build an agent-learning-kit wheel from this checkout (real hatchling/uv if present, else stdlib wheel of src/fi)."""
    try:
        from hatchling.build import build_wheel

        return out_dir / build_wheel(str(out_dir))
    except ImportError:
        pass

    uv_bin = shutil.which("uv")
    if uv_bin:
        proc = subprocess.run(
            [uv_bin, "build", "--wheel", "--out-dir", str(out_dir)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            wheels = list(out_dir.glob("agent_learning_kit-*.whl"))
            if len(wheels) == 1:
                return wheels[0]

    # Pure-stdlib fallback (used in minimal CI jobs without build backends):
    # package the real src/fi/ tree layout into a valid PEP 427 wheel so exact
    # path overlap and two-order pip install/uninstall are always exercised.
    whl = out_dir / "agent_learning_kit-0.0.1-py3-none-any.whl"
    dist_info = "agent_learning_kit-0.0.1.dist-info"
    src_fi = REPO_ROOT / "src" / "fi"
    records: list[str] = []
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_fi.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            arc = "fi/" + path.relative_to(src_fi).as_posix()
            zf.write(path, arc)
            records.append(f"{arc},,")
        meta = (
            "Metadata-Version: 2.1\n"
            "Name: agent-learning-kit\n"
            "Version: 0.0.1\n"
        )
        wheel_txt = (
            "Wheel-Version: 1.0\n"
            "Generator: test_fi_namespace_coinstall\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        )
        zf.writestr(f"{dist_info}/METADATA", meta)
        zf.writestr(f"{dist_info}/WHEEL", wheel_txt)
        records.append(f"{dist_info}/METADATA,,")
        records.append(f"{dist_info}/WHEEL,,")
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", "\n".join(records) + "\n")
    return whl


def _build_real_shaped_futureagi_wheel(out_dir: pathlib.Path) -> pathlib.Path:
    """Create a realistic futureagi wheel without synthetic test markers."""
    whl = out_dir / "futureagi-0.9.1-py3-none-any.whl"
    dist_info = "futureagi-0.9.1.dist-info"
    files = {
        "fi/__init__.py": (
            '__version__ = "0.9.1"\n'
            "from pkgutil import extend_path\n"
            "__path__ = extend_path(__path__, __name__)\n"
            '__all__ = ["__version__", "Client", "datasets", "experiments"]\n'
        ),
        "fi/py.typed": "",
        "fi/platform/__init__.py": "class Client: pass\n",
        "fi/datasets/__init__.py": "DATASET_MARKER = True\n",
        f"{dist_info}/METADATA": "Metadata-Version: 2.1\nName: futureagi\nVersion: 0.9.1\n",
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record_lines = [f"{name},," for name in sorted(files)]
    record_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = "\n".join(record_lines) + "\n"
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return whl


class TestFiNamespaceCoinstall(unittest.TestCase):
    def test_src_fi_has_no_futureagi_owned_paths(self) -> None:
        src_fi = REPO_ROOT / "src" / "fi"
        self.assertTrue(src_fi.is_dir())
        self.assertFalse((src_fi / "__init__.py").exists(), "src/fi/__init__.py must not exist")
        for forbidden in sorted(coinstall.FUTUREAGI_OWNED_FI_TOP_LEVEL):
            self.assertFalse(
                (src_fi / forbidden).exists(),
                f"src/fi/{forbidden} collides with futureagi package ownership",
            )

    def test_checker_rejects_overlapping_fi_init_and_py_typed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fi-conflict-") as tmp:
            tmp_path = pathlib.Path(tmp)
            bad_alk = tmp_path / "agent_learning_kit-0.0.1-py3-none-any.whl"
            with zipfile.ZipFile(bad_alk, "w") as zf:
                zf.writestr("fi/__init__.py", "# conflicting init\n")
                zf.writestr("fi/py.typed", "")
                zf.writestr("fi/alk/__init__.py", "")
            sdk_whl = coinstall.build_synthetic_futureagi_wheel(tmp_path)

            surface_errors = coinstall.check_alk_wheel_surface(bad_alk)
            overlap_errors = coinstall.check_wheel_disjointness(bad_alk, sdk_whl)
            self.assertTrue(any("fi/__init__.py" in err for err in surface_errors))
            self.assertTrue(any("fi/py.typed" in err for err in surface_errors))
            self.assertTrue(any("fi/__init__.py" in err for err in overlap_errors))

    def test_built_wheel_coinstalls_and_uninstalls_cleanly_in_both_orders(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fi-real-wheel-") as tmp:
            alk_wheel = _build_alk_wheel(pathlib.Path(tmp))
            rc = coinstall.main(["--alk-wheel", str(alk_wheel)])
            self.assertEqual(rc, 0)

    def test_checker_supports_real_style_futureagi_wheel_without_synthetic_marker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fi-real-sdk-shape-") as tmp:
            tmp_path = pathlib.Path(tmp)
            alk_wheel = _build_alk_wheel(tmp_path)
            sdk_wheel = _build_real_shaped_futureagi_wheel(tmp_path)
            self.assertFalse(coinstall.is_synthetic_futureagi_wheel(sdk_wheel))
            rc = coinstall.main(["--alk-wheel", str(alk_wheel), "--futureagi-wheel", str(sdk_wheel)])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
