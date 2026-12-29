"""Bounded directory walker for regular files contained inside a repository root."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from .container_image.ddl_introspect import VENDOR_DIR_NAMES

CONTAINED_WALK_SKIP_DIRS = VENDOR_DIR_NAMES | frozenset(
    {".venv", "venv", ".tox", "dist", "build"}
)


class WalkTruncated(Exception):
    """Raised when a contained file walk exceeds its directory or byte budget."""


def iter_contained_files(
    root: Path,
    start: Path | None = None,
    *,
    match: Callable[[Path], bool] | None = None,
    extensions: frozenset[str] | None = None,
    skip_dirs: frozenset[str] = CONTAINED_WALK_SKIP_DIRS,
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
    skip_dirs: frozenset[str] = CONTAINED_WALK_SKIP_DIRS,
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
