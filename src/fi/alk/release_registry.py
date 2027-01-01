"""Opt-in private/team/org/public environment release publishing and versioned side-by-side install."""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fi.alk.envkit import files as envkit_files
from fi.alk.envkit import manifest as envkit_manifest
from fi.alk.envkit import refs as envkit_refs

AGENT_LEARNING_RELEASE_REGISTRY_KIND = "agent-learning.release-registry.v1"

ALLOWED_VISIBILITIES = ("private", "team", "org", "public")

_STORED_VERSION_RE = re.compile(
    r"^([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?\Z",
    re.ASCII,
)


def _stored_version_sort_key(
    version: str,
) -> tuple[int, int, int, int, int, tuple[tuple[int, int, str], ...], str]:
    normalized_version = version.strip()
    match = _STORED_VERSION_RE.match(normalized_version)
    if match is None:
        return (0, 0, 0, 0, 0, (), normalized_version)
    major_text, minor_text, patch_text, prerelease_text = match.groups()
    is_release = 1 if prerelease_text is None else 0
    prerelease_parts = (
        ()
        if prerelease_text is None
        else tuple(
            (0, int(identifier), "") if identifier.isdigit() else (1, 0, identifier)
            for identifier in prerelease_text.split(".")
        )
    )
    return (
        1,
        int(major_text),
        int(minor_text),
        int(patch_text),
        is_release,
        prerelease_parts,
        normalized_version,
    )


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _normalize_owner(owner: str) -> str:
    if not isinstance(owner, str):
        raise envkit_refs.RefError("Invalid owner: expected a string.")
    return envkit_refs.validate_handle(owner.removeprefix("@"), label="owner")


def parse_versioned_ref(spec: str) -> tuple[str, str, str]:
    """Parse '[@]owner/name@version' into (owner, name, version)."""
    return envkit_refs.parse_versioned_ref(spec)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_deterministic_tar_gz(source_dir: Path, archive_path: Path) -> int:
    source = source_dir.resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"Environment source directory not found: {source}")
    manifest_path = source / envkit_manifest.MANIFEST_FILENAME
    if manifest_path.is_symlink():
        raise envkit_files.SymlinkError(
            f"Symlink is not allowed in package: {envkit_manifest.MANIFEST_FILENAME!r}",
            path=envkit_manifest.MANIFEST_FILENAME,
        )
    manifest: envkit_manifest.EnvPackageManifest | None
    if manifest_path.exists():
        if not manifest_path.is_file():
            raise envkit_manifest.ManifestError(
                f"{envkit_manifest.MANIFEST_FILENAME} must be a regular file."
            )
        manifest = envkit_manifest.load_manifest(manifest_path)
    else:
        manifest = None
    selection = envkit_files.select(source, manifest)
    selected_files = selection.environment_files
    if not selected_files:
        raise ValueError(
            f"Environment source directory has no publishable files: {source}"
        )
    payload = {
        decision.path: decision.source_path.read_bytes()
        for decision in selected_files
    }
    # Lazy: bench pulls in the harness, which the offline doctor must not import.
    from fi.alk.bench.tau_world_sealing import _write_reproducible_tar_gz

    _write_reproducible_tar_gz(archive_path, payload)
    return len(selected_files)


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> list[str]:
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with tarfile.open(archive_path, mode="r:gz") as tar:
        for member in tar.getmembers():
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"Refusing unsafe tar entry: {member.name!r}")
            target = (dest / member.name).resolve()
            if not (target == dest or dest in target.parents):
                raise ValueError(f"Refusing path-traversal tar entry: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            fh = tar.extractfile(member)
            if fh is None:
                continue
            target.write_bytes(fh.read())
            extracted.append(member.name)
    return extracted


def _can_view(
    manifest: Mapping[str, Any],
    *,
    viewer_owner: str | None = None,
    viewer_team: str | None = None,
    viewer_org: str | None = None,
) -> bool:
    visibility = str(manifest.get("visibility") or "private")
    if visibility == "public":
        return True
    if (
        viewer_owner
        and viewer_owner.strip().removeprefix("@").lower() == manifest.get("owner")
    ):
        return True
    if visibility == "org":
        org = manifest.get("org") or manifest.get("owner")
        return bool(
            viewer_org
            and viewer_org.strip().removeprefix("@").lower() == str(org).lower()
        )
    if visibility == "team":
        team = manifest.get("team")
        return bool(
            team
            and viewer_team
            and viewer_team.strip().lower() == str(team).lower()
        )
    return False


def publish_environment_release(
    source_dir: str | Path,
    *,
    owner: str,
    name: str,
    version: str,
    registry_dir: str | Path,
    visibility: str = "private",
    org: str | None = None,
    team: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish an immutable versioned environment archive (private by default)."""
    owner_clean = _normalize_owner(owner)
    name_clean = envkit_refs.validate_name(name, label="environment name")
    version_clean = envkit_refs.parse_semver(version).canonical
    vis = visibility.strip().lower()
    if vis not in ALLOWED_VISIBILITIES:
        raise ValueError(
            f"Invalid visibility {visibility!r}; expected one of {ALLOWED_VISIBILITIES}."
        )
    if vis == "team" and not team:
        raise ValueError("team visibility requires --team.")

    reg = Path(registry_dir).expanduser().resolve()
    version_dir = reg / owner_clean / name_clean / version_clean
    manifest_path = version_dir / "manifest.json"
    archive_path = version_dir / "release.tar.gz"
    if manifest_path.exists() or archive_path.exists():
        raise FileExistsError(
            f"Immutable release {owner_clean}/{name_clean}@{version_clean} already exists; bump the version to publish a new build."
        )

    file_count = _build_deterministic_tar_gz(Path(source_dir), archive_path)
    digest = _sha256_file(archive_path)
    org_clean = (
        org.strip().removeprefix("@").lower()
        if org and org.strip()
        else owner_clean
    )
    manifest: dict[str, Any] = {
        "kind": AGENT_LEARNING_RELEASE_REGISTRY_KIND,
        "ref": f"{owner_clean}/{name_clean}@{version_clean}",
        "owner": owner_clean,
        "name": name_clean,
        "version": version_clean,
        "visibility": vis,
        "org": org_clean,
        "team": team.strip().lower() if team else None,
        "sha256": digest,
        "file_count": file_count,
        "archive": str(archive_path),
        "published_at": _now_iso(),
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def list_environment_versions(
    owner: str,
    name: str,
    *,
    registry_dir: str | Path,
    viewer_owner: str | None = None,
    viewer_team: str | None = None,
    viewer_org: str | None = None,
) -> list[dict[str, Any]]:
    """List all published versions visible to the caller (retains every historical version)."""
    owner_clean = _normalize_owner(owner)
    name_clean = envkit_refs.validate_name(name, label="environment name")
    env_root = Path(registry_dir).expanduser().resolve() / owner_clean / name_clean
    if not env_root.is_dir():
        return []
    versions: list[dict[str, Any]] = []
    for manifest_path in env_root.glob("*/manifest.json"):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if _can_view(
            manifest,
            viewer_owner=viewer_owner,
            viewer_team=viewer_team,
            viewer_org=viewer_org,
        ):
            versions.append(manifest)
    versions.sort(
        key=lambda entry: _stored_version_sort_key(str(entry.get("version") or "")),
        reverse=True,
    )
    return versions


def install_environment_version(
    spec: str,
    *,
    registry_dir: str | Path,
    install_root: str | Path,
    viewer_owner: str | None = None,
    viewer_team: str | None = None,
    viewer_org: str | None = None,
) -> dict[str, Any]:
    """Install a specific '[@]owner/name@version' side-by-side with other installed versions."""
    owner, name, version = parse_versioned_ref(spec)
    reg = Path(registry_dir).expanduser().resolve()
    version_dir = reg / owner / name / version
    manifest_path = version_dir / "manifest.json"
    archive_path = version_dir / "release.tar.gz"
    if not manifest_path.exists() or not archive_path.exists():
        raise FileNotFoundError(
            f"Release {owner}/{name}@{version} not found in registry {reg}."
        )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not _can_view(
        manifest,
        viewer_owner=viewer_owner,
        viewer_team=viewer_team,
        viewer_org=viewer_org,
    ):
        raise PermissionError(
            f"Access denied to {manifest.get('visibility', 'private')} release {owner}/{name}@{version}."
        )

    actual_sha = _sha256_file(archive_path)
    expected_sha = str(manifest.get("sha256") or "")
    if actual_sha != expected_sha:
        raise ValueError(
            f"SHA-256 mismatch for {owner}/{name}@{version}: expected {expected_sha}, got {actual_sha}."
        )

    root = Path(install_root).expanduser().resolve()
    dest = root / owner / name / version
    extracted_files = _safe_extract_tar_gz(archive_path, dest)

    lock_path = root / "installed.json"
    lock_data: dict[str, Any] = {"version": 1, "installs": {}}
    if lock_path.exists():
        lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    install_record = {
        "ref": f"{owner}/{name}@{version}",
        "owner": owner,
        "name": name,
        "version": version,
        "visibility": manifest.get("visibility"),
        "sha256": actual_sha,
        "install_path": str(dest),
        "file_count": len(extracted_files),
        "installed_at": _now_iso(),
    }
    lock_data.setdefault("installs", {})[install_record["ref"]] = install_record
    lock_path.write_text(
        json.dumps(lock_data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return install_record


def list_installed_environments(install_root: str | Path) -> list[dict[str, Any]]:
    lock_path = Path(install_root).expanduser().resolve() / "installed.json"
    if not lock_path.exists():
        return []
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    installs = list((lock_data.get("installs") or {}).values())
    installs.sort(
        key=lambda record: (
            str(record.get("owner") or ""),
            str(record.get("name") or ""),
            _stored_version_sort_key(str(record.get("version") or "")),
        )
    )
    return installs
