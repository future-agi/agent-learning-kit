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
_MAX_NPM_OWNER_PATH_LEN = 4096
_MAX_NPM_OWNER_DEPTH = 64
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YARN_VERSION_RE = re.compile(r'^version(?::\s*|\s+)"?([^"\s]+)"?$')
_YARN_RESOLUTION_RE = re.compile(r'^resolution(?::\s*|\s+)"?([^"\s][^"\n]*)"?$')
_YARN_DEP_ENTRY_RE = re.compile(r'^"?(@?[^"\s:]+)"?(?::\s*|\s+)"?([^"\s][^"\n]*)"?$')
_SEMVER_RE = re.compile(r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_PNPM_REGISTRY_HOST_RE = re.compile(
    r"^(?:localhost|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)(?:[:+]\d+)?$"
)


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


def _pnpm_package_name_from_key(key: str) -> str:
    """Extract the package name from a pnpm lockfile v5, v6, or v9 package/snapshot key."""
    cleaned = key.strip()
    if "(" in cleaned:
        cleaned = cleaned.split("(", 1)[0]
    if not cleaned.startswith(("/", "@")) and "/" in cleaned and "://" not in cleaned:
        head, tail = cleaned.split("/", 1)
        if _PNPM_REGISTRY_HOST_RE.match(head) and (
            (tail.startswith("@") and "/" in tail)
            or (
                not tail.startswith("/")
                and ("/" in tail or ("@" in tail and not tail[0].isdigit()))
            )
        ):
            cleaned = tail
    pkg, _ = _package_name_and_version_from_pnpm_key(cleaned)
    if pkg.startswith("@"):
        parts = pkg.split("/")
        if len(parts) > 2:
            return f"{parts[0]}/{parts[1]}"
        return pkg
    if "/" in pkg:
        return pkg.split("/", 1)[0]
    return pkg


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
    except (OSError, UnicodeDecodeError):
        return None


def _resolve_npm_package_key(
    packages: Mapping[str, Any], owner_path: str, dep_name: str
) -> str | None:
    cur = owner_path.strip("/")
    if len(cur) > _MAX_NPM_OWNER_PATH_LEN or cur.count("/") > _MAX_NPM_OWNER_DEPTH:
        root_candidate = f"node_modules/{dep_name}"
        return root_candidate if root_candidate in packages else None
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
        raw_version = entry.get("version")
        alias = (
            parse_npm_alias_spec(raw_version.strip())
            if isinstance(raw_version, str)
            else None
        )
        check_pkg, check_ver = alias if alias is not None else (pkg, raw_version)
        if _is_known_or_gated_native_addon(check_pkg, check_ver):
            found.add(check_pkg)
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
    except (ValueError, RecursionError):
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
            if pkg and (
                _is_known_or_gated_native_addon(pkg, entry.get("version"))
                or (
                    entry.get("hasInstallScript") is True
                    and bool(_entry_dep_names(entry) & NATIVE_BUILD_HELPERS)
                )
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


def _scan_pnpm_lock_doc(
    doc: Mapping[str, Any],
    *,
    runtime_deps: set[str],
    member_rel: str | None = None,
) -> set[str]:
    found: set[str] = set()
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


def _scan_pnpm_lock(
    text: str,
    *,
    runtime_deps: set[str],
    member_rel: str | None = None,
) -> set[str]:
    found: set[str] = set()
    try:
        docs = list(yaml.load_all(text, Loader=_YAML_LOADER))
    except (yaml.YAMLError, RecursionError, ValueError):
        return found
    for doc in docs:
        if isinstance(doc, Mapping):
            found |= _scan_pnpm_lock_doc(
                doc, runtime_deps=runtime_deps, member_rel=member_rel
            )
    return found


def _split_pkg_and_spec(descriptor: str) -> tuple[str, str] | None:
    """Split ``pkg@spec`` or ``@scope/pkg@spec`` into ``(pkg, spec)``."""
    seg = descriptor.strip().strip('"').strip("'")
    if not seg:
        return None
    if seg.startswith("@"):
        slash = seg.find("/")
        if slash == -1:
            return None
        at = seg.find("@", slash + 1)
    else:
        at = seg.find("@")
    if at <= 0:
        return None
    pkg = seg[:at].strip()
    spec = seg[at + 1 :].strip()
    if not pkg or not spec:
        return None
    return pkg, spec


def parse_npm_alias_spec(spec: str) -> tuple[str, str] | None:
    """Parse an npm alias spec like ``npm:sqlite3@5.1.7`` into ``(pkg, range)``."""
    if not spec.startswith("npm:"):
        return None
    rest = spec[len("npm:") :].strip()
    if not rest:
        return None
    split = _split_pkg_and_spec(rest)
    if split is None:
        return None
    alias_pkg, alias_range = split
    if alias_pkg.startswith("@") or re.match(r"^[a-zA-Z0-9._-]+$", alias_pkg):
        return alias_pkg, alias_range
    return None


def _normalize_yarn_spec(spec: str) -> str:
    cleaned = spec.strip().strip('"').strip("'")
    if cleaned.startswith("npm:"):
        return cleaned[len("npm:") :].strip()
    return cleaned


def _read_safe_json_manifest(path: Path, source: Path | None) -> Mapping[str, Any] | None:
    text = _read_bounded_text(path, source)
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, Mapping) else None


def _discover_workspace_runtime_deps(
    ws_root: Path | None,
    manifests: Sequence[Mapping[str, Any]],
    source: Path | None,
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, list[tuple[str, str]]]]:
    """Map workspace package names and relative paths to their runtime ``dependencies``."""
    by_name: dict[str, list[tuple[str, str]]] = {}
    by_rel: dict[str, list[tuple[str, str]]] = {}
    if ws_root is None or not ws_root.is_dir():
        return by_name, by_rel

    patterns: list[str] = []
    for manifest in manifests:
        if not isinstance(manifest, Mapping):
            continue
        raw_ws = manifest.get("workspaces")
        if isinstance(raw_ws, list):
            patterns.extend(
                str(p).strip() for p in raw_ws if isinstance(p, str) and p.strip()
            )
        elif isinstance(raw_ws, Mapping):
            pkgs = raw_ws.get("packages")
            if isinstance(pkgs, list):
                patterns.extend(
                    str(p).strip() for p in pkgs if isinstance(p, str) and p.strip()
                )

    ws_resolved = ws_root.resolve()
    source_resolved = source.resolve() if source is not None else ws_resolved
    candidate_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for pat in patterns:
        if pat.startswith("!"):
            continue
        clean_pat = pat.rstrip("/")
        if not clean_pat or clean_pat.startswith("/"):
            continue
        try:
            matches = sorted(ws_resolved.glob(clean_pat))
        except (OSError, ValueError, NotImplementedError):
            continue
        for match in matches:
            if match.is_symlink() or not match.is_dir():
                continue
            resolved_dir = match.resolve()
            if (
                not resolved_dir.is_relative_to(source_resolved)
                or resolved_dir in seen_dirs
            ):
                continue
            seen_dirs.add(resolved_dir)
            candidate_dirs.append(resolved_dir)

    for pkg_dir in candidate_dirs:
        doc = _read_safe_json_manifest(pkg_dir / "package.json", source_resolved)
        if doc is None:
            continue
        deps_list: list[tuple[str, str]] = []
        raw_deps = doc.get("dependencies")
        if isinstance(raw_deps, Mapping):
            for k, v in raw_deps.items():
                dep_name = str(k).strip()
                dep_spec = str(v).strip() if isinstance(v, str) else ""
                if dep_name:
                    deps_list.append((dep_name, dep_spec))
        rel = os.path.relpath(pkg_dir, ws_resolved).replace("\\", "/")
        by_rel[rel] = deps_list
        pkg_name = doc.get("name")
        if isinstance(pkg_name, str) and pkg_name.strip():
            by_name[pkg_name.strip()] = deps_list

    return by_name, by_rel


def _scan_yarn_lock(
    text: str,
    *,
    runtime_dep_specs: Mapping[str, set[str]],
    ws_root: Path | None = None,
    manifests: Sequence[Mapping[str, Any]] = (),
    source: Path | None = None,
) -> set[str]:
    found: set[str] = set()
    if not runtime_dep_specs:
        return found

    ws_deps_by_name, ws_deps_by_rel = _discover_workspace_runtime_deps(
        ws_root, manifests, source
    )

    # Parse yarn.lock (v1 classic and v2+ berry YAML-like) blocks into an adjacency graph
    # capturing each entry's (package, range) headers, resolved package/version, required
    # runtime `dependencies`, and Yarn 2+ `dependenciesMeta` optional flags.
    blocks: list[dict[str, Any]] = []
    by_spec: dict[tuple[str, str], list[int]] = {}
    by_pkg: dict[str, list[int]] = {}

    current_headers: list[tuple[str, str, str]] = []
    current_target_pkgs: set[str] = set()
    current_version: str | None = None
    current_resolution_pkg: str | None = None
    current_deps: list[tuple[str, str]] = []
    current_optional_meta: set[str] = set()
    section: str | None = None
    section_indent = 0
    meta_pkg: str | None = None
    meta_indent = 0

    def _flush() -> None:
        if not current_headers:
            return
        idx = len(blocks)
        if current_resolution_pkg:
            pkgs_set: set[str] = {current_resolution_pkg}
        elif current_target_pkgs:
            pkgs_set = set(current_target_pkgs)
        else:
            pkgs_set = {pkg for pkg, _, _ in current_headers}
        workspace_rel: str | None = None
        for _, _, raw_spec in current_headers:
            if raw_spec.startswith("workspace:"):
                workspace_rel = raw_spec[len("workspace:") :].strip()
                break
        filtered_deps = [
            (dep_pkg, dep_spec)
            for dep_pkg, dep_spec in current_deps
            if dep_pkg not in current_optional_meta
        ]
        blocks.append(
            {
                "pkgs": sorted(pkgs_set),
                "version": current_version,
                "deps": filtered_deps,
                "workspace_rel": workspace_rel,
            }
        )
        indexed_pkgs: set[str] = set()
        for pkg, spec, raw_spec in current_headers:
            by_spec.setdefault((pkg, spec), []).append(idx)
            if raw_spec != spec:
                by_spec.setdefault((pkg, raw_spec), []).append(idx)
            if pkg not in indexed_pkgs:
                indexed_pkgs.add(pkg)
                by_pkg.setdefault(pkg, []).append(idx)
        if current_resolution_pkg and current_resolution_pkg not in indexed_pkgs:
            by_pkg.setdefault(current_resolution_pkg, []).append(idx)

    for raw_line in text.splitlines():
        if not raw_line or raw_line.lstrip().startswith("#"):
            continue
        if raw_line[0] not in (" ", "\t"):
            _flush()
            current_headers = []
            current_target_pkgs = set()
            current_version = None
            current_resolution_pkg = None
            current_deps = []
            current_optional_meta = set()
            section = None
            section_indent = 0
            meta_pkg = None
            meta_indent = 0
            stripped_header = raw_line.rstrip()
            if not stripped_header.endswith(":"):
                continue
            header_body = stripped_header[:-1].strip()
            if header_body == "__metadata":
                continue
            if header_body.startswith('"') and header_body.endswith('"'):
                header_body = header_body[1:-1]
            for segment in header_body.split(","):
                parsed = _split_pkg_and_spec(segment)
                if parsed is None:
                    continue
                pkg, raw_spec = parsed
                norm_spec = _normalize_yarn_spec(raw_spec)
                current_headers.append((pkg, norm_spec, raw_spec))
                alias = parse_npm_alias_spec(raw_spec)
                if alias is not None:
                    alias_pkg, alias_range = alias
                    current_headers.append((alias_pkg, alias_range, raw_spec))
                    current_target_pkgs.add(alias_pkg)
                else:
                    current_target_pkgs.add(pkg)
            continue

        if not current_headers:
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" \t"))
        stripped = raw_line.strip()

        if section is not None and indent <= section_indent:
            section = None
            meta_pkg = None

        if section is None:
            if stripped in (
                "dependencies:",
                "optionalDependencies:",
                "peerDependencies:",
                "peerDependenciesMeta:",
                "dependenciesMeta:",
            ):
                section = stripped[:-1]
                section_indent = indent
                meta_pkg = None
                continue
            if current_version is None:
                ver_match = _YARN_VERSION_RE.match(stripped)
                if ver_match:
                    current_version = ver_match.group(1).strip()
                    continue
            if current_resolution_pkg is None:
                res_match = _YARN_RESOLUTION_RE.match(stripped)
                if res_match:
                    res_parsed = _split_pkg_and_spec(res_match.group(1))
                    if res_parsed is not None:
                        current_resolution_pkg = res_parsed[0]
            continue

        if section == "dependencies":
            dep_match = _YARN_DEP_ENTRY_RE.match(stripped)
            if dep_match:
                dep_pkg = dep_match.group(1).strip()
                dep_spec = dep_match.group(2).strip().strip('"').strip("'")
                if dep_pkg:
                    current_deps.append((dep_pkg, dep_spec))
        elif section == "dependenciesMeta":
            if meta_pkg is not None and indent <= meta_indent:
                meta_pkg = None
            if meta_pkg is None:
                if stripped.endswith(":"):
                    raw_key = stripped[:-1].strip().strip('"').strip("'")
                    parsed_key = _split_pkg_and_spec(raw_key)
                    meta_pkg = parsed_key[0] if parsed_key is not None else raw_key
                    meta_indent = indent
            else:
                if stripped == "optional: true":
                    current_optional_meta.add(meta_pkg)

    _flush()

    queue: deque[int] = deque()
    ws_queue: deque[tuple[str, str | None]] = deque()
    visited_blocks: set[int] = set()
    visited_ws: set[str] = set()
    seen_lookups: set[tuple[str, str]] = set()
    seen_by_pkg: set[str] = set()

    def _resolve_workspace_deps(
        pkg_name: str, ws_rel: str | None = None
    ) -> tuple[str, list[tuple[str, str]]] | None:
        deps: list[tuple[str, str]] | None = None
        visit_key: str | None = None
        if ws_rel is not None:
            clean_rel = os.path.normpath(ws_rel).replace("\\", "/").strip("/")
            if clean_rel in ("", "."):
                clean_rel = "."
            visit_key = f"rel:{clean_rel}"
            deps = ws_deps_by_rel.get(clean_rel)
            if deps is None and ws_root is not None:
                source_resolved = (source or ws_root).resolve()
                target_dir = Path(os.path.normpath(ws_root.resolve() / clean_rel))
                if target_dir.is_relative_to(source_resolved):
                    doc = _read_safe_json_manifest(
                        target_dir / "package.json", source_resolved
                    )
                    if doc is not None:
                        deps = []
                        raw_deps = doc.get("dependencies")
                        if isinstance(raw_deps, Mapping):
                            for k, v in raw_deps.items():
                                dep_n = str(k).strip()
                                dep_s = str(v).strip() if isinstance(v, str) else ""
                                if dep_n:
                                    deps.append((dep_n, dep_s))
        if deps is None and pkg_name in ws_deps_by_name:
            visit_key = f"name:{pkg_name}"
            deps = ws_deps_by_name[pkg_name]
        if deps is None or visit_key is None:
            return None
        return visit_key, deps

    def _enqueue(pkg: str, spec: str | None = None) -> None:
        raw_spec = (spec or "").strip().strip('"').strip("'")
        lookup_key = (pkg, raw_spec)
        if lookup_key in seen_lookups:
            return
        seen_lookups.add(lookup_key)

        alias = parse_npm_alias_spec(raw_spec)
        if alias is not None:
            alias_pkg, alias_range = alias
            if _is_known_or_gated_native_addon(alias_pkg, alias_range):
                found.add(alias_pkg)
            matched_alias = (
                by_spec.get((pkg, raw_spec), [])
                or by_spec.get((alias_pkg, alias_range), [])
            )
            if not matched_alias and alias_pkg not in seen_by_pkg:
                seen_by_pkg.add(alias_pkg)
                matched_alias = by_pkg.get(alias_pkg, [])
            for idx in matched_alias:
                if idx not in visited_blocks:
                    queue.append(idx)
            return

        if pkg in ws_deps_by_name and (
            raw_spec.startswith("workspace:") or pkg not in by_pkg
        ):
            ws_rel = (
                raw_spec[len("workspace:") :].strip()
                if raw_spec.startswith("workspace:")
                and raw_spec[len("workspace:") :].strip() not in ("", "^", "~", "*")
                else None
            )
            ws_queue.append((pkg, ws_rel))
            return

        norm_spec = _normalize_yarn_spec(raw_spec) if raw_spec else ""
        matched: list[int] = []
        if raw_spec:
            matched = by_spec.get((pkg, raw_spec), [])
        if not matched and norm_spec:
            matched = by_spec.get((pkg, norm_spec), [])
        if not matched and pkg not in seen_by_pkg:
            seen_by_pkg.add(pkg)
            matched = by_pkg.get(pkg, [])
        for idx in matched:
            if idx not in visited_blocks:
                queue.append(idx)

    for pkg, specs in runtime_dep_specs.items():
        if specs:
            for spec in specs:
                _enqueue(pkg, spec)
        else:
            _enqueue(pkg)

    while queue or ws_queue:
        while ws_queue:
            ws_pkg, ws_rel = ws_queue.popleft()
            resolved_ws = _resolve_workspace_deps(ws_pkg, ws_rel)
            if resolved_ws is None:
                continue
            visit_key, ws_deps = resolved_ws
            if visit_key in visited_ws:
                continue
            visited_ws.add(visit_key)
            for dep_pkg, dep_spec in ws_deps:
                _enqueue(dep_pkg, dep_spec)
        if not queue:
            break
        idx = queue.popleft()
        if idx in visited_blocks:
            continue
        visited_blocks.add(idx)
        block = blocks[idx]
        ws_rel = block.get("workspace_rel")
        if ws_rel is not None:
            # In Yarn 2+, a workspace lockfile block merges devDependencies into
            # `dependencies`; follow only runtime `dependencies` from its package.json.
            pkg_name = block["pkgs"][0] if block["pkgs"] else ""
            ws_queue.append((pkg_name, ws_rel))
            continue
        version = block["version"]
        for pkg in block["pkgs"]:
            if _is_known_or_gated_native_addon(pkg, version):
                found.add(pkg)
        for dep_pkg, dep_spec in block["deps"]:
            _enqueue(dep_pkg, dep_spec)

    return found


def lockfile_contains_package(
    lock_name: str, text: str, package: str
) -> bool | None:
    """Return whether ``package`` appears as an actual package key/entry in ``lock_name``.

    Returns ``None`` when the lockfile cannot be parsed cleanly.
    """
    if lock_name in {"package-lock.json", "npm-shrinkwrap.json"}:
        try:
            doc = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(doc, dict):
            return None
        packages = doc.get("packages")
        if isinstance(packages, dict):
            for pkg_key, entry in packages.items():
                if not pkg_key:
                    continue
                name = _package_name_from_npm_path(
                    str(pkg_key), entry if isinstance(entry, dict) else {}
                )
                if name == package:
                    return True
        deps_root = doc.get("dependencies")
        if isinstance(deps_root, dict):
            stack: list[dict[str, Any]] = [deps_root]
            seen_ids: set[int] = set()
            while stack:
                deps = stack.pop()
                if id(deps) in seen_ids:
                    continue
                seen_ids.add(id(deps))
                for dep_name, entry in deps.items():
                    if str(dep_name).strip() == package:
                        return True
                    if isinstance(entry, dict):
                        raw_ver = entry.get("version")
                        if isinstance(raw_ver, str):
                            alias = parse_npm_alias_spec(raw_ver.strip())
                            if alias is not None and alias[0] == package:
                                return True
                        nested = entry.get("dependencies")
                        if isinstance(nested, dict):
                            stack.append(nested)
        return False

    if lock_name == "pnpm-lock.yaml":
        try:
            docs = list(yaml.load_all(text, Loader=_YAML_LOADER))
        except (yaml.YAMLError, RecursionError, ValueError):
            return None
        parsed_any = False
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            parsed_any = True
            for section in ("packages", "snapshots"):
                mapping = doc.get(section)
                if not isinstance(mapping, dict):
                    continue
                for raw_key, entry in mapping.items():
                    key_str = str(raw_key).strip()
                    if _pnpm_package_name_from_key(key_str) == package:
                        return True
                    if isinstance(entry, dict):
                        entry_name = entry.get("name")
                        if isinstance(entry_name, str) and entry_name.strip() == package:
                            return True
            dep_owners: list[dict[str, Any]] = [doc]
            importers = doc.get("importers")
            if isinstance(importers, dict):
                dep_owners.extend(
                    value for value in importers.values() if isinstance(value, dict)
                )
            for owner in dep_owners:
                for dep_section in (
                    "dependencies",
                    "devDependencies",
                    "optionalDependencies",
                ):
                    deps = owner.get(dep_section)
                    if not isinstance(deps, dict):
                        continue
                    for dep_name, raw_val in deps.items():
                        if str(dep_name).strip() == package:
                            return True
                        ver = (
                            raw_val.get("version")
                            if isinstance(raw_val, dict)
                            else raw_val
                        )
                        if isinstance(ver, str):
                            ver_str = ver.strip()
                            alias = parse_npm_alias_spec(ver_str)
                            if alias is not None and alias[0] == package:
                                return True
                            if _pnpm_package_name_from_key(ver_str) == package:
                                return True
        return False if parsed_any else None

    if lock_name == "yarn.lock":
        for raw_line in text.splitlines():
            if not raw_line or raw_line.lstrip().startswith("#"):
                continue
            if raw_line[0] not in (" ", "\t"):
                stripped_header = raw_line.rstrip()
                if not stripped_header.endswith(":"):
                    continue
                header_body = stripped_header[:-1].strip()
                if header_body == "__metadata":
                    continue
                if (
                    len(header_body) >= 2
                    and header_body[0] == header_body[-1]
                    and header_body[0] in {'"', "'"}
                ):
                    header_body = header_body[1:-1]
                for segment in header_body.split(","):
                    parsed = _split_pkg_and_spec(segment)
                    if parsed is None:
                        continue
                    pkg, raw_spec = parsed
                    if pkg == package:
                        return True
                    alias = parse_npm_alias_spec(raw_spec)
                    if alias is not None and alias[0] == package:
                        return True
            else:
                res_match = _YARN_RESOLUTION_RE.match(raw_line.strip())
                if res_match:
                    res_parsed = _split_pkg_and_spec(res_match.group(1))
                    if res_parsed is not None:
                        if res_parsed[0] == package:
                            return True
                        res_alias = parse_npm_alias_spec(res_parsed[1])
                        if res_alias is not None and res_alias[0] == package:
                            return True
        return False

    return None


def lockfile_path_contains_package(
    lock_path: Path, package: str, *, source: Path | None = None
) -> bool | None:
    """Read ``lock_path`` within size/root bounds and check whether it contains ``package``."""
    text = _read_bounded_text(lock_path, source)
    if text is None:
        return None
    return lockfile_contains_package(lock_path.name, text, package)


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
                alias = (
                    parse_npm_alias_spec(raw_spec.strip())
                    if isinstance(raw_spec, str)
                    else None
                )
                if alias is not None:
                    if _is_known_or_gated_native_addon(alias[0], alias[1]):
                        found.add(alias[0])
                elif pkg in KNOWN_NATIVE_ADDON_PACKAGES:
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
                    ws_root=lock_path.parent,
                    manifests=manifests,
                    source=source,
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
