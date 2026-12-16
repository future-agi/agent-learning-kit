#!/usr/bin/env python3
"""Verify agent-learning-kit and futureagi co-install cleanly under `fi/`.

Checks:
1. Built `agent-learning-kit` wheel ships no top-level `fi/__init__.py` and no
   modules owned by the `futureagi` platform SDK (`fi/api/`, `fi/utils/`,
   `fi/client.py`, `fi/datasets/`, `fi/prompt/`, `fi/platform/`, `fi/sandbox/`,
   `fi/py.typed`, etc.).
2. Built `agent-learning-kit` wheel has zero file-path overlap with a companion
   `futureagi` wheel (either supplied via `--futureagi-wheel` or a synthetic
   PEP-420 compatibility wheel representing `futureagi`'s `fi/` surface).
3. Installing both wheels in fresh virtualenvs in both orders
   (`futureagi` then `agent-learning-kit`, and `agent-learning-kit` then
   `futureagi`) leaves every installed `fi/` file's SHA-256 digest intact
   (zero overwritten files), keeps imports from both packages working, and
   uninstalling either leaves the remaining package's `fi/` files and imports
   intact.
"""

from __future__ import annotations

import argparse
import hashlib
import pathlib
import subprocess
import sys
import tempfile
import venv
import zipfile

FUTUREAGI_OWNED_FI_TOP_LEVEL = frozenset(
    {
        "__init__.py",
        "_cli",
        "annotations",
        "api",
        "client.py",
        "context",
        "datasets",
        "experiments",
        "fleet",
        "futureagi_async_client.py",
        "futureagi_client.py",
        "gateway",
        "kb",
        "platform",
        "prompt",
        "py.typed",
        "queues",
        "sandbox",
        "skills",
        "telemetry",
        "utils",
    }
)


def wheel_fi_members(wheel_path: pathlib.Path) -> set[str]:
    with zipfile.ZipFile(wheel_path) as zf:
        return {
            name
            for name in zf.namelist()
            if name.startswith("fi/") and not name.endswith("/")
        }


def wheel_fi_hashes(wheel_path: pathlib.Path) -> dict[str, str]:
    """Return `{member_path: sha256_hex}` for every `fi/` file in *wheel_path*."""
    hashes: dict[str, str] = {}
    with zipfile.ZipFile(wheel_path) as zf:
        for name in sorted(zf.namelist()):
            if name.startswith("fi/") and not name.endswith("/"):
                hashes[name] = hashlib.sha256(zf.read(name)).hexdigest()
    return hashes


def is_synthetic_futureagi_wheel(wheel_path: pathlib.Path) -> bool:
    with zipfile.ZipFile(wheel_path) as zf:
        if "fi/client.py" not in zf.namelist():
            return False
        return b"futureagi-sdk-ok" in zf.read("fi/client.py")


def check_alk_wheel_surface(alk_wheel: pathlib.Path) -> list[str]:
    errors: list[str] = []
    members = wheel_fi_members(alk_wheel)
    if not members:
        errors.append(f"{alk_wheel.name}: contains no fi/ members")
        return errors
    if "fi/__init__.py" in members:
        errors.append(f"{alk_wheel.name}: must not ship fi/__init__.py (breaks PEP 420 co-install with futureagi)")
    for member in sorted(members):
        rel = member[len("fi/") :]
        top = rel.split("/", 1)[0]
        if top in FUTUREAGI_OWNED_FI_TOP_LEVEL:
            errors.append(f"{alk_wheel.name}: ships futureagi-owned path {member}")
    return errors


def check_wheel_disjointness(alk_wheel: pathlib.Path, futureagi_wheel: pathlib.Path) -> list[str]:
    alk_members = wheel_fi_members(alk_wheel)
    sdk_members = wheel_fi_members(futureagi_wheel)
    overlap = sorted(alk_members & sdk_members)
    if overlap:
        sample = ", ".join(overlap[:10])
        return [f"overlapping fi/ wheel members ({len(overlap)}): {sample}"]
    return []


def build_synthetic_futureagi_wheel(out_dir: pathlib.Path) -> pathlib.Path:
    """Create a minimal valid wheel matching futureagi's top-level fi/ ownership."""
    whl = out_dir / "futureagi-0.0.1-py3-none-any.whl"
    dist_info = "futureagi-0.0.1.dist-info"
    files = {
        "fi/__init__.py": (
            '"""Minimal futureagi test package."""\n'
            "from pkgutil import extend_path\n"
            "__path__ = extend_path(__path__, __name__)\n"
            "from .client import FutureAGIClient\n"
            '__all__ = ["FutureAGIClient"]\n'
        ),
        "fi/client.py": (
            "class FutureAGIClient:\n"
            "    marker = 'futureagi-sdk-ok'\n"
        ),
        "fi/api/__init__.py": "API_MARKER = 'futureagi-api-ok'\n",
        "fi/utils/__init__.py": "UTILS_MARKER = 'futureagi-utils-ok'\n",
        "fi/py.typed": "",
        f"{dist_info}/METADATA": (
            "Metadata-Version: 2.1\n"
            "Name: futureagi\n"
            "Version: 0.0.1\n"
        ),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: check_fi_namespace_coinstall\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
    }
    record_lines = [f"{name},," for name in sorted(files)]
    record_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = "\n".join(record_lines) + "\n"
    with zipfile.ZipFile(whl, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return whl


def _run(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc.stdout


def _site_packages(py_exe: str) -> pathlib.Path:
    out = _run([py_exe, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"])
    return pathlib.Path(out.strip())


def _assert_installed_fi_integrity(
    site_packages: pathlib.Path,
    expected_hashes: dict[str, str],
    context: str,
) -> None:
    missing: list[str] = []
    corrupted: list[str] = []
    for rel, expected_sha in sorted(expected_hashes.items()):
        target = site_packages / rel
        if not target.is_file():
            missing.append(rel)
            continue
        actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            corrupted.append(f"{rel} (expected {expected_sha[:12]}, got {actual_sha[:12]})")
    if missing or corrupted:
        parts = []
        if missing:
            parts.append(f"missing {len(missing)} file(s): {', '.join(missing[:5])}")
        if corrupted:
            parts.append(f"overwritten/modified {len(corrupted)} file(s): {', '.join(corrupted[:5])}")
        raise AssertionError(f"{context}: {'; '.join(parts)}")


def _assert_removed_fi_files(
    site_packages: pathlib.Path,
    removed_members: set[str],
    context: str,
) -> None:
    lingering = [rel for rel in sorted(removed_members) if (site_packages / rel).exists()]
    if lingering:
        raise AssertionError(
            f"{context}: expected uninstalled files removed, found {len(lingering)}: {', '.join(lingering[:5])}"
        )


def _both_installed_check_code(synthetic: bool, with_deps: bool) -> str:
    common = (
        "import pathlib, fi; "
        "assert pathlib.Path(fi.__file__).name == '__init__.py'; "
        "assert (pathlib.Path(fi.__file__).parent / 'alk' / '__init__.py').is_file(); "
        "assert (pathlib.Path(fi.__file__).parent / '_alk_internal').is_dir(); "
    )
    if synthetic:
        return (
            common
            + "import fi.client, fi.api, fi.utils, fi._alk_internal; "
            + "assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'"
        )
    if with_deps:
        return (
            common
            + "from fi import Client, experiments, datasets; "
            + "import fi.evals, fi.alk, fi._alk_internal, fi.simulate; "
            + "assert callable(Client)"
        )
    return (
        common
        + "assert hasattr(fi, '__version__'); "
        + "assert 'Client' in getattr(fi, '__all__', ())"
    )


def _sdk_only_check_code(synthetic: bool, with_deps: bool) -> str:
    common = "import pathlib, fi; assert pathlib.Path(fi.__file__).is_file(); "
    if synthetic:
        return common + "import fi.client, fi.api, fi.utils; assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'"
    if with_deps:
        return common + "from fi import Client, datasets, experiments; assert callable(Client)"
    return common + "assert hasattr(fi, '__version__')"


def _alk_only_check_code(with_deps: bool) -> str:
    if with_deps:
        return (
            "import fi, fi._alk_internal, fi.alk, fi.evals; "
            "assert getattr(fi, '__file__', None) is None; "
            "assert fi._alk_internal is not None"
        )
    return (
        "import fi, fi._diagnostics; "
        "assert getattr(fi, '__file__', None) is None; "
        "assert hasattr(fi._diagnostics, '__file__')"
    )


def verify_two_order_coinstall(
    alk_wheel: pathlib.Path,
    futureagi_wheel: pathlib.Path,
    *,
    with_deps: bool = False,
) -> None:
    """Install both wheels in fresh venvs in both orders, verify zero overwrites, then uninstall each."""
    alk_hashes = wheel_fi_hashes(alk_wheel)
    sdk_hashes = wheel_fi_hashes(futureagi_wheel)
    if "fi/__init__.py" not in sdk_hashes:
        raise AssertionError(f"{futureagi_wheel.name}: expected fi/__init__.py in futureagi wheel")
    synthetic = is_synthetic_futureagi_wheel(futureagi_wheel)
    install_flags = [] if with_deps else ["--no-deps", "--no-index"]

    with tempfile.TemporaryDirectory(prefix="fi-coinstall-") as tmp:
        tmp_path = pathlib.Path(tmp)

        # Order A: futureagi first, then agent-learning-kit; uninstall agent-learning-kit
        venv_a = tmp_path / "venv_a"
        venv.create(venv_a, with_pip=True)
        py_a = str(venv_a / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
        sp_a = _site_packages(py_a)

        _run([py_a, "-m", "pip", "install", *install_flags, str(futureagi_wheel)])
        _assert_installed_fi_integrity(sp_a, sdk_hashes, "Order A after futureagi install")

        _run([py_a, "-m", "pip", "install", *install_flags, str(alk_wheel)])
        _assert_installed_fi_integrity(sp_a, sdk_hashes, "Order A futureagi files after ALK install")
        _assert_installed_fi_integrity(sp_a, alk_hashes, "Order A ALK files after ALK install")
        _run([py_a, "-I", "-c", _both_installed_check_code(synthetic, with_deps)])
        if with_deps:
            _run([py_a, "-m", "pip", "check"])

        _run([py_a, "-m", "pip", "uninstall", "-y", "agent-learning-kit"])
        _assert_installed_fi_integrity(sp_a, sdk_hashes, "Order A futureagi files after ALK uninstall")
        _assert_removed_fi_files(sp_a, set(alk_hashes), "Order A ALK files after ALK uninstall")
        _run([py_a, "-I", "-c", _sdk_only_check_code(synthetic, with_deps)])

        # Order B: agent-learning-kit first, then futureagi; uninstall futureagi
        venv_b = tmp_path / "venv_b"
        venv.create(venv_b, with_pip=True)
        py_b = str(venv_b / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
        sp_b = _site_packages(py_b)

        _run([py_b, "-m", "pip", "install", *install_flags, str(alk_wheel)])
        _assert_installed_fi_integrity(sp_b, alk_hashes, "Order B after ALK install")

        _run([py_b, "-m", "pip", "install", *install_flags, str(futureagi_wheel)])
        _assert_installed_fi_integrity(sp_b, alk_hashes, "Order B ALK files after futureagi install")
        _assert_installed_fi_integrity(sp_b, sdk_hashes, "Order B futureagi files after futureagi install")
        _run([py_b, "-I", "-c", _both_installed_check_code(synthetic, with_deps)])
        if with_deps:
            _run([py_b, "-m", "pip", "check"])

        _run([py_b, "-m", "pip", "uninstall", "-y", "futureagi"])
        _assert_installed_fi_integrity(sp_b, alk_hashes, "Order B ALK files after futureagi uninstall")
        _assert_removed_fi_files(sp_b, set(sdk_hashes), "Order B futureagi files after futureagi uninstall")
        _run([py_b, "-I", "-c", _alk_only_check_code(with_deps)])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--alk-wheel", type=pathlib.Path, required=True, help="Path to built agent_learning_kit wheel")
    parser.add_argument(
        "--futureagi-wheel",
        type=pathlib.Path,
        default=None,
        help="Optional path to a built futureagi wheel (defaults to a synthetic futureagi-shaped wheel)",
    )
    parser.add_argument(
        "--with-deps",
        action="store_true",
        help="Install wheels with full runtime dependencies and verify full cross-package imports + pip check",
    )
    args = parser.parse_args(argv)

    alk_wheel = args.alk_wheel.resolve()
    if not alk_wheel.is_file():
        print(f"ERROR: wheel not found: {alk_wheel}", file=sys.stderr)
        return 1

    errors = check_alk_wheel_surface(alk_wheel)
    with tempfile.TemporaryDirectory(prefix="fi-wheel-check-") as tmp:
        sdk_wheel = (
            args.futureagi_wheel.resolve()
            if args.futureagi_wheel is not None
            else build_synthetic_futureagi_wheel(pathlib.Path(tmp))
        )
        errors.extend(check_wheel_disjointness(alk_wheel, sdk_wheel))
        if errors:
            for err in errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        verify_two_order_coinstall(alk_wheel, sdk_wheel, with_deps=args.with_deps)

    print(f"FI_NAMESPACE_COINSTALL_OK ({alk_wheel.name})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
