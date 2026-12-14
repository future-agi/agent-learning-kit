#!/usr/bin/env python3
"""Verify agent-learning-kit and futureagi co-install cleanly under `fi/`.

Checks:
1. Built `agent-learning-kit` wheel ships no top-level `fi/__init__.py` and no
   modules owned by the `futureagi` platform SDK (`fi/api/`, `fi/utils/`,
   `fi/client.py`, `fi/datasets/`, `fi/prompt/`, `fi/platform/`, `fi/sandbox/`,
   etc.).
2. Built `agent-learning-kit` wheel has zero file-path overlap with a companion
   `futureagi` wheel (either supplied via `--futureagi-wheel` or a synthetic
   PEP-420 compatibility wheel representing `futureagi`'s `fi/` surface).
3. Installing both wheels in a fresh virtualenv in both orders
   (`futureagi` then `agent-learning-kit`, and `agent-learning-kit` then
   `futureagi`), importing from both, and uninstalling one leaves the other's
   `fi/` files and imports intact.
"""

from __future__ import annotations

import argparse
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
            "from .client import FutureAGIClient\n"
            '__all__ = ["FutureAGIClient"]\n'
        ),
        "fi/client.py": (
            "class FutureAGIClient:\n"
            "    marker = 'futureagi-sdk-ok'\n"
        ),
        "fi/api/__init__.py": "API_MARKER = 'futureagi-api-ok'\n",
        "fi/utils/__init__.py": "UTILS_MARKER = 'futureagi-utils-ok'\n",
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


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )


def verify_two_order_coinstall(alk_wheel: pathlib.Path, futureagi_wheel: pathlib.Path) -> None:
    """Install both wheels --no-deps in fresh venvs in both orders, then uninstall each."""
    with tempfile.TemporaryDirectory(prefix="fi-coinstall-") as tmp:
        tmp_path = pathlib.Path(tmp)

        # Order A: futureagi first, then agent-learning-kit; uninstall agent-learning-kit
        venv_a = tmp_path / "venv_a"
        venv.create(venv_a, with_pip=True)
        py_a = str(venv_a / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
        _run([py_a, "-m", "pip", "install", "--no-deps", "--no-index", str(futureagi_wheel)])
        _run([py_a, "-m", "pip", "install", "--no-deps", "--no-index", str(alk_wheel)])
        _run(
            [
                py_a,
                "-I",
                "-c",
                (
                    "import pathlib, fi, fi.client, fi.api, fi.utils, fi._alk_internal; "
                    "assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'; "
                    "assert pathlib.Path(fi.__file__).name == '__init__.py'; "
                    "assert (pathlib.Path(fi.__file__).parent / 'alk' / '__init__.py').is_file()"
                ),
            ]
        )
        _run([py_a, "-m", "pip", "uninstall", "-y", "agent-learning-kit"])
        _run(
            [
                py_a,
                "-I",
                "-c",
                (
                    "import pathlib, fi, fi.client, fi.api, fi.utils; "
                    "assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'; "
                    "assert pathlib.Path(fi.__file__).is_file()"
                ),
            ]
        )

        # Order B: agent-learning-kit first, then futureagi; uninstall futureagi
        venv_b = tmp_path / "venv_b"
        venv.create(venv_b, with_pip=True)
        py_b = str(venv_b / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))
        _run([py_b, "-m", "pip", "install", "--no-deps", "--no-index", str(alk_wheel)])
        _run([py_b, "-m", "pip", "install", "--no-deps", "--no-index", str(futureagi_wheel)])
        _run(
            [
                py_b,
                "-I",
                "-c",
                (
                    "import pathlib, fi, fi.client, fi._alk_internal; "
                    "assert fi.FutureAGIClient.marker == 'futureagi-sdk-ok'; "
                    "assert (pathlib.Path(fi.__file__).parent / 'alk' / '__init__.py').is_file()"
                ),
            ]
        )
        _run([py_b, "-m", "pip", "uninstall", "-y", "futureagi"])
        _run(
            [
                py_b,
                "-I",
                "-c",
                (
                    "import fi, fi._alk_internal; "
                    "assert getattr(fi, '__file__', None) is None; "
                    "assert fi._alk_internal is not None"
                ),
            ]
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--alk-wheel", type=pathlib.Path, required=True, help="Path to built agent_learning_kit wheel")
    parser.add_argument(
        "--futureagi-wheel",
        type=pathlib.Path,
        default=None,
        help="Optional path to a built futureagi wheel (defaults to a synthetic futureagi-shaped wheel)",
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
        verify_two_order_coinstall(alk_wheel, sdk_wheel)

    print(f"FI_NAMESPACE_COINSTALL_OK ({alk_wheel.name})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
