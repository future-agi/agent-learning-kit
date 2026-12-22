"""Detect Node.js native-addon dependencies incompatible with ``--ignore-scripts``.

The native Node process lane always installs packages with ``--ignore-scripts`` so
untrusted package lifecycle hooks never execute at bundle build time. Packages that
rely on native N-API / node-gyp compilation or postinstall binary downloads therefore
appear to install cleanly but fail at runtime when their ``.node`` bindings are loaded.

Refusing those dependencies at plan time names the offending package(s) up front with
an actionable remediation instead of failing later at runtime. Packages that bundle
prebuilt binaries inside their npm tarballs (loaded at runtime by ``node-gyp-build``
or newer prebuilt release lines) continue to work under ``--ignore-scripts`` and are
allowed.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

# Packages whose runtime entrypoints require native addon compilation or postinstall
# binary downloads that ``--ignore-scripts`` skips across current releases.
KNOWN_NATIVE_ADDON_PACKAGES: frozenset[str] = frozenset(
    {
        "better-sqlite3",
        "canvas",
        "duckdb",
        "isolated-vm",
        "keytar",
        "node-rdkafka",
        "node-sass",
        "re2",
        "sqlite3",
    }
)

# Packages whose newer release lines ship bundled prebuilt binaries inside the
# package tarball (working under ``--ignore-scripts``), while older releases
# require install-time binary downloads or compilation. Only refused when a
# locked version is known and strictly below the first prebuilt release line;
# unknown versions are never refused.
VERSION_GATED_NATIVE_ADDON_MIN_PREBUILT: Mapping[str, tuple[int, int, int]] = {
    "argon2": (0, 40, 0),
    "bcrypt": (6, 0, 0),
    "zeromq": (6, 0, 0),
}

# Install-time binary download or native build drivers. When a non-dev,
# non-optional lockfile package declares an install script alongside one of
# these required runtime dependencies, ``--ignore-scripts`` skips fetching or
# compiling its native binary. Prebuilt-binary loaders (``node-gyp-build``) and
# C++/loader packages commonly listed alongside bundled prebuilds
# (``node-addon-api``, ``nan``, ``bindings``) are intentionally excluded.
NATIVE_BUILD_HELPERS: frozenset[str] = frozenset(
    {
        "@mapbox/node-pre-gyp",
        "cmake-js",
        "napi-build-utils",
        "node-gyp",
        "node-pre-gyp",
        "prebuild-install",
    }
)

_MAX_LOCKFILE_BYTES = 16 * 1024 * 1024
_YARN_HEADER_RE = re.compile(r'^(?:"?(@?[^@"\s,:]+)@)')
_YARN_VERSION_RE = re.compile(r'^\s+version(?::\s*|\s+)"?([^"\s]+)"?')
_SEMVER_RE = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


class NodeNativeAddonError(ValueError):
    """Raised when a Node project needs native addons under ``--ignore-scripts``."""


def _parse_semver(version: Any) -> tuple[int, int, int] | None:
    if not isinstance(version, str):
        return None
    match = _SEMVER_RE.match(version)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _is_known_or_gated_native_addon(pkg: str, version: Any = None) -> bool:
    if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
        return True
    min_prebuilt = VERSION_GATED_NATIVE_ADDON_MIN_PREBUILT.get(pkg)
    if min_prebuilt is not None:
        parsed = _parse_semver(version)
        return parsed is not None and parsed < min_prebuilt
    return False


def _package_name_from_npm_path(pkg_path: str, entry: Mapping[str, Any]) -> str:
    explicit = entry.get("name")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    marker = "node_modules/"
    idx = pkg_path.rfind(marker)
    if idx == -1:
        return ""
    return pkg_path[idx + len(marker) :].strip()


def _package_name_and_version_from_pnpm_key(key: str) -> tuple[str, str | None]:
    cleaned = key.lstrip("/")
    if "(" in cleaned:
        cleaned = cleaned.split("(", 1)[0]
    if cleaned.startswith("@"):
        slash = cleaned.find("/")
        if slash == -1:
            return "", None
        at = cleaned.find("@", slash + 1)
    else:
        at = cleaned.find("@")
    if at == -1:
        return cleaned, None
    return cleaned[:at], cleaned[at + 1 :] or None


def _entry_dep_names(entry: Mapping[str, Any]) -> set[str]:
    """Return required runtime dependency names (excluding optionalDependencies)."""
    deps = entry.get("dependencies")
    if not isinstance(deps, Mapping):
        return set()
    return {str(k).strip() for k in deps if str(k).strip()}


def _read_bounded_text(lock_path: Path, source: Path | None) -> str | None:
    if lock_path.is_symlink() or not lock_path.is_file():
        return None
    if source is not None and not lock_path.resolve().is_relative_to(source.resolve()):
        return None
    try:
        if lock_path.stat().st_size > _MAX_LOCKFILE_BYTES:
            return None
        return lock_path.read_text(encoding="utf-8")
    except OSError:
        return None


def _resolve_npm_package_key(
    packages: Mapping[str, Any], owner_path: str, dep_name: str
) -> str | None:
    cur = owner_path.strip("/")
    while True:
        candidate = (
            f"{cur}/node_modules/{dep_name}" if cur else f"node_modules/{dep_name}"
        )
        if candidate in packages:
            return candidate
        if not cur:
            return None
        cur = cur.rsplit("/", 1)[0] if "/" in cur else ""


def _scan_npm_lock_v1_deps(
    deps: Any,
    found: set[str],
    *,
    runtime_deps: set[str],
) -> None:
    if not isinstance(deps, Mapping):
        return
    # Walk only top-level runtime dependencies and what they require.
    queue: deque[tuple[str, Mapping[str, Any]]] = deque()
    visited: set[tuple[int, str]] = set()
    for name in runtime_deps:
        entry = deps.get(name)
        if isinstance(entry, Mapping):
            queue.append((name, entry))
    while queue:
        pkg, entry = queue.popleft()
        key = (id(entry), pkg)
        if key in visited:
            continue
        visited.add(key)
        if entry.get("optional") is True or entry.get("dev") is True:
            continue
        if _is_known_or_gated_native_addon(pkg, entry.get("version")):
            found.add(pkg)
        nested = entry.get("dependencies")
        nested_map = nested if isinstance(nested, Mapping) else {}
        requires = entry.get("requires")
        if isinstance(requires, Mapping):
            for req_name in requires:
                req = str(req_name).strip()
                if not req:
                    continue
                target = nested_map.get(req)
                if not isinstance(target, Mapping):
                    target = deps.get(req)
                if isinstance(target, Mapping):
                    queue.append((req, target))
        for nested_name, nested_entry in nested_map.items():
            if isinstance(nested_entry, Mapping):
                queue.append((str(nested_name).strip(), nested_entry))


def _scan_npm_lock(
    text: str,
    *,
    runtime_deps: set[str],
    member_rel: str | None = None,
) -> set[str]:
    found: set[str] = set()
    try:
        doc = json.loads(text)
    except ValueError:
        return found
    if not isinstance(doc, Mapping):
        return found

    packages = doc.get("packages")
    if isinstance(packages, Mapping):
        normalized_member = (member_rel or "").strip("/")
        if normalized_member == ".":
            normalized_member = ""

        # Scope the traversal to packages reachable from the launched workspace
        # member's own runtime dependencies plus the workspace root's.
        owners = [""]
        if normalized_member and normalized_member not in owners:
            owners.append(normalized_member)

        queue: deque[tuple[str, str]] = deque()
        for owner in owners:
            owner_entry = packages.get(owner)
            if isinstance(owner_entry, Mapping):
                for dep in _entry_dep_names(owner_entry):
                    queue.append((owner, dep))
        for dep in runtime_deps:
            if normalized_member:
                queue.append((normalized_member, dep))
            queue.append(("", dep))

        visited_keys: set[str] = set()
        while queue:
            owner_path, dep_name = queue.popleft()
            pkg_key = _resolve_npm_package_key(packages, owner_path, dep_name)
            if pkg_key is None or pkg_key in visited_keys:
                continue
            visited_keys.add(pkg_key)

            entry = packages.get(pkg_key)
            if not isinstance(entry, Mapping):
                continue
            if entry.get("optional") is True or entry.get("dev") is True:
                continue

            effective_owner = pkg_key
            if entry.get("link") is True and isinstance(entry.get("resolved"), str):
                target_key = entry["resolved"].strip("/")
                if target_key and target_key in packages:
                    if target_key in visited_keys:
                        continue
                    visited_keys.add(target_key)
                    target_entry = packages.get(target_key)
                    if not isinstance(target_entry, Mapping):
                        continue
                    if (
                        target_entry.get("optional") is True
                        or target_entry.get("dev") is True
                    ):
                        continue
                    entry = target_entry
                    effective_owner = target_key

            pkg = _package_name_from_npm_path(pkg_key, entry)
            if pkg:
                if _is_known_or_gated_native_addon(pkg, entry.get("version")):
                    found.add(pkg)
                elif entry.get("hasInstallScript") is True and (
                    _entry_dep_names(entry) & NATIVE_BUILD_HELPERS
                ):
                    found.add(pkg)

            for child_dep in _entry_dep_names(entry):
                queue.append((effective_owner, child_dep))
        return found

    _scan_npm_lock_v1_deps(doc.get("dependencies"), found, runtime_deps=runtime_deps)
    return found


def _scan_pnpm_lock(
    text: str,
    *,
    dev_or_opt_only: set[str],
) -> set[str]:
    found: set[str] = set()
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return found
    if not isinstance(doc, Mapping):
        return found

    packages = doc.get("packages")
    snapshots = doc.get("snapshots")
    snapshot_map = snapshots if isinstance(snapshots, Mapping) else {}
    if not isinstance(packages, Mapping):
        return found

    for key, entry in packages.items():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("optional") is True or entry.get("dev") is True:
            continue
        pkg, version = _package_name_and_version_from_pnpm_key(str(key))
        if not pkg or pkg in dev_or_opt_only:
            continue
        if _is_known_or_gated_native_addon(pkg, version):
            found.add(pkg)
            continue
        snap_entry = snapshot_map.get(key)
        deps = _entry_dep_names(entry)
        if isinstance(snap_entry, Mapping):
            deps |= _entry_dep_names(snap_entry)
        if entry.get("requiresBuild") is True and (deps & NATIVE_BUILD_HELPERS):
            found.add(pkg)
    return found


def _scan_yarn_lock(
    text: str,
    *,
    dev_or_opt_only: set[str],
) -> set[str]:
    found: set[str] = set()
    current_pkgs: set[str] = set()
    current_version: str | None = None

    def _flush() -> None:
        for pkg in current_pkgs:
            if pkg in dev_or_opt_only:
                continue
            if _is_known_or_gated_native_addon(pkg, current_version):
                found.add(pkg)

    for raw_line in text.splitlines():
        if not raw_line or raw_line[0] == "#":
            continue
        if raw_line[0] not in (" ", "\t"):
            _flush()
            current_pkgs = set()
            current_version = None
            if not raw_line.rstrip().endswith(":"):
                continue
            for segment in raw_line.rstrip(":").split(","):
                match = _YARN_HEADER_RE.match(segment.strip())
                if match:
                    pkg = match.group(1).strip()
                    if pkg:
                        current_pkgs.add(pkg)
        elif current_pkgs and current_version is None:
            ver_match = _YARN_VERSION_RE.match(raw_line)
            if ver_match:
                current_version = ver_match.group(1).strip()
    _flush()
    return found


def detect_node_native_addons(
    manifests: Sequence[Mapping[str, Any]],
    *,
    lock_path: Path | None = None,
    lock_manager: str = "npm",
    source: Path | None = None,
    member_rel: str | None = None,
) -> list[str]:
    """Return sorted runtime package names needing native addon install scripts."""
    found: set[str] = set()
    runtime_deps: set[str] = set()
    dev_or_opt_deps: set[str] = set()

    for manifest in manifests:
        if not isinstance(manifest, Mapping):
            continue
        deps = manifest.get("dependencies")
        if isinstance(deps, Mapping):
            for name in deps:
                pkg = str(name).strip()
                if not pkg:
                    continue
                runtime_deps.add(pkg)
                if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
                    found.add(pkg)
        for field in ("devDependencies", "optionalDependencies"):
            extra = manifest.get(field)
            if isinstance(extra, Mapping):
                dev_or_opt_deps.update(str(k).strip() for k in extra if str(k).strip())

    if lock_path is not None:
        text = _read_bounded_text(lock_path, source)
        if text is not None:
            if lock_manager == "npm":
                found |= _scan_npm_lock(
                    text,
                    runtime_deps=runtime_deps,
                    member_rel=member_rel,
                )
            elif lock_manager == "pnpm":
                found |= _scan_pnpm_lock(
                    text,
                    dev_or_opt_only=dev_or_opt_deps - runtime_deps,
                )
            elif lock_manager == "yarn":
                found |= _scan_yarn_lock(
                    text,
                    dev_or_opt_only=dev_or_opt_deps - runtime_deps,
                )

    return sorted(found)


def ensure_no_node_native_addons(
    manifests: Sequence[Mapping[str, Any]],
    *,
    lock_path: Path | None = None,
    lock_manager: str = "npm",
    source: Path | None = None,
    member_rel: str | None = None,
) -> None:
    """Raise ``NodeNativeAddonError`` when runtime dependencies need native addons."""
    found = detect_node_native_addons(
        manifests,
        lock_path=lock_path,
        lock_manager=lock_manager,
        source=source,
        member_rel=member_rel,
    )
    if not found:
        return
    names = ", ".join(found)
    raise NodeNativeAddonError(
        "runtime_node_native_addon_unsupported: Node dependencies require native "
        f"addon install scripts ({names}), which are disabled under "
        "--ignore-scripts; replace them with pure-JS alternatives or package the "
        "agent with a Dockerfile/Compose runtime"
    )
