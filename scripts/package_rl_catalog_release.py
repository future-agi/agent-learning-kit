#!/usr/bin/env python3
"""Package sealed commercial RL catalog bundles into deterministic release tarballs.

Produces per-bundle ``rl-catalog-<name>.tar.gz`` archives with normalized tar/gzip
metadata (sorted members, ``mtime=0``, ``uid=0``, ``gid=0``) so SHA-256 digests are
100% reproducible across machines and runs, along with an updated
``catalog_manifest.json`` and ``release_checksums.sha256``.

Non-commercial / BYO-only bundles (``commercial_use=False`` or
``hosted_allowed=False``) are strictly refused from ever receiving an archive or
hosted payload.
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import io
import json
import re
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_DOWNLOAD_URL = (
    "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1/"
)
ARCHIVE_PREFIX = "rl-catalog-"
REQUIRED_BUNDLE_FILES = ("manifest.sha256", "ATTRIBUTION.md")
REQUIRED_BUNDLE_DIRS = ("environment", "suite")
_SAFE_BUNDLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-f]{64})  (.+)$")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_download_url(url: str) -> str:
    cleaned = url.strip()
    if cleaned and not cleaned.endswith("/"):
        cleaned += "/"
    return cleaned


def _validate_bundle_name(name: str) -> str:
    if not _SAFE_BUNDLE_NAME_RE.match(name):
        raise ValueError(f"Unsafe or invalid bundle name: {name!r}")
    return name


def verify_bundle_manifest_sha256(bundle_dir: Path) -> None:
    """Verify every file listed in ``bundle_dir/manifest.sha256`` matches on disk."""
    manifest_file = bundle_dir / "manifest.sha256"
    if not manifest_file.is_file():
        raise FileNotFoundError(f"Missing manifest.sha256 in {bundle_dir}")

    root_resolved = bundle_dir.resolve()
    lines = [
        line.strip()
        for line in manifest_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not lines:
        raise ValueError(f"Empty manifest.sha256 in {bundle_dir}")

    for line in lines:
        match = _SHA256_LINE_RE.match(line)
        if match is None:
            raise ValueError(f"Malformed manifest.sha256 line in {bundle_dir}: {line!r}")
        expected_hex, rel_str = match.group(1), match.group(2)
        rel_path = Path(rel_str)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ValueError(f"Unsafe path in {manifest_file}: {rel_str!r}")
        target = (bundle_dir / rel_path).resolve()
        try:
            target.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError(f"Escaping path in {manifest_file}: {rel_str!r}") from exc
        if not target.is_file() or target.is_symlink():
            raise FileNotFoundError(f"Missing or non-regular file {rel_str!r} in {bundle_dir}")
        actual_hex = _sha256_file(target)
        if actual_hex != expected_hex:
            raise ValueError(
                f"SHA-256 mismatch for {bundle_dir.name}/{rel_str}: "
                f"expected {expected_hex}, got {actual_hex}"
            )


def build_deterministic_tar_gz(bundle_dir: Path, out_path: Path) -> tuple[str, int]:
    """Create a deterministic ``.tar.gz`` of ``bundle_dir`` and return ``(sha256, size)``."""
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"Bundle directory does not exist: {bundle_dir}")

    entries: list[tuple[str, Path]] = []
    for path in bundle_dir.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Refused symlink inside bundle {bundle_dir.name}: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"Refused non-regular file inside bundle {bundle_dir.name}: {path}")
        rel_posix = path.relative_to(bundle_dir).as_posix()
        entries.append((rel_posix, path))

    entries.sort(key=lambda item: item[0])
    if not entries:
        raise ValueError(f"Bundle directory is empty: {bundle_dir}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as raw_file:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_file, mtime=0) as gz_file:
            with tarfile.open(
                fileobj=gz_file,
                mode="w",
                format=tarfile.PAX_FORMAT,
            ) as tar:
                for rel_posix, file_path in entries:
                    data = file_path.read_bytes()
                    info = tarfile.TarInfo(name=rel_posix)
                    info.size = len(data)
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    info.type = tarfile.REGTYPE
                    info.mode = 0o755 if (file_path.stat().st_mode & 0o111) else 0o644
                    tar.addfile(info, io.BytesIO(data))

    return _sha256_file(out_path), out_path.stat().st_size


def _resolve_dist_root(base_dir: Path) -> Path:
    """Resolve the directory directly containing per-bundle subdirectories."""
    if (base_dir / "dist_final").is_dir():
        return base_dir / "dist_final"
    children = [p for p in base_dir.iterdir() if p.name != "__MACOSX"]
    if len(children) == 1 and children[0].is_dir():
        candidate = children[0]
        if (candidate / "catalog_manifest.json").is_file() or any(
            (sub / "manifest.sha256").is_file()
            for sub in candidate.iterdir()
            if sub.is_dir()
        ):
            return candidate
    return base_dir


def _safe_extract_tar(tar_path: Path, dest: Path) -> Path:
    """Safely extract ``tar_path`` into ``dest`` and return the resolved bundle root."""
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    with tarfile.open(tar_path, mode="r:*") as tar:
        for member in tar.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Refused link in dist archive: {member.name}")
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Refused unsafe path in dist archive: {member.name}")
            target = (dest / member_path).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"Refused escaping path in dist archive: {member.name}") from exc
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(extracted.read())
                if member.mode & 0o111:
                    target.chmod(0o755)
            else:
                raise ValueError(f"Refused non-regular entry in dist archive: {member.name}")
    return _resolve_dist_root(dest)


def _load_manifest(manifest_arg: Path | str, dist_root: Path) -> dict[str, Any]:
    candidate = Path(manifest_arg)
    if candidate.is_file():
        resolved = candidate
    elif (dist_root / candidate).is_file():
        resolved = dist_root / candidate
    elif (dist_root.parent / candidate).is_file():
        resolved = dist_root.parent / candidate
    else:
        raise FileNotFoundError(
            f"Could not find manifest {manifest_arg!r} directly or under {dist_root}"
        )
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("bundles"), list):
        raise ValueError(f"Invalid catalog manifest format in {resolved}")
    return data


def _verify_required_bundle_structure(bundle_dir: Path) -> None:
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"Missing sealed bundle directory: {bundle_dir}")
    for filename in REQUIRED_BUNDLE_FILES:
        file_path = bundle_dir / filename
        if not file_path.is_file() or file_path.is_symlink():
            raise FileNotFoundError(f"Bundle {bundle_dir.name!r} missing required file {filename!r}")
    for dirname in REQUIRED_BUNDLE_DIRS:
        dir_path = bundle_dir / dirname
        if not dir_path.is_dir() or dir_path.is_symlink():
            raise FileNotFoundError(
                f"Bundle {bundle_dir.name!r} missing required directory {dirname!r}"
            )
        if not any(p.is_file() for p in dir_path.rglob("*")):
            raise ValueError(f"Bundle {bundle_dir.name!r} directory {dirname!r} contains no files")
    verify_bundle_manifest_sha256(bundle_dir)


def _package_from_root(
    dist_root: Path,
    manifest_arg: Path | str,
    out_dir: Path,
    download_url: str,
) -> dict[str, Any]:
    raw_manifest = _load_manifest(manifest_arg, dist_root)
    out_manifest = copy.deepcopy(raw_manifest)
    out_manifest["download_url"] = _normalize_download_url(download_url)

    # First pass: validate all bundle entries and enforce the hard license gate before writing any outputs.
    seen_names: set[str] = set()
    to_package: list[tuple[dict[str, Any], str]] = []
    for bundle in out_manifest["bundles"]:
        if not isinstance(bundle, dict):
            raise ValueError("Manifest bundle entry must be an object")
        name = _validate_bundle_name(str(bundle.get("name") or ""))
        if name in seen_names:
            raise ValueError(f"Duplicate bundle name in manifest: {name!r}")
        seen_names.add(name)

        commercial_use = bundle.get("commercial_use")
        hosted_allowed = bundle.get("hosted_allowed", True)
        sealed = bundle.get("sealed")
        backed_task_count = int(bundle.get("backed_task_count") or 0)

        # Hard license gate: non-commercial / BYO-only bundles must NEVER receive an archive.
        if commercial_use is not True or hosted_allowed is False:
            if any(k in bundle for k in ("archive", "archive_sha256", "archive_size")):
                raise ValueError(
                    f"Refused non-commercial/BYO bundle {name!r}: must never have archive metadata"
                )
            if (dist_root / name).exists():
                raise ValueError(
                    f"Refused non-commercial/BYO bundle {name!r}: found payload directory in {dist_root}"
                )
            if sealed is True or backed_task_count > 0:
                raise ValueError(
                    f"Refused non-commercial/BYO bundle {name!r}: cannot be marked sealed or hosted"
                )
            continue

        if not (sealed is True and backed_task_count > 0):
            # Commercial but unsealed / 0 backed tasks (e.g. street_geolocation): leave unarchived.
            for key in ("archive", "archive_sha256", "archive_size"):
                bundle.pop(key, None)
            continue

        to_package.append((bundle, name))

    out_dir.mkdir(parents=True, exist_ok=True)
    archives: list[dict[str, Any]] = []
    for bundle, name in to_package:
        bundle_dir = dist_root / name
        _verify_required_bundle_structure(bundle_dir)

        archive_name = f"{ARCHIVE_PREFIX}{name}.tar.gz"
        archive_path = out_dir / archive_name
        archive_sha256, archive_size = build_deterministic_tar_gz(bundle_dir, archive_path)

        bundle["archive"] = archive_name
        bundle["archive_sha256"] = archive_sha256
        bundle["archive_size"] = archive_size
        archives.append(
            {
                "name": name,
                "archive": archive_name,
                "archive_sha256": archive_sha256,
                "archive_size": archive_size,
            }
        )

    # Final safety invariant: zero BYO / non-commercial bundles have archive metadata.
    for bundle in out_manifest["bundles"]:
        if bundle.get("commercial_use") is not True or bundle.get("hosted_allowed") is False:
            if any(k in bundle for k in ("archive", "archive_sha256", "archive_size")):
                raise AssertionError(
                    f"Invariant violated: BYO bundle {bundle.get('name')!r} received archive metadata"
                )

    manifest_out = out_dir / "catalog_manifest.json"
    manifest_out.write_text(
        json.dumps(out_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    manifest_sha256 = _sha256_file(manifest_out)

    checksum_entries = sorted(
        [(item["archive"], item["archive_sha256"]) for item in archives]
        + [("catalog_manifest.json", manifest_sha256)],
        key=lambda pair: pair[0],
    )
    checksums_out = out_dir / "release_checksums.sha256"
    checksums_out.write_text(
        "".join(f"{sha}  {fname}\n" for fname, sha in checksum_entries),
        encoding="utf-8",
    )

    return {
        "out_dir": str(out_dir),
        "manifest_path": str(manifest_out),
        "checksums_path": str(checksums_out),
        "download_url": out_manifest["download_url"],
        "archive_count": len(archives),
        "archives": archives,
    }


def package_release(
    *,
    dist_tar: Path | None = None,
    dist_dir: Path | None = None,
    manifest_path: Path | str = "catalog_manifest.json",
    out_dir: Path,
    download_url: str = DEFAULT_DOWNLOAD_URL,
) -> dict[str, Any]:
    """Package all eligible sealed commercial bundles from ``dist_tar`` or ``dist_dir``."""
    if (dist_tar is None) == (dist_dir is None):
        raise ValueError("Specify exactly one of dist_tar or dist_dir")

    if dist_tar is not None:
        if not dist_tar.is_file():
            raise FileNotFoundError(f"dist tar not found: {dist_tar}")
        with tempfile.TemporaryDirectory(prefix="rl_catalog_pkg_") as tmp:
            dist_root = _safe_extract_tar(dist_tar, Path(tmp))
            return _package_from_root(dist_root, manifest_path, out_dir, download_url)

    assert dist_dir is not None
    if not dist_dir.is_dir():
        raise FileNotFoundError(f"dist directory not found: {dist_dir}")
    dist_root = _resolve_dist_root(dist_dir)
    return _package_from_root(dist_root, manifest_path, out_dir, download_url)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Package sealed commercial RL catalog bundles into deterministic .tar.gz "
            "release assets with updated catalog_manifest.json and release_checksums.sha256."
        )
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--dist-tar",
        type=Path,
        help="Path to dist tar archive (e.g. dist_final_125m.tar).",
    )
    source.add_argument(
        "--dist-dir",
        type=Path,
        help="Path to extracted dist directory (e.g. dist_final/).",
    )
    parser.add_argument(
        "--manifest",
        default="catalog_manifest.json",
        help=(
            "Path to catalog_manifest.json (defaults to catalog_manifest.json, "
            "searched directly and inside the dist source)."
        ),
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Output directory for rl-catalog-<name>.tar.gz, catalog_manifest.json, and release_checksums.sha256.",
    )
    parser.add_argument(
        "--download-url",
        default=DEFAULT_DOWNLOAD_URL,
        help=f"Base release download URL (default: {DEFAULT_DOWNLOAD_URL}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    summary = package_release(
        dist_tar=args.dist_tar,
        dist_dir=args.dist_dir,
        manifest_path=args.manifest,
        out_dir=args.out_dir,
        download_url=args.download_url,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
