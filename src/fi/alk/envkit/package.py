from __future__ import annotations

import hashlib
import json
import re
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Final

from pydantic import ValidationError

from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz
from fi.alk.harness.backends.files import secret_text
from fi.alk.harness.public_material import SECRET_CONTENT_PATTERNS
from fi.alk.harness.releases import _benchmark_release_digest

from .files import (
    STRIPPED_FILE_NAMES,
    FileDecision,
    FileSelection,
    SecretFileError,
    select,
)
from .manifest import (
    MANIFEST_FILENAME,
    EnvPackageManifest,
    ManifestError,
    PackageKind,
    load_manifest,
    load_manifest_toml,
)

__all__ = [
    "ENVIRONMENT_ARCHIVE_FILENAME",
    "LOCK_FILENAME",
    "LOCK_SCHEMA_VERSION",
    "MAX_ARCHIVE_MEMBERS",
    "MAX_PYTHON_WHEEL_UNPACKED_BYTES",
    "MAX_UPLOAD_ARCHIVE_BYTES",
    "PACKAGE_ARCHIVE_FILENAME",
    "LoadedPackage",
    "PackageError",
    "PackageFileRecord",
    "PackageIntegrityError",
    "PackageLock",
    "PackageSizeError",
    "PackedPackage",
    "build_lock",
    "compute_package_digest",
    "pack",
    "parse_lock",
    "read_package",
    "serialize_lock",
    "verify_lock",
    "write_archive",
]

LOCK_FILENAME: Final[str] = "alk-env.lock.json"
LOCK_SCHEMA_VERSION: Final[str] = "futureagi.env-package-lock.v1"
PACKAGE_ARCHIVE_FILENAME: Final[str] = "package.tar.gz"
ENVIRONMENT_ARCHIVE_FILENAME: Final[str] = "environment.tar.gz"

MAX_PYTHON_WHEEL_UNPACKED_BYTES: Final[int] = 64 * 1024 * 1024
MAX_UPLOAD_ARCHIVE_BYTES: Final[int] = 200 * 1024 * 1024
MAX_ARCHIVE_MEMBERS: Final[int] = 20_000

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}$", re.ASCII)
_LOCK_KEYS: Final[frozenset[str]] = frozenset(
    {"schema_version", "digest", "manifest", "files"}
)
_FILE_RECORD_KEYS: Final[frozenset[str]] = frozenset({"path", "sha256", "size"})


class PackageError(ValueError):
    """Base error for environment package locking, packing, and verification."""


class PackageIntegrityError(PackageError):
    """Raised when a lockfile, digest, or archive fails integrity verification."""


class PackageSizeError(PackageError):
    """Raised when a package exceeds unpacked or archive byte limits."""


@dataclass(frozen=True)
class PackageFileRecord:
    path: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
        }


@dataclass(frozen=True)
class PackageLock:
    schema_version: str
    digest: str
    manifest: EnvPackageManifest
    files: tuple[PackageFileRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "digest": self.digest,
            "manifest": _normalized_manifest_dict(self.manifest),
            "files": [record.to_dict() for record in self.files],
        }


@dataclass(frozen=True)
class PackedPackage:
    manifest: EnvPackageManifest
    lock: PackageLock
    package_digest: str
    archive_path: Path
    archive_sha256: str
    lock_path: Path
    selection: FileSelection
    environment_archive_path: Path | None = None
    environment_archive_sha256: str | None = None


@dataclass(frozen=True)
class LoadedPackage:
    manifest: EnvPackageManifest
    lock: PackageLock
    package_digest: str
    archive_sha256: str | None
    files: Mapping[str, bytes]


def _normalized_manifest_dict(manifest: EnvPackageManifest) -> dict[str, Any]:
    return manifest.model_dump(mode="json", by_alias=True, exclude_none=True)


def _validate_safe_member_path(raw_path: str) -> str:
    if not raw_path or any(ord(char) < 32 for char in raw_path):
        raise PackageIntegrityError(f"Unsafe package file path: {raw_path!r}")
    if raw_path.startswith("/") or raw_path.endswith("/") or "\\" in raw_path:
        raise PackageIntegrityError(f"Unsafe package file path: {raw_path!r}")
    parsed = PurePosixPath(raw_path)
    if (
        parsed.is_absolute()
        or not parsed.parts
        or ".." in parsed.parts
        or parsed.as_posix() != raw_path
    ):
        raise PackageIntegrityError(f"Unsafe package file path: {raw_path!r}")
    return raw_path


def _default_unpacked_limit(kind: PackageKind) -> int:
    if kind is PackageKind.PYTHON_WHEEL:
        return MAX_PYTHON_WHEEL_UNPACKED_BYTES
    return MAX_UPLOAD_ARCHIVE_BYTES


def compute_package_digest(lock: PackageLock | Mapping[str, Any]) -> str:
    """Compute the canonical package digest via ``releases._benchmark_release_digest``."""
    payload = lock.to_dict() if isinstance(lock, PackageLock) else lock
    return _benchmark_release_digest(payload)


def build_lock(
    selection: FileSelection,
    manifest: EnvPackageManifest,
) -> PackageLock:
    """Build a canonical PackageLock from selected shipped files and manifest."""
    records: list[PackageFileRecord] = []
    for decision in selection.suite_files:
        if decision.sha256 is None or decision.size is None:
            raw = decision.source_path.read_bytes()
            sha256_hex = hashlib.sha256(raw).hexdigest()
            size = len(raw)
        else:
            sha256_hex = decision.sha256
            size = decision.size
        records.append(
            PackageFileRecord(path=decision.path, sha256=sha256_hex, size=size)
        )
    records.sort(key=lambda record: record.path)

    unsigned_payload: dict[str, Any] = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "manifest": _normalized_manifest_dict(manifest),
        "files": [record.to_dict() for record in records],
    }
    digest = _benchmark_release_digest(unsigned_payload)
    return PackageLock(
        schema_version=LOCK_SCHEMA_VERSION,
        digest=digest,
        manifest=manifest,
        files=tuple(records),
    )


def serialize_lock(lock: PackageLock) -> bytes:
    """Serialize a PackageLock deterministically to UTF-8 JSON bytes."""
    text = json.dumps(lock.to_dict(), indent=2, sort_keys=True) + "\n"
    return text.encode("utf-8")


def parse_lock(raw: Mapping[str, Any]) -> PackageLock:
    """Parse and cryptographically verify a decoded ``alk-env.lock.json`` mapping."""
    if not isinstance(raw, Mapping):
        raise PackageIntegrityError(f"{LOCK_FILENAME} must be a JSON object")
    keys = set(raw.keys())
    if keys != _LOCK_KEYS:
        raise PackageIntegrityError(
            f"{LOCK_FILENAME} keys mismatch: expected {sorted(_LOCK_KEYS)}, got {sorted(keys)}"
        )

    schema_version = raw["schema_version"]
    if schema_version != LOCK_SCHEMA_VERSION:
        raise PackageIntegrityError(
            f"Unsupported lock schema_version {schema_version!r}; expected {LOCK_SCHEMA_VERSION!r}"
        )

    declared_digest = raw["digest"]
    if not isinstance(declared_digest, str) or _DIGEST_RE.fullmatch(declared_digest) is None:
        raise PackageIntegrityError(
            f"Invalid digest format in {LOCK_FILENAME}: {declared_digest!r}"
        )

    raw_manifest = raw["manifest"]
    if not isinstance(raw_manifest, Mapping):
        raise PackageIntegrityError(f"{LOCK_FILENAME} manifest must be an object")
    try:
        manifest = EnvPackageManifest.model_validate(raw_manifest)
    except ValidationError as exc:
        raise PackageIntegrityError(
            f"Invalid manifest in {LOCK_FILENAME}: {exc}"
        ) from exc
    if dict(raw_manifest) != _normalized_manifest_dict(manifest):
        raise PackageIntegrityError(
            f"{LOCK_FILENAME} manifest is not in canonical normalised form"
        )

    raw_files = raw["files"]
    if not isinstance(raw_files, list):
        raise PackageIntegrityError(f"{LOCK_FILENAME} files must be a list")

    records: list[PackageFileRecord] = []
    previous_path: str | None = None
    for item in raw_files:
        if not isinstance(item, Mapping) or set(item.keys()) != _FILE_RECORD_KEYS:
            raise PackageIntegrityError(
                f"Invalid file record in {LOCK_FILENAME}: {item!r}"
            )
        rel_path = item["path"]
        sha256_hex = item["sha256"]
        size = item["size"]
        if not isinstance(rel_path, str):
            raise PackageIntegrityError(f"File record path must be a string: {rel_path!r}")
        _validate_safe_member_path(rel_path)
        if rel_path == LOCK_FILENAME:
            raise PackageIntegrityError(
                f"{LOCK_FILENAME} must not list itself in files"
            )
        if previous_path is not None and rel_path <= previous_path:
            raise PackageIntegrityError(
                f"{LOCK_FILENAME} files must be strictly sorted and unique around {rel_path!r}"
            )
        previous_path = rel_path
        if not isinstance(sha256_hex, str) or _SHA256_HEX_RE.fullmatch(sha256_hex) is None:
            raise PackageIntegrityError(
                f"Invalid sha256 for {rel_path!r} in {LOCK_FILENAME}"
            )
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise PackageIntegrityError(
                f"Invalid size for {rel_path!r} in {LOCK_FILENAME}"
            )
        records.append(PackageFileRecord(path=rel_path, sha256=sha256_hex, size=size))

    computed_digest = _benchmark_release_digest(raw)
    if computed_digest != declared_digest:
        raise PackageIntegrityError(
            f"{LOCK_FILENAME} digest mismatch: declared {declared_digest}, computed {computed_digest}"
        )

    return PackageLock(
        schema_version=LOCK_SCHEMA_VERSION,
        digest=declared_digest,
        manifest=manifest,
        files=tuple(records),
    )


def write_archive(
    files: Sequence[FileDecision],
    archive_path: str | Path,
    *,
    extra_files: Mapping[str, bytes] | None = None,
) -> str:
    """Write a reproducible ``.tar.gz`` archive for selected files via ``_write_reproducible_tar_gz``."""
    payload: dict[str, bytes] = {
        decision.path: decision.source_path.read_bytes() for decision in files
    }
    if extra_files:
        for rel_path, data in extra_files.items():
            _validate_safe_member_path(rel_path)
            payload[rel_path] = data
    return _write_reproducible_tar_gz(Path(archive_path), payload)


def pack(
    root: str | Path,
    output_dir: str | Path,
    *,
    manifest: EnvPackageManifest | None = None,
    include_environment_archive: bool = True,
    refuse_secret_names: bool = False,
    max_unpacked_bytes: int | None = None,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
) -> PackedPackage:
    """Select files, write ``alk-env.lock.json``, and build reproducible archive(s)."""
    root_path = Path(root)
    if not root_path.exists():
        raise FileNotFoundError(f"Package directory not found: {root_path}")
    if not root_path.is_dir():
        raise NotADirectoryError(f"Package root is not a directory: {root_path}")
    resolved_root = root_path.resolve()
    resolved_output = Path(output_dir).resolve()

    disk_manifest = load_manifest(resolved_root)
    if manifest is None:
        active_manifest = disk_manifest
    else:
        if _normalized_manifest_dict(manifest) != _normalized_manifest_dict(disk_manifest):
            raise PackageIntegrityError(
                f"Provided manifest disagrees with {MANIFEST_FILENAME} in {resolved_root}"
            )
        active_manifest = manifest

    exclude_paths: list[Path] = []
    if resolved_output == resolved_root:
        exclude_paths.extend(
            (
                resolved_output / PACKAGE_ARCHIVE_FILENAME,
                resolved_output / ENVIRONMENT_ARCHIVE_FILENAME,
            )
        )
    elif resolved_output.is_relative_to(resolved_root):
        exclude_paths.append(resolved_output)

    selection = select(
        resolved_root,
        active_manifest,
        refuse_secret_names=refuse_secret_names,
        exclude_paths=exclude_paths,
    )

    member_count = len(selection.suite_files) + 1
    if member_count > MAX_ARCHIVE_MEMBERS:
        raise PackageSizeError(
            f"Package file count ({member_count}) exceeds limit ({MAX_ARCHIVE_MEMBERS})"
        )

    unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else _default_unpacked_limit(active_manifest.kind)
    )
    total_unpacked = sum(
        decision.size if decision.size is not None else decision.source_path.stat().st_size
        for decision in selection.suite_files
    )
    if total_unpacked > unpacked_limit:
        raise PackageSizeError(
            f"Unpacked package size ({total_unpacked} bytes) exceeds limit ({unpacked_limit} bytes)"
        )

    lock = build_lock(selection, active_manifest)
    lock_bytes = serialize_lock(lock)

    resolved_output.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_output / LOCK_FILENAME
    archive_path = resolved_output / PACKAGE_ARCHIVE_FILENAME

    archive_sha256 = write_archive(
        selection.suite_files,
        archive_path,
        extra_files={LOCK_FILENAME: lock_bytes},
    )
    archive_size = archive_path.stat().st_size
    if archive_size > max_archive_bytes:
        archive_path.unlink(missing_ok=True)
        raise PackageSizeError(
            f"Compressed archive size ({archive_size} bytes) exceeds limit ({max_archive_bytes} bytes)"
        )

    lock_path.write_bytes(lock_bytes)

    env_archive_path: Path | None = None
    env_archive_sha256: str | None = None
    if include_environment_archive:
        env_archive_path = resolved_output / ENVIRONMENT_ARCHIVE_FILENAME
        env_archive_sha256 = write_archive(
            selection.environment_files,
            env_archive_path,
        )

    return PackedPackage(
        manifest=active_manifest,
        lock=lock,
        package_digest=lock.digest,
        archive_path=archive_path,
        archive_sha256=archive_sha256,
        lock_path=lock_path,
        selection=selection,
        environment_archive_path=env_archive_path,
        environment_archive_sha256=env_archive_sha256,
    )


def _check_manifest_parity(
    manifest_toml_bytes: bytes,
    lock: PackageLock,
) -> None:
    try:
        toml_text = manifest_toml_bytes.decode("utf-8")
        parsed = load_manifest_toml(toml_text)
    except (UnicodeDecodeError, ManifestError, ValidationError) as exc:
        raise PackageIntegrityError(
            f"Invalid {MANIFEST_FILENAME} in package: {exc}"
        ) from exc
    if _normalized_manifest_dict(parsed) != _normalized_manifest_dict(lock.manifest):
        raise PackageIntegrityError(
            f"{LOCK_FILENAME} manifest does not match {MANIFEST_FILENAME}"
        )


def verify_lock(
    root: str | Path,
    *,
    lock_path: str | Path | None = None,
    expected_digest: str | None = None,
    refuse_secret_names: bool = False,
) -> PackageLock:
    """Verify a directory tree against ``alk-env.lock.json`` and its digest."""
    resolved_root = Path(root).resolve()
    target_lock = Path(lock_path) if lock_path is not None else resolved_root / LOCK_FILENAME
    if not target_lock.is_file():
        raise PackageIntegrityError(f"Lock file not found: {target_lock}")
    try:
        raw_lock = json.loads(target_lock.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PackageIntegrityError(
            f"Could not parse {LOCK_FILENAME}: {exc}"
        ) from exc

    lock = parse_lock(raw_lock)
    if expected_digest is not None and lock.digest != expected_digest:
        raise PackageIntegrityError(
            f"Package digest mismatch: expected {expected_digest}, got {lock.digest}"
        )

    manifest_file = resolved_root / MANIFEST_FILENAME
    if not manifest_file.is_file():
        raise PackageIntegrityError(
            f"Missing {MANIFEST_FILENAME} in package directory {resolved_root}"
        )
    _check_manifest_parity(manifest_file.read_bytes(), lock)

    selection = select(
        resolved_root,
        lock.manifest,
        refuse_secret_names=refuse_secret_names,
    )

    locked_by_path = {record.path: record for record in lock.files}
    actual_by_path = {decision.path: decision for decision in selection.suite_files}

    missing = sorted(set(locked_by_path) - set(actual_by_path))
    if missing:
        raise PackageIntegrityError(
            f"Package is missing locked file(s): {', '.join(missing)}"
        )
    unexpected = sorted(set(actual_by_path) - set(locked_by_path))
    if unexpected:
        raise PackageIntegrityError(
            f"Package contains unlisted file(s): {', '.join(unexpected)}"
        )

    for rel_path, record in locked_by_path.items():
        decision = actual_by_path[rel_path]
        if decision.size != record.size or decision.sha256 != record.sha256:
            raise PackageIntegrityError(
                f"File checksum mismatch for {rel_path!r}"
            )

    return lock


def _read_bounded_member(
    stream: Any,
    *,
    remaining_budget: int,
    member_name: str,
    limit_bytes: int,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > remaining_budget:
            raise PackageSizeError(
                f"Archive exceeds maximum unpacked size ({limit_bytes} bytes) "
                f"while reading {member_name!r}"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _read_package_archive(
    archive_path: Path,
    *,
    expected_digest: str | None,
    expected_archive_sha256: str | None,
    max_members: int,
    max_unpacked_bytes: int | None,
    max_archive_bytes: int,
) -> LoadedPackage:
    archive_size = archive_path.stat().st_size
    if archive_size > max_archive_bytes:
        raise PackageSizeError(
            f"Archive size ({archive_size} bytes) exceeds limit ({max_archive_bytes} bytes)"
        )
    archive_bytes = archive_path.read_bytes()
    actual_archive_sha256 = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
    if (
        expected_archive_sha256 is not None
        and actual_archive_sha256 != expected_archive_sha256
    ):
        raise PackageIntegrityError(
            f"Archive sha256 mismatch: expected {expected_archive_sha256}, "
            f"got {actual_archive_sha256}"
        )

    initial_unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else MAX_UPLOAD_ARCHIVE_BYTES
    )
    entries: dict[str, bytes] = {}
    total_read = 0

    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            members = tf.getmembers()
            if len(members) > max_members:
                raise PackageSizeError(
                    f"Archive member count ({len(members)}) exceeds limit ({max_members})"
                )
            for member in members:
                if member.issym() or member.islnk():
                    raise PackageIntegrityError(
                        f"Archive member {member.name!r} is a symlink or hardlink"
                    )
                if (
                    member.isdev()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise PackageIntegrityError(
                        f"Archive member {member.name!r} is a device or FIFO"
                    )
                if member.isdir():
                    raw_dir = member.name.rstrip("/")
                    if raw_dir:
                        _validate_safe_member_path(raw_dir)
                    continue
                if not member.isreg():
                    raise PackageIntegrityError(
                        f"Archive member {member.name!r} has unsupported entry type"
                    )
                rel_path = _validate_safe_member_path(member.name)
                if rel_path in entries:
                    raise PackageIntegrityError(
                        f"Archive contains duplicate member {rel_path!r}"
                    )
                if member.size < 0 or total_read + member.size > initial_unpacked_limit:
                    raise PackageSizeError(
                        f"Archive exceeds maximum unpacked size ({initial_unpacked_limit} bytes)"
                    )
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise PackageIntegrityError(
                        f"Failed to read archive member {rel_path!r}"
                    )
                with extracted:
                    data = _read_bounded_member(
                        extracted,
                        remaining_budget=initial_unpacked_limit - total_read,
                        member_name=rel_path,
                        limit_bytes=initial_unpacked_limit,
                    )
                total_read += len(data)
                entries[rel_path] = data
    except (PackageError, SecretFileError):
        raise
    except (tarfile.TarError, OSError) as exc:
        raise PackageIntegrityError(
            f"Could not read package archive {archive_path}: {exc}"
        ) from exc

    lock_bytes = entries.pop(LOCK_FILENAME, None)
    if lock_bytes is None:
        raise PackageIntegrityError(
            f"Archive is missing required {LOCK_FILENAME}"
        )
    try:
        raw_lock = json.loads(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageIntegrityError(
            f"Invalid JSON in {LOCK_FILENAME}: {exc}"
        ) from exc

    lock = parse_lock(raw_lock)
    if expected_digest is not None and lock.digest != expected_digest:
        raise PackageIntegrityError(
            f"Package digest mismatch: expected {expected_digest}, got {lock.digest}"
        )

    effective_unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else _default_unpacked_limit(lock.manifest.kind)
    )
    shipped_bytes_total = sum(len(data) for data in entries.values())
    if shipped_bytes_total > effective_unpacked_limit:
        raise PackageSizeError(
            f"Unpacked package size ({shipped_bytes_total} bytes) exceeds limit "
            f"({effective_unpacked_limit} bytes)"
        )

    manifest_bytes = entries.get(MANIFEST_FILENAME)
    if manifest_bytes is None:
        raise PackageIntegrityError(
            f"Archive is missing required {MANIFEST_FILENAME}"
        )
    _check_manifest_parity(manifest_bytes, lock)

    locked_by_path = {record.path: record for record in lock.files}
    missing = sorted(set(locked_by_path) - set(entries))
    if missing:
        raise PackageIntegrityError(
            f"Archive is missing locked file(s): {', '.join(missing)}"
        )
    unexpected = sorted(set(entries) - set(locked_by_path))
    if unexpected:
        raise PackageIntegrityError(
            f"Archive contains unlisted file(s): {', '.join(unexpected)}"
        )

    for rel_path, record in locked_by_path.items():
        if secret_text(rel_path):
            raise SecretFileError(
                f"Secret file is not allowed in package archive: {rel_path!r}",
                path=rel_path,
            )
        if PurePosixPath(rel_path).name in STRIPPED_FILE_NAMES:
            raise PackageIntegrityError(
                f"Stripped artifact is not allowed in package archive: {rel_path!r}"
            )
        data = entries[rel_path]
        if len(data) != record.size or hashlib.sha256(data).hexdigest() != record.sha256:
            raise PackageIntegrityError(
                f"File checksum mismatch for {rel_path!r}"
            )
        if any(pattern.search(data) for pattern in SECRET_CONTENT_PATTERNS):
            raise SecretFileError(
                f"Secret material detected in file {rel_path!r}; remove it before packaging",
                path=rel_path,
            )

    return LoadedPackage(
        manifest=lock.manifest,
        lock=lock,
        package_digest=lock.digest,
        archive_sha256=actual_archive_sha256,
        files=MappingProxyType(entries),
    )


def read_package(
    source: str | Path,
    *,
    expected_digest: str | None = None,
    expected_archive_sha256: str | None = None,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_unpacked_bytes: int | None = None,
    max_archive_bytes: int = MAX_UPLOAD_ARCHIVE_BYTES,
) -> LoadedPackage:
    """Read and verify a packed ``.tar.gz`` archive or unpacked package directory."""
    source_path = Path(source)
    if not source_path.exists():
        raise FileNotFoundError(f"Package source not found: {source_path}")

    if source_path.is_file():
        return _read_package_archive(
            source_path,
            expected_digest=expected_digest,
            expected_archive_sha256=expected_archive_sha256,
            max_members=max_members,
            max_unpacked_bytes=max_unpacked_bytes,
            max_archive_bytes=max_archive_bytes,
        )

    if not source_path.is_dir():
        raise PackageIntegrityError(
            f"Package source must be an archive file or directory: {source_path}"
        )
    if expected_archive_sha256 is not None:
        raise PackageIntegrityError(
            "expected_archive_sha256 cannot be verified on an unpacked directory"
        )

    lock = verify_lock(source_path, expected_digest=expected_digest)
    unpacked_limit = (
        max_unpacked_bytes
        if max_unpacked_bytes is not None
        else _default_unpacked_limit(lock.manifest.kind)
    )
    total_size = sum(record.size for record in lock.files)
    if total_size > unpacked_limit:
        raise PackageSizeError(
            f"Unpacked package size ({total_size} bytes) exceeds limit ({unpacked_limit} bytes)"
        )
    loaded_files = {
        record.path: (source_path / record.path).read_bytes()
        for record in lock.files
    }
    return LoadedPackage(
        manifest=lock.manifest,
        lock=lock,
        package_digest=lock.digest,
        archive_sha256=None,
        files=MappingProxyType(loaded_files),
    )
