"""Detect Node.js native-addon dependencies incompatible with ``--ignore-scripts``.

The native Node process lane always installs packages with ``--ignore-scripts`` so
untrusted package lifecycle hooks never execute at bundle build time. Packages that
rely on native N-API / node-gyp compilation or postinstall binary downloads therefore
appear to install cleanly but fail at runtime when their ``.node`` bindings are loaded.

Refusing those dependencies at plan time names the offending package(s) up front with
an actionable remediation instead of failing later at runtime.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

# Packages whose runtime entrypoints require native addon compilation or postinstall
# binary downloads that ``--ignore-scripts`` skips.
KNOWN_NATIVE_ADDON_PACKAGES: frozenset[str] = frozenset(
    {
        "argon2",
        "bcrypt",
        "better-sqlite3",
        "canvas",
        "duckdb",
        "isolated-vm",
        "keytar",
        "leveldown",
        "node-rdkafka",
        "node-sass",
        "onnxruntime-node",
        "re2",
        "sodium-native",
        "sqlite3",
        "zeromq",
    }
)

# Native addon build / binding helpers. When a non-dev, non-optional lockfile package
# declares an install script alongside one of these helpers, it requires native build
# or binary-fetch scripts even if it is not in ``KNOWN_NATIVE_ADDON_PACKAGES``.
NATIVE_BUILD_HELPERS: frozenset[str] = frozenset(
    {
        "@mapbox/node-pre-gyp",
        "bindings",
        "cmake-js",
        "nan",
        "napi-build-utils",
        "node-addon-api",
        "node-gyp",
        "node-gyp-build",
        "node-pre-gyp",
        "prebuild-install",
    }
)

_MAX_LOCKFILE_BYTES = 16 * 1024 * 1024
_YARN_HEADER_RE = re.compile(r'^(?:"?(@?[^@"\s,:]+)@)')


class NodeNativeAddonError(ValueError):
    """Raised when a Node project needs native addons under ``--ignore-scripts``."""


def _package_name_from_npm_path(pkg_path: str, entry: Mapping[str, Any]) -> str:
    explicit = entry.get("name")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    marker = "node_modules/"
    idx = pkg_path.rfind(marker)
    if idx == -1:
        return ""
    return pkg_path[idx + len(marker) :].strip()


def _package_name_from_pnpm_key(key: str) -> str:
    cleaned = key.lstrip("/")
    if "(" in cleaned:
        cleaned = cleaned.split("(", 1)[0]
    if cleaned.startswith("@"):
        slash = cleaned.find("/")
        if slash == -1:
            return ""
        at = cleaned.find("@", slash + 1)
        return cleaned[:at] if at != -1 else cleaned
    at = cleaned.find("@")
    return cleaned[:at] if at != -1 else cleaned


def _entry_dep_names(entry: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for field in ("dependencies", "optionalDependencies"):
        deps = entry.get(field)
        if isinstance(deps, Mapping):
            names.update(str(k) for k in deps)
    return names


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


def _scan_npm_lock_v1_deps(deps: Any, found: set[str]) -> None:
    if not isinstance(deps, Mapping):
        return
    for name, entry in deps.items():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("optional") is True or entry.get("dev") is True:
            continue
        pkg = str(name).strip()
        if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
            found.add(pkg)
        _scan_npm_lock_v1_deps(entry.get("dependencies"), found)


def _scan_npm_lock(text: str) -> set[str]:
    found: set[str] = set()
    try:
        doc = json.loads(text)
    except ValueError:
        return found
    if not isinstance(doc, Mapping):
        return found

    packages = doc.get("packages")
    if isinstance(packages, Mapping):
        for pkg_path, entry in packages.items():
            if not pkg_path or not isinstance(entry, Mapping):
                continue
            if entry.get("optional") is True or entry.get("dev") is True:
                continue
            pkg = _package_name_from_npm_path(str(pkg_path), entry)
            if not pkg:
                continue
            if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
                found.add(pkg)
                continue
            if entry.get("hasInstallScript") is True and (
                _entry_dep_names(entry) & NATIVE_BUILD_HELPERS
            ):
                found.add(pkg)
        return found

    _scan_npm_lock_v1_deps(doc.get("dependencies"), found)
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
        pkg = _package_name_from_pnpm_key(str(key))
        if not pkg or pkg in dev_or_opt_only:
            continue
        if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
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
    for raw_line in text.splitlines():
        if not raw_line or raw_line[0] in (" ", "\t", "#"):
            continue
        if not raw_line.rstrip().endswith(":"):
            continue
        for segment in raw_line.rstrip(":").split(","):
            match = _YARN_HEADER_RE.match(segment.strip())
            if not match:
                continue
            pkg = match.group(1).strip()
            if pkg in KNOWN_NATIVE_ADDON_PACKAGES and pkg not in dev_or_opt_only:
                found.add(pkg)
    return found


def detect_node_native_addons(
    manifests: Sequence[Mapping[str, Any]],
    *,
    lock_path: Path | None = None,
    lock_manager: str = "npm",
    source: Path | None = None,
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
                runtime_deps.add(pkg)
                if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
                    found.add(pkg)
        for field in ("devDependencies", "optionalDependencies"):
            extra = manifest.get(field)
            if isinstance(extra, Mapping):
                dev_or_opt_deps.update(str(k).strip() for k in extra)

    if lock_path is not None:
        text = _read_bounded_text(lock_path, source)
        if text is not None:
            if lock_manager == "npm":
                found |= _scan_npm_lock(text)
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
) -> None:
    """Raise ``NodeNativeAddonError`` when runtime dependencies need native addons."""
    found = detect_node_native_addons(
        manifests,
        lock_path=lock_path,
        lock_manager=lock_manager,
        source=source,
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
