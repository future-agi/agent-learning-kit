"""Safe static planning for compiling unbuilt local TypeScript workspace dependencies.

Keeps ALK's ``--ignore-scripts`` install-time security invariant intact by admitting only
lockfile-installed ``tsc`` / ``tsc-multi`` builds whose JSON/JSONC configuration files are
validated purely as data before any sandbox execution.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .instrumentation_evidence import names_workspace_member


class NodeWorkspaceCompileError(RuntimeError):
    """Raised when an unbuilt Node workspace dependency cannot be safely compiled."""


_NODE_WORKSPACE_DIST_PROBE = (
    "import pathlib, sys\n"
    "root = pathlib.Path.cwd().resolve()\n"
    "def ok(rel):\n"
    "    p = pathlib.Path(rel)\n"
    "    cands = (\n"
    "        [p]\n"
    "        if p.suffix\n"
    "        else [\n"
    "            p,\n"
    "            pathlib.Path(rel + '.js'),\n"
    "            pathlib.Path(rel + '.mjs'),\n"
    "            pathlib.Path(rel + '.cjs'),\n"
    "            p / 'index.js',\n"
    "        ]\n"
    "    )\n"
    "    return any(c.is_file() and c.resolve().is_relative_to(root) for c in cands)\n"
    "missing = [p for p in sys.argv[1:] if not ok(p)]\n"
    "if missing:\n"
    "    sys.exit('workspace dist missing after compile: ' + ', '.join(missing))\n"
)
_NODE_SHELL_META_RE = re.compile(r"(?:&&|\|\||[;|`><\n\r]|\$\()")
_NODE_TS_DECL_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")
_NODE_TS_OUTPUT_PATH_KEYS = (
    "outDir",
    "declarationDir",
    "tsBuildInfoFile",
    "outFile",
    "out",
)
_NODE_EXPORT_CONDITIONS = frozenset(
    {"node", "import", "require", "default", "module-sync"}
)
# Only prune directories that can never be workspace members (`names_workspace_member` filters the rest).
_NODE_WORKSPACE_SCAN_SKIP = frozenset({"node_modules", ".git"})


def _skip_ws_and_comments(text: str, pos: int) -> int:
    """Advance ``pos`` past JSONC whitespace, ``//`` line comments, and ``/* */`` block comments."""
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch in " \t\r\n":
            pos += 1
        elif ch == "/" and pos + 1 < n and text[pos + 1] == "/":
            pos += 2
            while pos < n and text[pos] not in ("\n", "\r"):
                pos += 1
        elif ch == "/" and pos + 1 < n and text[pos + 1] == "*":
            pos += 2
            while pos + 1 < n and not (text[pos] == "*" and text[pos + 1] == "/"):
                pos += 1
            pos += 2 if pos + 1 < n else 1
        else:
            break
    return pos


def _strip_jsonc(text: str) -> str:
    """Strip JSONC comments (``//`` and ``/* */``) and trailing commas outside string literals."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] in ("/", "*"):
            i = _skip_ws_and_comments(text, i)
        elif ch == ",":
            nxt = _skip_ws_and_comments(text, i + 1)
            if nxt < n and text[nxt] in "}]":
                i += 1
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _node_safe_rel_path(
    base: Path, raw: str, *, boundary: Path, error_code: str
) -> Path:
    """Resolve a relative path under ``base`` refusing symlinks, escapes, backslashes, and NUL."""
    if not raw or "\x00" in raw or "\\" in raw:
        raise NodeWorkspaceCompileError(error_code)
    rel = Path(raw)
    if rel.is_absolute():
        raise NodeWorkspaceCompileError(error_code)
    cur = base
    for part in rel.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            cur = cur.parent
            if not cur.resolve().is_relative_to(boundary):
                raise NodeWorkspaceCompileError(error_code)
            continue
        cur = cur / part
        if cur.is_symlink():
            raise NodeWorkspaceCompileError(error_code)
    resolved = cur.resolve()
    if not resolved.is_relative_to(boundary):
        raise NodeWorkspaceCompileError(error_code)
    return resolved


def _node_package_entry_targets(
    pkg_dir: Path, source: Path, manifest: dict[str, Any]
) -> list[str]:
    """Return normalized package-relative Node runtime entry targets declared by ``manifest``."""
    raw_targets: list[str] = []

    def walk_exports(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, str):
            raw_targets.append(node)
        elif isinstance(node, list):
            for item in node:
                walk_exports(item)
        elif isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str):
                    continue
                if key.startswith(".") or key in _NODE_EXPORT_CONDITIONS:
                    walk_exports(value)

    if "exports" in manifest and manifest["exports"] is not None:
        walk_exports(manifest["exports"])
    if isinstance(manifest.get("main"), str) and manifest["main"].strip():
        raw_targets.append(manifest["main"].strip())
    if isinstance(manifest.get("module"), str) and manifest["module"].strip():
        raw_targets.append(manifest["module"].strip())

    targets: list[str] = []
    seen: set[str] = set()
    for raw in raw_targets:
        text = raw.strip()
        if not text or "*" in text or text.endswith(_NODE_TS_DECL_SUFFIXES):
            continue
        if ".." in Path(text).parts:
            raise NodeWorkspaceCompileError("runtime_node_manifest_unsafe")
        resolved = _node_safe_rel_path(
            pkg_dir, text, boundary=pkg_dir, error_code="runtime_node_manifest_unsafe"
        )
        if not resolved.is_relative_to(source):
            raise NodeWorkspaceCompileError("runtime_node_manifest_unsafe")
        norm = resolved.relative_to(pkg_dir).as_posix()
        if norm not in seen:
            seen.add(norm)
            targets.append(norm)
    return targets


def _node_target_exists(pkg_dir: Path, source: Path, rel_target: str) -> bool:
    p = pkg_dir / rel_target
    candidates = (
        [p]
        if p.suffix
        else [
            p,
            pkg_dir / f"{rel_target}.js",
            pkg_dir / f"{rel_target}.mjs",
            pkg_dir / f"{rel_target}.cjs",
            p / "index.js",
        ]
    )
    for cand in candidates:
        if cand.is_symlink():
            raise NodeWorkspaceCompileError("runtime_node_manifest_unsafe")
        if cand.is_file() and cand.resolve().is_relative_to(source):
            return True
    return False


def _has_any_declared_deps(manifest: dict[str, Any]) -> bool:
    for section in ("dependencies", "optionalDependencies"):
        mapping = manifest.get(section)
        if isinstance(mapping, dict) and mapping:
            return True
    return False


def discover_node_workspace_packages(
    source: Path,
    ws_root: Path,
    ws_spec: dict[str, Any],
    *,
    load_manifest: Callable[[Path], dict[str, Any]],
) -> tuple[
    dict[str, tuple[Path, str, dict[str, Any]]], dict[str, tuple[Path, dict[str, Any]]]
]:
    """Map workspace package names and relative folders under ``ws_root``.

    Malformed or symlinked manifests belonging to unrelated workspace members are skipped during
    discovery so they cannot break planning for members that do not depend on them; any direct
    ``link:``/``file:`` or ``workspace:`` reference to a broken member still fails closed.
    """
    by_name: dict[str, tuple[Path, str, dict[str, Any]]] = {}
    by_rel: dict[str, tuple[Path, dict[str, Any]]] = {}
    for dirpath, dirnames, filenames in os.walk(ws_root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _NODE_WORKSPACE_SCAN_SKIP and not (current / d).is_symlink()
        ]
        if current == ws_root or "package.json" not in filenames:
            continue
        rel = current.relative_to(ws_root).as_posix()
        if not names_workspace_member(ws_spec, rel):
            continue
        pkg_path = current / "package.json"
        if pkg_path.is_symlink() or not pkg_path.resolve().is_relative_to(source):
            continue
        try:
            manifest = load_manifest(pkg_path)
        except Exception:
            continue
        by_rel[rel] = (current, manifest)
        name = manifest.get("name")
        if isinstance(name, str) and name.strip():
            by_name[name.strip()] = (current, rel, manifest)
    return by_name, by_rel


def _resolve_workspace_extends_tsconfig(
    ext_str: str,
    workspace_by_name: dict[str, tuple[Path, str, dict[str, Any]]],
    *,
    err_prefix: str,
    rel_posix: str,
) -> Path | None:
    """Resolve an ``extends`` specifier pointing to a local workspace package, if any."""
    parts = ext_str.split("/")
    if ext_str.startswith("@"):
        if len(parts) < 2:
            return None
        pkg_name = "/".join(parts[:2])
        sub_parts = parts[2:]
    else:
        pkg_name = parts[0]
        sub_parts = parts[1:]
    entry = workspace_by_name.get(pkg_name)
    if entry is None:
        return None
    pkg_dir = entry[0]
    sub_rel = "/".join(sub_parts) if sub_parts else "tsconfig.json"
    err_msg = f"{err_prefix}, and {rel_posix} extends an unsafe workspace path"
    if (
        not sub_rel
        or "\\" in sub_rel
        or "\x00" in sub_rel
        or ".." in Path(sub_rel).parts
    ):
        raise NodeWorkspaceCompileError(err_msg)
    cand = _node_safe_rel_path(pkg_dir, sub_rel, boundary=pkg_dir, error_code=err_msg)
    if cand.is_dir():
        cand = cand / "tsconfig.json"
    elif not cand.is_file() and not sub_rel.endswith(".json"):
        cand = _node_safe_rel_path(
            pkg_dir, f"{sub_rel}.json", boundary=pkg_dir, error_code=err_msg
        )
    return cand


def _check_ts_path_in_workspace(
    raw_val: Any,
    *,
    base_dir: Path,
    leaf_dir: Path,
    ws_root: Path,
    err_prefix: str,
    where: str,
    path_key: str,
    allow_glob: bool = False,
) -> None:
    """Verify a tsconfig path (or glob pattern when ``allow_glob=True``) stays inside ``ws_root``."""
    if (
        not isinstance(raw_val, str)
        or not raw_val.strip()
        or "\x00" in raw_val
        or "\\" in raw_val
    ):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and {where} has invalid {path_key}"
        )
    stripped = raw_val.strip()
    if "${configDir}" in stripped:
        if not stripped.startswith("${configDir}"):
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {where} has unsupported {path_key}"
            )
        tail = stripped.removeprefix("${configDir}").lstrip("/")
        if "${" in tail:
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {where} has unsupported {path_key}"
            )
        anchor = leaf_dir.resolve()
        rel_text = tail
    else:
        if "${" in stripped:
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {where} has unsupported {path_key}"
            )
        if Path(stripped).is_absolute():
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {where} sets {path_key} outside workspace root"
            )
        anchor = base_dir.resolve()
        rel_text = stripped

    if not rel_text:
        if not anchor.is_relative_to(ws_root):
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {where} sets {path_key} outside workspace root"
            )
        return

    parts = Path(rel_text).parts
    cur = anchor
    seen_glob = False
    for part in parts:
        if part in {"", "."}:
            continue
        if allow_glob and any(ch in part for ch in "*?[{"):
            seen_glob = True
            continue
        if seen_glob:
            if part == "..":
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and {where} sets {path_key} outside workspace root"
                )
            continue
        if part == "..":
            cur = cur.parent
            if not cur.resolve().is_relative_to(ws_root):
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and {where} sets {path_key} outside workspace root"
                )
            continue
        cur = cur / part
        if cur.is_symlink():
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {where} sets {path_key} outside workspace root"
            )
    if not cur.resolve().is_relative_to(ws_root):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and {where} sets {path_key} outside workspace root"
        )


def _validate_tsconfig_chain(
    ws_root: Path,
    tsconfig_path: Path,
    *,
    active: set[Path],
    cache: dict[tuple[Path, Path], dict[str, Any]],
    required_files: list[str],
    pkg_name: str,
    missing_sample: str,
    workspace_by_name: dict[str, tuple[Path, str, dict[str, Any]]] | None = None,
    leaf_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate a tsconfig JSONC file, its ``extends`` chain (local + workspace), and ``references``."""
    err_prefix = f"runtime_node_workspace_unbuilt: {pkg_name} exports {missing_sample}"
    if tsconfig_path.is_symlink() or not tsconfig_path.is_file():
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsconfig is missing or unsafe"
        )
    resolved = tsconfig_path.resolve()
    if not resolved.is_relative_to(ws_root):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsconfig escapes the workspace root"
        )
    effective_leaf_dir = resolved.parent if leaf_dir is None else leaf_dir
    if resolved in active:
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsconfig extends forms a cycle"
        )
    cache_key = (resolved, effective_leaf_dir)
    if cache_key in cache:
        return cache[cache_key]

    rel_posix = resolved.relative_to(ws_root).as_posix()
    if rel_posix not in required_files:
        required_files.append(rel_posix)

    try:
        doc = json.loads(_strip_jsonc(resolved.read_text(encoding="utf-8")))
    except (OSError, ValueError, UnicodeError) as exc:
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and {rel_posix} is not valid JSONC"
        ) from exc
    if not isinstance(doc, dict):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and {rel_posix} must be a JSON object"
        )

    active.add(resolved)
    try:
        effective_options: dict[str, Any] = {}
        raw_extends = doc.get("extends")
        extends_list: list[str] = []
        if isinstance(raw_extends, str):
            extends_list = [raw_extends]
        elif isinstance(raw_extends, list) and all(
            isinstance(x, str) for x in raw_extends
        ):
            extends_list = list(raw_extends)
        elif raw_extends is not None:
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {rel_posix} has invalid extends"
            )

        for ext in extends_list:
            ext_str = ext.strip()
            if not ext_str:
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and {rel_posix} has empty extends"
                )
            cand: Path | None = None
            if ext_str.startswith((".", "/")):
                if ext_str.startswith("/") or "\\" in ext_str or "\x00" in ext_str:
                    raise NodeWorkspaceCompileError(
                        f"{err_prefix}, and {rel_posix} extends an unsafe path"
                    )
                cand = resolved.parent / ext_str
                if not cand.is_file() and not ext_str.endswith(".json"):
                    cand = resolved.parent / f"{ext_str}.json"
            else:
                if (
                    "\\" in ext_str
                    or "\x00" in ext_str
                    or ext_str.startswith("-")
                    or ".." in Path(ext_str).parts
                ):
                    raise NodeWorkspaceCompileError(
                        f"{err_prefix}, and {rel_posix} extends an unsafe path"
                    )
                if workspace_by_name:
                    cand = _resolve_workspace_extends_tsconfig(
                        ext_str,
                        workspace_by_name,
                        err_prefix=err_prefix,
                        rel_posix=rel_posix,
                    )
                # shortcut: bare non-workspace npm extends (e.g. `@tsconfig/node20/tsconfig.json`)
                # resolve from `node_modules`, which is not installed yet at plan time. Allowing
                # them keeps standard `@tsconfig/*` bases working; local/workspace overrides are
                # validated statically here and the post-compile dist probe enforces ws_root output.
            if cand is not None:
                base_opts = _validate_tsconfig_chain(
                    ws_root,
                    cand,
                    active=active,
                    cache=cache,
                    required_files=required_files,
                    pkg_name=pkg_name,
                    missing_sample=missing_sample,
                    workspace_by_name=workspace_by_name,
                    leaf_dir=effective_leaf_dir,
                )
                effective_options.update(base_opts)

        own_options = doc.get("compilerOptions")
        if own_options is not None:
            if not isinstance(own_options, dict):
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and {rel_posix} has invalid compilerOptions"
                )
            for path_key in _NODE_TS_OUTPUT_PATH_KEYS:
                if path_key in own_options:
                    _check_ts_path_in_workspace(
                        own_options[path_key],
                        base_dir=resolved.parent,
                        leaf_dir=effective_leaf_dir,
                        ws_root=ws_root,
                        err_prefix=err_prefix,
                        where=rel_posix,
                        path_key=path_key,
                    )
            effective_options.update(own_options)

        if effective_options.get("noEmit") is True:
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {rel_posix} sets noEmit: true"
            )
        if effective_options.get("plugins"):
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and {rel_posix} configures compilerOptions.plugins"
            )

        # Validate `files` and `include` so tsc without an explicit outDir cannot emit next to
        # sources pulled from outside the workspace root.
        for list_key, allow_glob in (("files", False), ("include", True)):
            raw_list = doc.get(list_key)
            if raw_list is not None:
                if not isinstance(raw_list, list):
                    raise NodeWorkspaceCompileError(
                        f"{err_prefix}, and {rel_posix} has invalid {list_key}"
                    )
                for entry in raw_list:
                    _check_ts_path_in_workspace(
                        entry,
                        base_dir=resolved.parent,
                        leaf_dir=effective_leaf_dir,
                        ws_root=ws_root,
                        err_prefix=err_prefix,
                        where=rel_posix,
                        path_key=list_key,
                        allow_glob=allow_glob,
                    )

        refs = doc.get("references")
        if refs is not None:
            if not isinstance(refs, list):
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and {rel_posix} has invalid references"
                )
            for ref in refs:
                if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
                    raise NodeWorkspaceCompileError(
                        f"{err_prefix}, and {rel_posix} has invalid reference entry"
                    )
                ref_raw = ref["path"].strip()
                ref_target = _node_safe_rel_path(
                    resolved.parent,
                    ref_raw,
                    boundary=ws_root,
                    error_code=f"{err_prefix}, and {rel_posix} references a path outside workspace root",
                )
                ref_tsconfig = (
                    ref_target / "tsconfig.json" if ref_target.is_dir() else ref_target
                )
                _validate_tsconfig_chain(
                    ws_root,
                    ref_tsconfig,
                    active=active,
                    cache=cache,
                    required_files=required_files,
                    pkg_name=pkg_name,
                    missing_sample=missing_sample,
                    workspace_by_name=workspace_by_name,
                    leaf_dir=None,
                )

        cache[cache_key] = effective_options
        return effective_options
    finally:
        active.discard(resolved)


def _validate_tsc_multi_config(
    ws_root: Path,
    config_path: Path,
    *,
    required_files: list[str],
    pkg_name: str,
    missing_sample: str,
    workspace_by_name: dict[str, tuple[Path, str, dict[str, Any]]] | None = None,
) -> list[Path]:
    """Validate ``tsc-multi.json`` strictly as data (forbidding ``compiler`` and escaping paths)."""
    err_prefix = f"runtime_node_workspace_unbuilt: {pkg_name} exports {missing_sample}"
    if config_path.is_symlink() or not config_path.is_file():
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json is missing or unsafe"
        )
    resolved = config_path.resolve()
    if not resolved.is_relative_to(ws_root):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json escapes workspace root"
        )
    try:
        doc = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json is invalid JSON"
        ) from exc
    if not isinstance(doc, dict):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json must be a JSON object"
        )
    if "compiler" in doc:
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json declares a custom compiler module"
        )
    unknown_keys = set(doc) - {"projects", "targets", "maxWorkers"}
    if unknown_keys:
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json contains unsupported keys"
        )
    if "maxWorkers" in doc and (
        isinstance(doc["maxWorkers"], bool)
        or not isinstance(doc["maxWorkers"], int)
        or doc["maxWorkers"] < 1
    ):
        raise NodeWorkspaceCompileError(
            f"{err_prefix}, and tsc-multi.json has invalid maxWorkers"
        )
    targets = doc.get("targets")
    if targets is not None:
        if not isinstance(targets, list) or not all(
            isinstance(t, dict) for t in targets
        ):
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and tsc-multi.json has invalid targets"
            )
        for target in targets:
            if "compiler" in target or target.get("noEmit") is True:
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and tsc-multi.json target is not supported"
                )
            for path_key in _NODE_TS_OUTPUT_PATH_KEYS:
                if path_key in target:
                    _check_ts_path_in_workspace(
                        target[path_key],
                        base_dir=resolved.parent,
                        leaf_dir=resolved.parent,
                        ws_root=ws_root,
                        err_prefix=err_prefix,
                        where="tsc-multi.json target",
                        path_key=path_key,
                    )
    raw_projects = doc.get("projects")
    project_tsconfigs: list[Path] = []
    if raw_projects is not None:
        if not isinstance(raw_projects, list) or not all(
            isinstance(p, str) and p.strip() for p in raw_projects
        ):
            raise NodeWorkspaceCompileError(
                f"{err_prefix}, and tsc-multi.json has invalid projects"
            )
        active: set[Path] = set()
        cache: dict[tuple[Path, Path], dict[str, Any]] = {}
        for raw_proj in raw_projects:
            proj_str = raw_proj.strip()
            if any(ch in proj_str for ch in "*?[{"):
                raise NodeWorkspaceCompileError(
                    f"{err_prefix}, and tsc-multi.json project globs are not supported"
                )
            target_path = _node_safe_rel_path(
                resolved.parent,
                proj_str,
                boundary=ws_root,
                error_code=f"{err_prefix}, and tsc-multi.json project escapes workspace root",
            )
            tsconfig_path = (
                target_path / "tsconfig.json" if target_path.is_dir() else target_path
            )
            _validate_tsconfig_chain(
                ws_root,
                tsconfig_path,
                active=active,
                cache=cache,
                required_files=required_files,
                pkg_name=pkg_name,
                missing_sample=missing_sample,
                workspace_by_name=workspace_by_name,
            )
            project_tsconfigs.append(tsconfig_path.resolve())
    else:
        default_tsconfig = resolved.parent / "tsconfig.json"
        _validate_tsconfig_chain(
            ws_root,
            default_tsconfig,
            active=set(),
            cache={},
            required_files=required_files,
            pkg_name=pkg_name,
            missing_sample=missing_sample,
            workspace_by_name=workspace_by_name,
        )
        project_tsconfigs.append(default_tsconfig.resolve())

    rel_cfg = resolved.relative_to(ws_root).as_posix()
    if rel_cfg not in required_files:
        required_files.append(rel_cfg)
    return project_tsconfigs


def _node_admitted_compile(
    ws_root: Path,
    pkg_dir: Path,
    pkg_manifest: dict[str, Any],
    *,
    pkg_name: str,
    missing_sample: str,
    required_files: list[str],
    workspace_by_name: dict[str, tuple[Path, str, dict[str, Any]]] | None = None,
) -> tuple[str, list[str]]:
    """Admit a safe per-package TypeScript compiler command from ``scripts.build``."""
    unsupported_msg = (
        f"runtime_node_workspace_unbuilt: {pkg_name} exports {missing_sample}, "
        "which is not in the source and its build script is not a supported compiler; "
        "commit the build output"
    )
    scripts = pkg_manifest.get("scripts")
    raw_build = scripts.get("build") if isinstance(scripts, dict) else None
    if not isinstance(raw_build, str) or not raw_build.strip():
        raise NodeWorkspaceCompileError(unsupported_msg)
    if _NODE_SHELL_META_RE.search(raw_build):
        raise NodeWorkspaceCompileError(unsupported_msg)
    try:
        tokens = shlex.split(raw_build)
    except ValueError as exc:
        raise NodeWorkspaceCompileError(unsupported_msg) from exc
    if not tokens:
        raise NodeWorkspaceCompileError(unsupported_msg)

    head = tokens[0]
    rest = tokens[1:]
    active: set[Path] = set()
    cache: dict[tuple[Path, Path], dict[str, Any]] = {}

    def _check_tsconfig(tsconfig_path: Path) -> None:
        _validate_tsconfig_chain(
            ws_root,
            tsconfig_path,
            active=active,
            cache=cache,
            required_files=required_files,
            pkg_name=pkg_name,
            missing_sample=missing_sample,
            workspace_by_name=workspace_by_name,
        )

    def _check_pkg_rel_tsconfig(rel_arg: str) -> None:
        if (
            not rel_arg
            or rel_arg.startswith("-")
            or "\\" in rel_arg
            or "\x00" in rel_arg
        ):
            raise NodeWorkspaceCompileError(unsupported_msg)
        path_obj = Path(rel_arg)
        if path_obj.is_absolute() or ".." in path_obj.parts:
            raise NodeWorkspaceCompileError(unsupported_msg)
        target = _node_safe_rel_path(
            pkg_dir, rel_arg, boundary=pkg_dir, error_code=unsupported_msg
        )
        _check_tsconfig(target / "tsconfig.json" if target.is_dir() else target)

    if head == "tsc":
        if not rest:
            _check_tsconfig(pkg_dir / "tsconfig.json")
            return ("tsc", [])
        if len(rest) == 2 and rest[0] in ("-p", "--project"):
            _check_pkg_rel_tsconfig(rest[1])
            return ("tsc", rest)
        if rest[0] in ("-b", "--build"):
            proj_args = rest[1:]
            if not proj_args:
                _check_tsconfig(pkg_dir / "tsconfig.json")
            else:
                for rel_arg in proj_args:
                    _check_pkg_rel_tsconfig(rel_arg)
            return ("tsc", rest)
        raise NodeWorkspaceCompileError(unsupported_msg)

    if head == "tsc-multi":
        if not rest or (
            len(rest) == 2
            and rest[0] == "--maxWorkers"
            and rest[1].isdigit()
            and int(rest[1]) >= 1
        ):
            _validate_tsc_multi_config(
                ws_root,
                pkg_dir / "tsc-multi.json",
                required_files=required_files,
                pkg_name=pkg_name,
                missing_sample=missing_sample,
                workspace_by_name=workspace_by_name,
            )
            return ("tsc-multi", rest)
        raise NodeWorkspaceCompileError(unsupported_msg)

    raise NodeWorkspaceCompileError(unsupported_msg)


def _topo_order_unbuilt_packages(
    reachable_local: list[str],
    graph: dict[str, list[str]],
    missing_by_rel: dict[str, list[str]],
    member_rel: str,
) -> list[str]:
    """Order unbuilt workspace packages via iterative Tarjan's SCC, refusing cycles touching unbuilt packages."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []

    for start in sorted(reachable_local):
        if start in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = []
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)
        call_stack.append((start, sorted(graph.get(start, [])), 0))

        while call_stack:
            v, neighbors, idx = call_stack[-1]
            if idx < len(neighbors):
                w = neighbors[idx]
                call_stack[-1] = (v, neighbors, idx + 1)
                if w == member_rel:
                    continue
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(graph.get(w, [])), 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)

    # Catch cycles of the form member -> ... -> unbuilt -> ... -> member.
    reachable_from_unbuilt: set[str] = set()
    rqueue = sorted(missing_by_rel)
    while rqueue:
        cur = rqueue.pop()
        for dep in sorted(graph.get(cur, [])):
            if dep == member_rel:
                raise NodeWorkspaceCompileError(
                    f"runtime_node_workspace_unbuilt: cycle in local workspace dependencies involving {member_rel}"
                )
            if dep not in reachable_from_unbuilt:
                reachable_from_unbuilt.add(dep)
                rqueue.append(dep)

    # Tarjan emits SCCs in reverse topological order (dependencies before dependents).
    topo: list[str] = []
    for comp in sccs:
        has_cycle = len(comp) > 1 or (
            len(comp) == 1 and comp[0] in graph.get(comp[0], [])
        )
        if has_cycle and any(n in missing_by_rel for n in comp):
            raise NodeWorkspaceCompileError(
                f"runtime_node_workspace_unbuilt: cycle in local workspace dependencies involving {sorted(comp)[0]}"
            )
        for node in sorted(comp):
            if node in missing_by_rel:
                topo.append(node)
    return topo


def plan_node_workspace_compile(
    source: Path,
    ws_root: Path,
    ws_manifest: dict[str, Any],
    ws_spec: dict[str, Any],
    member: Path,
    member_manifest: dict[str, Any],
    *,
    load_manifest: Callable[[Path], dict[str, Any]],
    source_process_wrapper: tuple[str, ...],
    node_workspace_bin: tuple[str, ...],
) -> tuple[list[list[str]], list[str]]:
    """Plan safe TypeScript compile steps for unbuilt local workspace dependencies.

    Returns ``(build_steps, required_ws_files)`` where ``required_ws_files`` are paths
    relative to ``ws_root`` that sealing must keep.
    """
    if not _has_any_declared_deps(member_manifest):
        return [], []

    by_name, by_rel = discover_node_workspace_packages(
        source, ws_root, ws_spec, load_manifest=load_manifest
    )
    member_rel = member.relative_to(ws_root).as_posix()

    def _local_dep_rels(
        pkg_dir: Path, pkg_rel: str, manifest: dict[str, Any]
    ) -> list[str]:
        deps: list[str] = []
        seen_deps: set[str] = set()
        for section in ("dependencies", "optionalDependencies"):
            mapping = manifest.get(section)
            if not isinstance(mapping, dict):
                continue
            for dep_name, raw_spec in mapping.items():
                if not isinstance(dep_name, str) or not isinstance(raw_spec, str):
                    continue
                spec = raw_spec.strip()
                target_rel: str | None = None
                if spec.startswith("workspace:"):
                    entry = by_name.get(dep_name)
                    if entry is None:
                        raise NodeWorkspaceCompileError(
                            f"runtime_node_workspace_unbuilt: {pkg_rel} references missing workspace package {dep_name}"
                        )
                    target_rel = entry[1]
                elif spec.startswith(("link:", "file:")):
                    raw_path = spec.split(":", 1)[1]
                    resolved_dep = _node_safe_rel_path(
                        pkg_dir,
                        raw_path,
                        boundary=source,
                        error_code=(
                            f"runtime_node_workspace_unbuilt: {pkg_rel} dependency {dep_name} "
                            "escapes the source tree"
                        ),
                    )
                    if not resolved_dep.is_relative_to(ws_root):
                        raise NodeWorkspaceCompileError(
                            f"runtime_node_workspace_unbuilt: {pkg_rel} dependency {dep_name} "
                            "points outside the workspace root"
                        )
                    dep_pkg_json = resolved_dep / "package.json"
                    if (
                        dep_pkg_json.is_symlink()
                        or not dep_pkg_json.resolve().is_relative_to(source)
                    ):
                        raise NodeWorkspaceCompileError("runtime_node_manifest_unsafe")
                    if dep_pkg_json.is_file():
                        target_rel = resolved_dep.relative_to(ws_root).as_posix()
                        if target_rel not in by_rel and target_rel != ".":
                            by_rel[target_rel] = (
                                resolved_dep,
                                load_manifest(dep_pkg_json),
                            )
                elif dep_name in by_name:
                    target_rel = by_name[dep_name][1]

                if (
                    target_rel is not None
                    and target_rel != "."
                    and target_rel not in seen_deps
                ):
                    seen_deps.add(target_rel)
                    deps.append(target_rel)
        return deps

    # Traverse reachable local packages starting from member.
    graph: dict[str, list[str]] = {}
    queue: list[tuple[Path, str, dict[str, Any]]] = [
        (member, member_rel, member_manifest)
    ]
    visited: set[str] = {member_rel}
    reachable_local: list[str] = []
    while queue:
        cur_dir, cur_rel, cur_manifest = queue.pop(0)
        dep_rels = _local_dep_rels(cur_dir, cur_rel, cur_manifest)
        graph[cur_rel] = dep_rels
        for dep_rel in dep_rels:
            if dep_rel == member_rel:
                continue
            if dep_rel not in visited:
                visited.add(dep_rel)
                reachable_local.append(dep_rel)
                dep_dir, dep_manifest = by_rel[dep_rel]
                queue.append((dep_dir, dep_rel, dep_manifest))

    if not reachable_local:
        return [], []

    # Identify unbuilt local packages first so benign cycles among already-built packages never fail.
    missing_by_rel: dict[str, list[str]] = {}
    for rel in reachable_local:
        pkg_dir, pkg_manifest = by_rel[rel]
        targets = _node_package_entry_targets(pkg_dir, source, pkg_manifest)
        missing = [t for t in targets if not _node_target_exists(pkg_dir, source, t)]
        if missing:
            missing_by_rel[rel] = missing

    if not missing_by_rel:
        return [], []

    topo = _topo_order_unbuilt_packages(
        reachable_local, graph, missing_by_rel, member_rel
    )
    unbuilt: list[tuple[Path, str, dict[str, Any], list[str]]] = [
        (by_rel[rel][0], rel, by_rel[rel][1], missing_by_rel[rel]) for rel in topo
    ]

    required_files: list[str] = []
    expected_dist_paths: list[str] = []
    for _pkg_dir, rel, _manifest, missing in unbuilt:
        pkg_json_rel = f"{rel}/package.json"
        if pkg_json_rel not in required_files:
            required_files.append(pkg_json_rel)
        for target in missing:
            dist_rel = f"{rel}/{target}"
            if dist_rel not in expected_dist_paths:
                expected_dist_paths.append(dist_rel)

    # Prefer validated root tsc-multi.json when root declares tsc-multi and covers all unbuilt packages.
    root_tsc_multi = ws_root / "tsc-multi.json"
    ws_deps = {
        **(
            ws_manifest.get("dependencies")
            if isinstance(ws_manifest.get("dependencies"), dict)
            else {}
        ),
        **(
            ws_manifest.get("devDependencies")
            if isinstance(ws_manifest.get("devDependencies"), dict)
            else {}
        ),
    }
    if (
        root_tsc_multi.exists() or root_tsc_multi.is_symlink()
    ) and "tsc-multi" in ws_deps:
        first_name = str(unbuilt[0][2].get("name") or unbuilt[0][1])
        first_missing = unbuilt[0][3][0]
        project_tsconfigs = _validate_tsc_multi_config(
            ws_root,
            root_tsc_multi,
            required_files=required_files,
            pkg_name=first_name,
            missing_sample=first_missing,
            workspace_by_name=by_name,
        )
        matched_projects: list[str] = []
        all_covered = True
        for pkg_dir, _rel, _manifest, _missing in unbuilt:
            pkg_resolved = pkg_dir.resolve()
            match = next(
                (p for p in project_tsconfigs if p.parent == pkg_resolved),
                None,
            ) or next(
                (p for p in project_tsconfigs if p.is_relative_to(pkg_resolved)),
                None,
            )
            if match is None:
                all_covered = False
                break
            proj_rel = match.relative_to(ws_root).as_posix()
            if proj_rel not in matched_projects:
                matched_projects.append(proj_rel)
        if all_covered and matched_projects:
            steps: list[list[str]] = [
                [
                    *node_workspace_bin,
                    ".",
                    "tsc-multi",
                    "--maxWorkers",
                    "1",
                    *matched_projects,
                ],
                [
                    "python3",
                    "-I",
                    "-c",
                    _NODE_WORKSPACE_DIST_PROBE,
                    *expected_dist_paths,
                ],
            ]
            return steps, required_files

    steps = []
    for pkg_dir, rel, pkg_manifest, missing in unbuilt:
        pkg_name = str(pkg_manifest.get("name") or rel)
        compiler_bin, admitted_args = _node_admitted_compile(
            ws_root,
            pkg_dir,
            pkg_manifest,
            pkg_name=pkg_name,
            missing_sample=missing[0],
            required_files=required_files,
            workspace_by_name=by_name,
        )
        depth = len(Path(rel).parts)
        steps.append(
            [
                *source_process_wrapper,
                rel,
                *node_workspace_bin,
                "/".join([".."] * depth),
                compiler_bin,
                *admitted_args,
            ]
        )
    steps.append(
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, *expected_dist_paths]
    )
    return steps, required_files


def plan_node_package_compile(
    pkg_dir: Path,
    pkg_manifest: dict[str, Any],
    missing_targets: list[str],
    *,
    node_workspace_bin: tuple[str, ...],
) -> tuple[list[list[str]], list[str]]:
    """Plan a safe compile step for a single-package TypeScript project.

    Keeps the ``--ignore-scripts`` install invariant intact by admitting only
    lockfile-installed ``tsc`` / ``tsc-multi`` builds with data-validated config.
    """
    if not missing_targets:
        return [], []
    pkg_root = pkg_dir.resolve()
    pkg_name = str(pkg_manifest.get("name") or pkg_root.name)
    required_files: list[str] = []
    compiler_bin, admitted_args = _node_admitted_compile(
        pkg_root,
        pkg_root,
        pkg_manifest,
        pkg_name=pkg_name,
        missing_sample=missing_targets[0],
        required_files=required_files,
        workspace_by_name=None,
    )
    steps: list[list[str]] = [
        [*node_workspace_bin, ".", compiler_bin, *admitted_args],
        ["python3", "-I", "-c", _NODE_WORKSPACE_DIST_PROBE, *missing_targets],
    ]
    return steps, required_files
