"""The source file set shared by platform uploads and bundle provenance."""
from __future__ import annotations

import os
from pathlib import Path
from collections.abc import Iterator

from .backends.files import secret_text


SOURCE_IGNORED = {
    '.git', '.venv', 'node_modules', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.ruff_cache',
}
# ALK output folders, skipped only at the source root: a nested `runs/` may be the agent's own package.
ROOT_OUTPUTS = {'environment-bundle', 'runs', 'generic-harness'}
_APPLEDOUBLE_MAGIC = b'\x00\x05\x16\x07'


def source_files(source: Path, excluded: set[Path]) -> Iterator[tuple[Path, str]]:
    """Select regular source files, omitting secrets, outputs, caches and links."""
    from .submit_secrets import plan_secrets

    # Resolve file-backed credentials just as submit does, without loading repository
    # values into the process environment. Workspace values and .env.local take priority.
    environ = dict(os.environ)
    for candidate in (source / '.env.local', source / '.env'):
        if candidate.is_symlink() or not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            name = name.removeprefix('export ').strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            environ.setdefault(name, value)
    excluded = excluded | {path.resolve() for path in plan_secrets(source, environ).files.values()}
    for root, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SOURCE_IGNORED
                         and not (d in ROOT_OUTPUTS and Path(root) == source)
                         and not (Path(root) / d).is_symlink()
                         and (Path(root) / d).resolve() not in excluded)
        for name in sorted(files):
            path = Path(root) / name
            relative = path.relative_to(source).as_posix()
            if (path.is_symlink() or not path.is_file() or path.resolve() in excluded
                    or secret_text(relative) or name == 'runtime-validation.json'):
                continue
            if name.startswith('._'):
                with path.open('rb') as stream:
                    if stream.read(len(_APPLEDOUBLE_MAGIC)) == _APPLEDOUBLE_MAGIC:
                        continue
            yield path, relative
