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
import os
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
        "canvas",
        "duckdb",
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
    "better-sqlite3": (13, 0, 0),
    "isolated-vm": (6, 1, 2),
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
_YARN_HEADER_RE = re.compile(r'^(?:"?(@?[^@"\s,:]+)@([^",\s:][^",:]*?)"?)$')
_YARN_VERSION_RE = re.compile(r'^\s+version(?::\s*|\s+)"?([^"\s]+)"?')
_YARN_DEP_ENTRY_RE = re.compile(r'^\s+"?(@?[^"\s:]+)"?(?::\s*|\s+)"?([^"]+)"?\s*$')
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


def _pnpm_dep_version(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw.strip() or None
    if isinstance(raw, Mapping):
        ver = raw.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    return None


def _pnpm_resolve_snapshot_key(
    name: str,
    ver: str,
    packages: Mapping[str, Any],
    snapshots: Mapping[str, Any],
) -> str | None:
    candidates = [
        f"{name}@{ver}",
        f"/{name}@{ver}",
        ver,
        f"/{ver.lstrip('/')}",
    ]
    for cand in candidates:
        if cand in snapshots or cand in packages:
            return cand
    base_ver = ver.split("(", 1)[0]
    for cand in (f"{name}@{base_ver}", f"/{name}@{base_ver}"):
        if cand in snapshots or cand in packages:
            return cand
    return None


def _pnpm_package_entry(
    key: str,
    packages: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    entry = packages.get(key)
    if isinstance(entry, Mapping):
        return entry
    base = key.split("(", 1)[0]
    for cand in (base, base.lstrip("/"), f"/{base.lstrip('/')}"):
        entry = packages.get(cand)
        if isinstance(entry, Mapping):
            return entry
    return None


def _scan_pnpm_lock(
    text: str,
    *,
    runtime_deps: set[str],
    member_rel: str | None = None,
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
    package_map = packages if isinstance(packages, Mapping) else {}
    snapshot_map = snapshots if isinstance(snapshots, Mapping) else {}
    if not package_map and not snapshot_map:
        return found

    importers = doc.get("importers")
    importer_map = importers if isinstance(importers, Mapping) else {}

    normalized_member = (member_rel or ".").strip("/") or "."
    root_importers = ["."]
    if normalized_member not in root_importers:
        root_importers.append(normalized_member)

    queue: deque[str] = deque()
    visited_importers: set[str] = set()
    importer_queue: deque[str] = deque()

    if importer_map:
        for imp in root_importers:
            if imp in importer_map:
                importer_queue.append(imp)
    elif isinstance(doc.get("dependencies"), Mapping):
        for dep_name, raw_ver in doc["dependencies"].items():
            ver = _pnpm_dep_version(raw_ver)
            if ver is None:
                continue
            resolved = _pnpm_resolve_snapshot_key(
                str(dep_name).strip(), ver, package_map, snapshot_map
            )
            if resolved is not None:
                queue.append(resolved)
    else:
        # Minimal lockfile with no importers or root dependencies section:
        # seed only from packages explicitly listed in runtime_deps.
        for key in (*snapshot_map.keys(), *package_map.keys()):
            pkg, _ = _package_name_and_version_from_pnpm_key(str(key))
            if pkg and pkg in runtime_deps:
                queue.append(str(key))

    while importer_queue:
        imp_key = importer_queue.popleft()
        if imp_key in visited_importers:
            continue
        visited_importers.add(imp_key)
        imp_entry = importer_map.get(imp_key)
        if not isinstance(imp_entry, Mapping):
            continue
        deps = imp_entry.get("dependencies")
        if not isinstance(deps, Mapping):
            continue
        for dep_name, raw_ver in deps.items():
            ver = _pnpm_dep_version(raw_ver)
            if ver is None:
                continue
            if ver.startswith("link:"):
                rel_target = ver[len("link:") :].strip()
                target_imp = os.path.normpath(os.path.join(imp_key, rel_target)).replace(
                    "\\", "/"
                )
                if target_imp in ("", "."):
                    target_imp = "."
                if target_imp in importer_map:
                    importer_queue.append(target_imp)
                continue
            resolved = _pnpm_resolve_snapshot_key(
                str(dep_name).strip(), ver, package_map, snapshot_map
            )
            if resolved is not None:
                queue.append(resolved)

    visited_keys: set[str] = set()
    while queue:
        key = queue.popleft()
        if key in visited_keys:
            continue
        visited_keys.add(key)

        pkg_entry = _pnpm_package_entry(key, package_map)
        snap_entry = snapshot_map.get(key)
        if not isinstance(snap_entry, Mapping):
            alt = key.lstrip("/")
            snap_entry = snapshot_map.get(alt)
        if isinstance(pkg_entry, Mapping) and (
            pkg_entry.get("optional") is True or pkg_entry.get("dev") is True
        ):
            continue
        if isinstance(snap_entry, Mapping) and (
            snap_entry.get("optional") is True or snap_entry.get("dev") is True
        ):
            continue

        pkg, version = _package_name_and_version_from_pnpm_key(key)
        if pkg:
            if _is_known_or_gated_native_addon(pkg, version):
                found.add(pkg)
            else:
                deps_names: set[str] = set()
                if isinstance(pkg_entry, Mapping):
                    deps_names |= _entry_dep_names(pkg_entry)
                if isinstance(snap_entry, Mapping):
                    deps_names |= _entry_dep_names(snap_entry)
                requires_build = (
                    isinstance(pkg_entry, Mapping)
                    and pkg_entry.get("requiresBuild") is True
                )
                if requires_build and (deps_names & NATIVE_BUILD_HELPERS):
                    found.add(pkg)

        child_sources = [
            src
            for src in (snap_entry, pkg_entry)
            if isinstance(src, Mapping) and isinstance(src.get("dependencies"), Mapping)
        ]
        for src in child_sources:
            for child_name, child_ver_raw in src["dependencies"].items():
                child_ver = _pnpm_dep_version(child_ver_raw)
                if child_ver is None:
                    continue
                resolved = _pnpm_resolve_snapshot_key(
                    str(child_name).strip(), child_ver, package_map, snapshot_map
                )
                if resolved is not None and resolved not in visited_keys:
                    queue.append(resolved)

    return found


def _scan_yarn_lock(
    text: str,
    *,
    runtime_dep_specs: Mapping[str, set[str]],
) -> set[str]:
    found: set[str] = set()
    if not runtime_dep_specs:
        return found

    # Parse yarn.lock (v1 classic and v2+ berry YAML-like) blocks into an adjacency graph
    # capturing each entry's (package, range) headers, resolved version, and required
    # runtime `dependencies` (explicitly excluding `optionalDependencies`).
    blocks: list[dict[str, Any]] = []
    by_spec: dict[tuple[str, str], list[int]] = {}
    by_pkg: dict[str, list[int]] = {}

    current_headers: list[tuple[str, str]] = []
    current_version: str | None = None
    current_deps: list[tuple[str, str]] = []
    section: str | None = None
    section_indent = 0

    def _flush() -> None:
        if not current_headers:
            return
        idx = len(blocks)
        pkgs = sorted({pkg for pkg, _ in current_headers})
        blocks.append(
            {
                "pkgs": pkgs,
                "version": current_version,
                "deps": list(current_deps),
            }
        )
        for pkg, spec in current_headers:
            by_spec.setdefault((pkg, spec), []).append(idx)
            by_pkg.setdefault(pkg, []).append(idx)

    for raw_line in text.splitlines():
        if not raw_line or raw_line.lstrip().startswith("#"):
            continue
        if raw_line[0] not in (" ", "	"):
            _flush()
            current_headers = []
            current_version = None
            current_deps = []
            section = None
            section_indent = 0
            stripped_header = raw_line.rstrip()
            if not stripped_header.endswith(":"):
                continue
            header_body = stripped_header[:-1].strip()
            if header_body.startswith('"') and header_body.endswith('"'):
                header_body = header_body[1:-1]
            for segment in header_body.split(","):
                seg = segment.strip().strip('"')
                if not seg:
                    continue
                match = _YARN_HEADER_RE.match(seg)
                if match:
                    pkg = match.group(1).strip()
                    spec = match.group(2).strip()
                    # Yarn berry prefixes selectors with npm:/workspace:
                    if spec.startswith("npm:"):
                        spec = spec[len("npm:") :]
                    if pkg:
                        current_headers.append((pkg, spec))
            continue

        if not current_headers:
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" 	"))
        stripped = raw_line.strip()

        if section is not None and indent <= section_indent:
            section = None

        if section is None:
            if stripped in ("dependencies:", "optionalDependencies:", "peerDependencies:"):
                section = stripped[:-1]
                section_indent = indent
                continue
            if current_version is None:
                ver_match = _YARN_VERSION_RE.match(raw_line)
                if ver_match:
                    current_version = ver_match.group(1).strip()
            continue

        if section == "dependencies":
            dep_match = _YARN_DEP_ENTRY_RE.match(raw_line)
            if dep_match:
                dep_pkg = dep_match.group(1).strip()
                dep_spec = dep_match.group(2).strip().strip('"')
                if dep_spec.startswith("npm:"):
                    dep_spec = dep_spec[len("npm:") :]
                if dep_pkg:
                    current_deps.append((dep_pkg, dep_spec))

    _flush()

    queue: deque[int] = deque()
    visited: set[int] = set()

    def _enqueue(pkg: str, spec: str | None = None) -> None:
        matched: list[int] = []
        if spec:
            matched = by_spec.get((pkg, spec), [])
        if not matched:
            matched = by_pkg.get(pkg, [])
        for idx in matched:
            if idx not in visited:
                queue.append(idx)

    for pkg, specs in runtime_dep_specs.items():
        if specs:
            for spec in specs:
                _enqueue(pkg, spec)
        else:
            _enqueue(pkg)

    while queue:
        idx = queue.popleft()
        if idx in visited:
            continue
        visited.add(idx)
        block = blocks[idx]
        version = block["version"]
        for pkg in block["pkgs"]:
            if _is_known_or_gated_native_addon(pkg, version):
                found.add(pkg)
        for dep_pkg, dep_spec in block["deps"]:
            _enqueue(dep_pkg, dep_spec)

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
    runtime_dep_specs: dict[str, set[str]] = {}

    for manifest in manifests:
        if not isinstance(manifest, Mapping):
            continue
        deps = manifest.get("dependencies")
        if isinstance(deps, Mapping):
            for name, raw_spec in deps.items():
                pkg = str(name).strip()
                if not pkg:
                    continue
                runtime_deps.add(pkg)
                specs = runtime_dep_specs.setdefault(pkg, set())
                if isinstance(raw_spec, str) and raw_spec.strip():
                    specs.add(raw_spec.strip())
                if pkg in KNOWN_NATIVE_ADDON_PACKAGES:
                    found.add(pkg)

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
                    runtime_deps=runtime_deps,
                    member_rel=member_rel,
                )
            elif lock_manager == "yarn":
                found |= _scan_yarn_lock(
                    text,
                    runtime_dep_specs=runtime_dep_specs,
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
