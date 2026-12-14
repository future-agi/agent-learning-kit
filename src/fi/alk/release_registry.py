"""Opt-in private/team/org/public environment release publishing and versioned side-by-side install."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

AGENT_LEARNING_RELEASE_REGISTRY_KIND = "agent-learning.release-registry.v1"

ALLOWED_VISIBILITIES = ("private", "team", "org", "public")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?$")


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_semver(version: str) -> Tuple[int, int, int, str]:
    match = _SEMVER_RE.match(version.strip())
    if not match:
        raise ValueError(
            f"Invalid semantic version {version!r}; expected MAJOR.MINOR.PATCH (e.g. 1.0.0)."
        )
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        version.strip(),
    )


def _validate_slug(value: str, label: str) -> str:
    cleaned = value.strip().lower()
    if not _SLUG_RE.match(cleaned):
        raise ValueError(
            f"Invalid {label} {value!r}; use lowercase alphanumeric characters, '.', '_' or '-'."
        )
    return cleaned


def parse_versioned_ref(spec: str) -> Tuple[str, str, str]:
    """Parse 'owner/name@version' into (owner, name, version)."""
    if "/" not in spec or "@" not in spec:
        raise ValueError(f"Expected 'owner/name@version', got {spec!r}.")
    left, version = spec.rsplit("@", 1)
    if "/" not in left:
        raise ValueError(f"Expected 'owner/name@version', got {spec!r}.")
    owner, name = left.split("/", 1)
    owner_clean = _validate_slug(owner, "owner")
    name_clean = _validate_slug(name, "environment name")
    _parse_semver(version)
    return owner_clean, name_clean, version.strip()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_deterministic_tar_gz(source_dir: Path, archive_path: Path) -> int:
    source = source_dir.resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"Environment source directory not found: {source}")
    files = sorted(p for p in source.rglob("*") if p.is_file() and not p.is_symlink())
    if not files:
        raise ValueError(f"Environment source directory has no regular files: {source}")

    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with archive_path.open("wb") as raw_out:
        with tarfile.open(fileobj=raw_out, mode="w:gz") as tar:
            for file_path in files:
                rel = file_path.relative_to(source).as_posix()
                data = file_path.read_bytes()
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tar.addfile(info, io.BytesIO(data))
    return len(files)


def _safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> List[str]:
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    extracted: List[str] = []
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
    viewer_owner: Optional[str] = None,
    viewer_team: Optional[str] = None,
    viewer_org: Optional[str] = None,
) -> bool:
    vis = str(manifest.get("visibility") or "private")
    if vis == "public":
        return True
    if viewer_owner and viewer_owner.strip().lower() == manifest.get("owner"):
        return True
    if vis == "org":
        org = manifest.get("org") or manifest.get("owner")
        return bool(viewer_org and viewer_org.strip().lower() == str(org).lower())
    if vis == "team":
        team = manifest.get("team")
        return bool(
            team and viewer_team and viewer_team.strip().lower() == str(team).lower()
        )
    return False


def publish_environment_release(
    source_dir: Union[str, Path],
    *,
    owner: str,
    name: str,
    version: str,
    registry_dir: Union[str, Path],
    visibility: str = "private",
    org: Optional[str] = None,
    team: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Publish an immutable versioned environment archive (private by default)."""
    owner_clean = _validate_slug(owner, "owner")
    name_clean = _validate_slug(name, "environment name")
    _parse_semver(version)
    version_clean = version.strip()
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
    manifest: Dict[str, Any] = {
        "kind": AGENT_LEARNING_RELEASE_REGISTRY_KIND,
        "ref": f"{owner_clean}/{name_clean}@{version_clean}",
        "owner": owner_clean,
        "name": name_clean,
        "version": version_clean,
        "visibility": vis,
        "org": (org or owner_clean).strip().lower(),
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
    registry_dir: Union[str, Path],
    viewer_owner: Optional[str] = None,
    viewer_team: Optional[str] = None,
    viewer_org: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List all published versions visible to the caller (retains every historical version)."""
    owner_clean = _validate_slug(owner, "owner")
    name_clean = _validate_slug(name, "environment name")
    env_root = Path(registry_dir).expanduser().resolve() / owner_clean / name_clean
    if not env_root.is_dir():
        return []
    versions: List[Dict[str, Any]] = []
    for manifest_path in env_root.glob("*/manifest.json"):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if _can_view(
            manifest,
            viewer_owner=viewer_owner,
            viewer_team=viewer_team,
            viewer_org=viewer_org,
        ):
            versions.append(manifest)
    versions.sort(key=lambda m: _parse_semver(str(m["version"])), reverse=True)
    return versions


def install_environment_version(
    spec: str,
    *,
    registry_dir: Union[str, Path],
    install_root: Union[str, Path],
    viewer_owner: Optional[str] = None,
    viewer_team: Optional[str] = None,
    viewer_org: Optional[str] = None,
) -> Dict[str, Any]:
    """Install a specific 'owner/name@version' side-by-side with other installed versions."""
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
    lock_data: Dict[str, Any] = {"version": 1, "installs": {}}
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


def list_installed_environments(install_root: Union[str, Path]) -> List[Dict[str, Any]]:
    lock_path = Path(install_root).expanduser().resolve() / "installed.json"
    if not lock_path.exists():
        return []
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    installs = list((lock_data.get("installs") or {}).values())
    installs.sort(
        key=lambda r: (
            r.get("owner", ""),
            r.get("name", ""),
            _parse_semver(str(r.get("version", "0.0.0"))),
        )
    )
    return installs
