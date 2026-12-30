"""Shared bounded Compose-file discovery and contained file walker.

Neutral module imported at top level by ``bundle_author_v2``, ``generated_runtime``, and
``source_schema.live`` without circular imports. Provides a bounded contained-file walker
plus identical Compose-file detection rules: standard Compose filenames (without skipping
dot-folders such as ``.docker`` or ``.devcontainer``), plus any contained ``.yml``/``.yaml``
file (except ``pnpm-lock.yaml``) whose parsed YAML document has a top-level ``services``
mapping within bounded per-file (``COMPOSE_MAX_BYTES``) and cumulative byte budgets,
short-circuiting files without ``services`` and failing open when the directory or YAML
budget is exhausted.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import yaml

from .runtime_selection import COMPOSE_FILE_NAMES, COMPOSE_MAX_BYTES, bounded_yaml_load

# Matches container_image.ddl_introspect.VENDOR_DIR_NAMES plus local virtual-env/build trees,
# defined without importing container_image.__init__ (which pulls in prove -> tools ->
# agent_type_check -> generated_runtime and would create a package-init import cycle).
COMPOSE_WALK_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "site-packages",
        "dist-packages",
        "vendor",
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        "dist",
        "build",
    }
)
COMPOSE_WALK_MAX_DIRS = 4096
COMPOSE_YAML_MAX_FILE_BYTES = COMPOSE_MAX_BYTES
COMPOSE_YAML_MAX_TOTAL_BYTES = 4 * 1024 * 1024


class WalkTruncated(Exception):
    """Raised when ``iter_contained_files`` or YAML scanning exceeds its budget."""


def iter_contained_files(
    root: Path,
    start: Path | None = None,
    *,
    match: Callable[[Path], bool] | None = None,
    extensions: frozenset[str] | None = None,
    skip_dirs: frozenset[str] = COMPOSE_WALK_SKIP_DIRS,
    keep_dirs: Iterable[Path] = (),
    skip_hidden: bool = False,
    allow_file_symlinks: bool = False,
    max_dirs: int | None = None,
) -> Iterator[tuple[Path, str]]:
    """Yield ``(candidate, rel_posix)`` for matching regular files contained inside ``root``.

    Starts walking at ``start`` (defaulting to ``root``). Skips directory symlinks, ``.git``,
    ``skip_dirs`` (and optionally dot-directories) except resolved directories in ``keep_dirs``,
    and any file whose resolved path escapes ``root`` (or any file symlink unless
    ``allow_file_symlinks`` is True). Raises ``WalkTruncated`` when ``max_dirs`` is exceeded.
    """
    walk_start = root if start is None else start
    if not walk_start.is_dir() or walk_start.is_symlink():
        return
    try:
        resolved_root = root.resolve()
        resolved_start = walk_start.resolve()
    except OSError:
        return
    if not resolved_start.is_relative_to(resolved_root):
        return
    if start is not None:
        try:
            rel_start = walk_start.relative_to(root)
            ancestor = root
        except ValueError:
            try:
                rel_start = walk_start.relative_to(resolved_root)
                ancestor = resolved_root
            except ValueError:
                rel_start = resolved_start.relative_to(resolved_root)
                ancestor = resolved_root
        for part in rel_start.parts:
            ancestor = ancestor / part
            try:
                if ancestor.is_symlink():
                    return
            except OSError:
                return
    kept_resolved: list[Path] = []
    for item in keep_dirs:
        try:
            kept_resolved.append(item.resolve())
        except OSError:
            continue
    kept = frozenset(kept_resolved)
    visited_dirs = 0
    for dirpath, dirnames, filenames in os.walk(resolved_start, followlinks=False):
        visited_dirs += 1
        if max_dirs is not None and visited_dirs > max_dirs:
            raise WalkTruncated
        current = Path(dirpath)
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if name != ".git"
            and not (current / name).is_symlink()
            and (
                (current / name) in kept
                or (
                    name not in skip_dirs
                    and (not skip_hidden or not name.startswith("."))
                )
            )
        ]
        for filename in sorted(filenames):
            candidate = current / filename
            if extensions is not None and candidate.suffix.lower() not in extensions:
                continue
            if match is not None and not match(candidate):
                continue
            if (
                not allow_file_symlinks and candidate.is_symlink()
            ) or not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(resolved_root):
                continue
            yield candidate, candidate.relative_to(resolved_root).as_posix()


def walk_contained_files(
    root: Path,
    start: Path | None = None,
    *,
    match: Callable[[Path], bool] | None = None,
    extensions: frozenset[str] | None = None,
    skip_dirs: frozenset[str] = COMPOSE_WALK_SKIP_DIRS,
    keep_dirs: Iterable[Path] = (),
    skip_hidden: bool = False,
    allow_file_symlinks: bool = False,
    limit: int = 1024,
    max_dirs: int | None = None,
) -> list[str]:
    """Return sorted relative POSIX paths for up to ``limit`` contained regular files."""
    if limit <= 0:
        return []
    found: list[str] = []
    for _, rel in iter_contained_files(
        root,
        start,
        match=match,
        extensions=extensions,
        skip_dirs=skip_dirs,
        keep_dirs=keep_dirs,
        skip_hidden=skip_hidden,
        allow_file_symlinks=allow_file_symlinks,
        max_dirs=max_dirs,
    ):
        found.append(rel)
        if len(found) >= limit:
            return sorted(found)
    return sorted(found)


def contained_compose_files(
    source: Path,
    *,
    limit: int = 1024,
    keep_dirs: Iterable[Path] = (),
    max_dirs: int | None = None,
) -> list[str]:
    """Return sorted relative POSIX paths to non-symlink Compose files inside ``source``."""
    return walk_contained_files(
        source,
        match=lambda path: path.name in COMPOSE_FILE_NAMES,
        keep_dirs=keep_dirs,
        limit=limit,
        max_dirs=max_dirs,
    )


def is_yaml_file(path: Path) -> bool:
    """Return True for ``.yml``/``.yaml`` files other than ``pnpm-lock.yaml``."""
    return path.suffix.lower() in {".yml", ".yaml"} and path.name != "pnpm-lock.yaml"


def is_compose_yaml_file(
    path: Path,
    remaining_bytes: list[int] | None = None,
    *,
    max_file_bytes: int = COMPOSE_YAML_MAX_FILE_BYTES,
) -> bool:
    """Return True when ``path`` is a YAML mapping with a top-level ``services`` mapping.

    Ignores unreadable, non-UTF8, non-mapping, syntactically invalid, and oversized files.
    Raises ``WalkTruncated`` only when the cumulative YAML scan budget is exhausted.
    """
    if not is_yaml_file(path):
        return False
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_file_bytes + 1)
    except OSError:
        return False
    if len(raw) > max_file_bytes:
        return False
    if remaining_bytes is not None:
        remaining_bytes[0] -= len(raw)
        if remaining_bytes[0] < 0:
            raise WalkTruncated
    if b"services" not in raw:
        return False
    try:
        text = raw.decode("utf-8").lstrip("\ufeff")
        doc = bounded_yaml_load(text)
    except (UnicodeError, ValueError, RecursionError, yaml.YAMLError):
        return False
    return isinstance(doc, Mapping) and isinstance(doc.get("services"), Mapping)


def ancestor_dirs_within(root: Path, targets: Iterable[Path]) -> frozenset[Path]:
    """Return all target directories and their ancestors strictly inside ``root``."""
    kept: set[Path] = set()
    for target in targets:
        cur = target
        while cur != root and cur.is_relative_to(root):
            kept.add(cur)
            cur = cur.parent
    return frozenset(kept)


def has_compose_file(
    source_root: Path,
    *,
    keep_dirs: Iterable[Path] = (),
    yaml_skip_dirs: frozenset[str] = COMPOSE_WALK_SKIP_DIRS,
    max_dirs: int = COMPOSE_WALK_MAX_DIRS,
    max_yaml_bytes: int = COMPOSE_YAML_MAX_TOTAL_BYTES,
    max_file_bytes: int = COMPOSE_YAML_MAX_FILE_BYTES,
) -> bool:
    """Return True when ``source_root`` contains a Compose file by name or top-level
    ``services`` mapping, or when the bounded directory or YAML budget is truncated.
    """
    if not source_root.is_dir() or source_root.is_symlink():
        return False
    try:
        if contained_compose_files(
            source_root,
            limit=1,
            keep_dirs=keep_dirs,
            max_dirs=max_dirs,
        ):
            return True
        yaml_budget = [max_yaml_bytes]
        for candidate, _ in iter_contained_files(
            source_root,
            match=is_yaml_file,
            skip_dirs=yaml_skip_dirs,
            keep_dirs=keep_dirs,
            skip_hidden=False,
            allow_file_symlinks=True,
            max_dirs=max_dirs,
        ):
            if is_compose_yaml_file(
                candidate,
                yaml_budget,
                max_file_bytes=max_file_bytes,
            ):
                return True
    except WalkTruncated:
        return True
    return False
