"""Live PostgreSQL schema capture for repositories whose schema cannot be read statically.

Runs a detected migration tool against a throwaway PostgreSQL cluster with no network,
dumps the resulting schema (plus migration bookkeeping rows), sanitizes it using
``bundle_statements`` (never ``source_schema/ddl.py``), verifies round-trip catalogue
equality and zero privilege escalation, and writes the captured artifact atomically
under ``authoring/generic-harness/``.
"""

from __future__ import annotations

import asyncio
import configparser
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .. import features
from ..adaptation.scratch_postgres import scratch_cluster
from ..bundle_sql import BundleSqlRefused, bundle_statements, run_bundle_sql
from ..container_image.ddl_introspect import (
    VENDOR_DIR_NAMES,
    is_down_migration_file,
    strip_inline_down_migrations,
)
from ..instrumentation_evidence import uses_langgraph_postgres_checkpointer
from ..privilege import IsolationMode, isolation_mode
from ..process_runtime import (
    WORLD_ROLE_GROUP,
    ProcessRuntimeError,
    _base_process_env,
    build_process_tree,
    declared_user_run,
    hosted_user_resolution,
)
from ..source_folder import recorded_folder
from ..source_model import SourceModel
from ..world_door import PINNED_SEARCH_PATH
from ..world_roles import PG_CATALOG_PLANTS, seed_escalation_queries
from .postgres import inspect_postgres

if sys.version_info >= (3, 11):
    from enum import StrEnum as _StrEnum
else:  # pragma: no cover - Python 3.10 fallback
    from enum import Enum

    class _StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)


if TYPE_CHECKING:
    from ..bundle_author_v2 import _SourceSchemaArtifact
    from ..bundle_v2 import SourceProcess
    from ..job import HarnessJob
    from ..kit_adapt import AdaptContext, Adapted

logger = logging.getLogger(__name__)

CAPTURED = "generic-harness/live-source-schema.sql"
CAPTURED_META = "generic-harness/live-source-schema.json"
TRIGGERS: tuple[str, ...] = (
    "source_schema_alembic_unsupported:",
    "generic_pipeline_source_schema_required:",
)
DB_URL_NAME = re.compile(r"(?i)^(DATABASE|DB|POSTGRES(QL)?|PG)_?(URL|URI|DSN)$")
BOOKKEEPING: tuple[str, ...] = (
    "alembic_version",
    "django_migrations",
    "knex_migrations",
    "knex_migrations_lock",
    "SequelizeMeta",
    "migrations",
    "typeorm_metadata",
)
TOOL_SECONDS = 300
STATEMENT_TIMEOUT = "60s"
SQL_STEP_TIMEOUT_SECONDS = 60.0
_MAX_TOOL_OUTPUT_BYTES = 256 * 1024
_TRUSTED_SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_MAX_PLANS = 3
_CAPTURE_ROLE = "alk_capture"
_CAPTURE_DB = "alk_capture"
_ROUNDTRIP_DB = "alk_roundtrip"
_EXTRA_VENDOR_DIRS = VENDOR_DIR_NAMES | frozenset(
    {".venv", "venv", ".tox", "dist", "build"}
)


def _trusted_system_binary(name: str, fallback: str) -> str:
    """Resolve a system binary strictly from ``_TRUSTED_SYSTEM_PATH``, never from repo PATH."""
    resolved = shutil.which(name, path=_TRUSTED_SYSTEM_PATH)
    if resolved:
        return resolved
    if sys.platform.startswith("linux"):
        raise FileNotFoundError(
            f"trusted system binary {name!r} not found in {_TRUSTED_SYSTEM_PATH}"
        )
    return fallback


def _namespace_shell(mount_bin: str) -> str:
    quoted_mount = shlex.quote(mount_bin)
    return (
        f"{quoted_mount} -t tmpfs -o size=1m,mode=0755 none /run; "
        f"{quoted_mount} -t tmpfs -o size=1m,mode=0755 none /home; "
        f"{quoted_mount} -t tmpfs -o size=64m,mode=1777 none /tmp; "
        'exec "$@"'
    )


class MigrationTool(_StrEnum):
    ALEMBIC = "alembic"
    DJANGO = "django"
    PRISMA_SQL = "prisma_sql"
    DRIZZLE_SQL = "drizzle_sql"
    KNEX = "knex"
    SEQUELIZE = "sequelize"
    TYPEORM = "typeorm"
    NUMBERED_SQL = "numbered_sql"
    BOOT = "boot"


_TOOL_ARGV: dict[MigrationTool, tuple[str, ...]] = {
    MigrationTool.ALEMBIC: (
        ".venv/bin/python",
        "-m",
        "alembic",
        "-c",
        "alembic.ini",
        "upgrade",
        "heads",
    ),
    MigrationTool.DJANGO: (
        ".venv/bin/python",
        "manage.py",
        "migrate",
        "--noinput",
    ),
    MigrationTool.KNEX: ("./node_modules/.bin/knex", "migrate:latest"),
    MigrationTool.SEQUELIZE: ("./node_modules/.bin/sequelize-cli", "db:migrate"),
    MigrationTool.TYPEORM: ("./node_modules/.bin/typeorm", "migration:run", "-d"),
}
_SQL_TOOLS = frozenset(
    {MigrationTool.PRISMA_SQL, MigrationTool.DRIZZLE_SQL, MigrationTool.NUMBERED_SQL}
)
_NUMBERED_SQL_DIRS = (
    "migrations",
    "db/migrations",
    "sql/migrations",
    "supabase/migrations",
)
_NUMBERED_SQL_FILE = re.compile(r"^\d+[_-].*\.sql$", re.IGNORECASE)
_PRISMA_PG_PROVIDER = re.compile(r'provider\s*=\s*"postgresql"', re.IGNORECASE)
_DRIZZLE_CONFIG_NAMES = (
    "drizzle.config.ts",
    "drizzle.config.js",
    "drizzle.config.mjs",
    "drizzle.config.cjs",
    "drizzle.config.json",
)
_DRIZZLE_OUT_RE = re.compile(r"""\bout\s*:\s*["']([^"']+)["']""")
_KNEX_FILES = ("knexfile.js", "knexfile.cjs", "knexfile.ts")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BOOT_READ_EXTENSIONS = frozenset(
    {".py", ".js", ".cjs", ".mjs", ".ts", ".toml", ".json", ".sql"}
)
_MAX_BOOT_READS = 256


@dataclass(frozen=True)
class MigrationPlan:
    tool: MigrationTool
    cwd: str  # relative to source, contained
    argv: (
        tuple[str, ...] | None
    )  # from _TOOL_ARGV only; None for SQL tools (and BOOT in detect)
    sql_files: tuple[str, ...]  # ordered, relative to source
    runs_repo_code: bool
    reads: tuple[str, ...]  # relative paths hashed into source_digest


@dataclass(frozen=True)
class CaptureResult:
    status: Literal["captured", "skipped", "failed"]
    tool: MigrationTool | None
    reason: str


# --- Containment & filesystem helpers ---------------------------------------------------------


def _contained_no_symlink(root: Path, rel: str | Path) -> Path | None:
    """Resolve ``rel`` inside ``root``, rejecting absolute paths, ``..``, and any symlink component."""
    raw = str(rel)
    if not raw or "\x00" in raw:
        return None
    rel_path = Path(raw)
    if rel_path.is_absolute():
        return None
    if any(part == ".." for part in rel_path.parts):
        return None
    try:
        resolved_root = root.resolve()
    except OSError:
        return None
    cur = root
    for part in rel_path.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None
    try:
        if not cur.exists():
            return None
        resolved = cur.resolve()
        if not resolved.is_relative_to(resolved_root):
            return None
    except OSError:
        return None
    return cur


def _rel_posix(path: Path, root: Path) -> str:
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    return rel or "."


def _walk_contained_files(
    root: Path,
    start: Path,
    *,
    extensions: frozenset[str] | None = None,
    limit: int = 1024,
) -> list[str]:
    """Collect relative paths of non-symlink regular files under ``start``, skipping vendor dirs."""
    if not start.is_dir() or start.is_symlink():
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _EXTRA_VENDOR_DIRS:
                continue
            sub = current / dirname
            if sub.is_symlink():
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            candidate = current / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if extensions is not None and candidate.suffix.lower() not in extensions:
                continue
            rel = _rel_posix(candidate, root)
            if _contained_no_symlink(root, rel) is not None:
                found.append(rel)
                if len(found) >= limit:
                    return sorted(found)
    return sorted(found)


def _natural_sort_key(name: str) -> list[tuple[int, int | str]]:
    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", name)
        if part
    ]


def _package_json_deps(base: Path, source: Path) -> tuple[set[str], str | None]:
    pkg_rel = _rel_posix(base / "package.json", source)
    pkg_path = _contained_no_symlink(source, pkg_rel)
    if pkg_path is None or not pkg_path.is_file():
        return set(), None
    try:
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), pkg_rel
    if not isinstance(data, dict):
        return set(), pkg_rel
    deps: set[str] = set()
    for section in (
        "dependencies",
        "devDependencies",
        "optionalDependencies",
        "peerDependencies",
    ):
        block = data.get(section)
        if isinstance(block, dict):
            deps.update(str(k) for k in block)
    return deps, pkg_rel


def _declared_env_vars(contract: Mapping[str, Any] | None) -> list[str]:
    """Return sorted environment variable names declared by ``contract``."""
    if not isinstance(contract, Mapping):
        return []
    names: set[str] = set()
    runtime = contract.get("runtime")
    if isinstance(runtime, Mapping):
        req_env = runtime.get("required_environment")
        if isinstance(req_env, Mapping):
            for entries in req_env.values():
                if isinstance(entries, Sequence) and not isinstance(
                    entries, (str, bytes)
                ):
                    for item in entries:
                        text = str(item).strip()
                        if _ENV_NAME_RE.fullmatch(text):
                            names.add(text)
    data_store = contract.get("data_store")
    if isinstance(data_store, Mapping):
        for key in ("configured_by", "password_from"):
            val = str(data_store.get(key) or "").strip()
            if _ENV_NAME_RE.fullmatch(val):
                names.add(val)
    base_env = contract.get("base_environment")
    if isinstance(base_env, Mapping):
        for key in base_env:
            text = str(key).strip()
            if _ENV_NAME_RE.fullmatch(text):
                names.add(text)
    return sorted(names)


# --- Tool detectors ---------------------------------------------------------------------------


def _detect_alembic(source: Path, base: Path) -> MigrationPlan | None:
    ini_rel = _rel_posix(base / "alembic.ini", source)
    ini_path = _contained_no_symlink(source, ini_rel)
    if ini_path is None or not ini_path.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(ini_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, configparser.Error):
        return None
    if not parser.has_option("alembic", "script_location"):
        return None
    raw_loc = parser.get("alembic", "script_location").strip()
    if not raw_loc:
        return None
    if raw_loc.startswith("%(here)s"):
        raw_loc = raw_loc[len("%(here)s") :].lstrip("/\\") or "."
    if Path(raw_loc).is_absolute() or ".." in Path(raw_loc).parts:
        return None
    base_rel = _rel_posix(base, source)
    script_rel = (
        raw_loc
        if base_rel == "."
        else f"{base_rel}/{raw_loc}"
        if raw_loc != "."
        else base_rel
    )
    script_dir = _contained_no_symlink(source, script_rel)
    if script_dir is None or not script_dir.is_dir():
        return None
    reads = [ini_rel]
    reads.extend(
        _walk_contained_files(
            source,
            script_dir,
            extensions=frozenset({".py", ".sql", ".ini", ".mako"}),
        )
    )
    return MigrationPlan(
        tool=MigrationTool.ALEMBIC,
        cwd=base_rel,
        argv=_TOOL_ARGV[MigrationTool.ALEMBIC],
        sql_files=(),
        runs_repo_code=True,
        reads=tuple(sorted(set(reads))),
    )


def _detect_django(source: Path, base: Path) -> MigrationPlan | None:
    manage_rel = _rel_posix(base / "manage.py", source)
    manage_path = _contained_no_symlink(source, manage_rel)
    if manage_path is None or not manage_path.is_file():
        return None
    migration_dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _EXTRA_VENDOR_DIRS and not (current / d).is_symlink()
        ]
        if (
            current.name == "migrations"
            and current != base
            and any(
                fn.startswith("0001_")
                and fn.endswith(".py")
                and not (current / fn).is_symlink()
                and (current / fn).is_file()
                for fn in filenames
            )
            and _contained_no_symlink(source, _rel_posix(current, source)) is not None
        ):
            migration_dirs.append(current)
    if not migration_dirs:
        return None
    reads = [manage_rel]
    for mdir in migration_dirs:
        reads.extend(_walk_contained_files(source, mdir, extensions=frozenset({".py"})))
    return MigrationPlan(
        tool=MigrationTool.DJANGO,
        cwd=_rel_posix(base, source),
        argv=_TOOL_ARGV[MigrationTool.DJANGO],
        sql_files=(),
        runs_repo_code=True,
        reads=tuple(sorted(set(reads))),
    )


def _detect_prisma_sql(source: Path, base: Path) -> MigrationPlan | None:
    base_rel = _rel_posix(base, source)
    schema_rel = (
        "prisma/schema.prisma"
        if base_rel == "."
        else f"{base_rel}/prisma/schema.prisma"
    )
    schema_path = _contained_no_symlink(source, schema_rel)
    if schema_path is None or not schema_path.is_file():
        return None
    try:
        schema_text = schema_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if _PRISMA_PG_PROVIDER.search(schema_text) is None:
        return None
    mig_rel = (
        "prisma/migrations" if base_rel == "." else f"{base_rel}/prisma/migrations"
    )
    mig_dir = _contained_no_symlink(source, mig_rel)
    if mig_dir is None or not mig_dir.is_dir():
        return None
    sql_files: list[str] = []
    try:
        entries = sorted(mig_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        candidate_rel = f"{mig_rel}/{entry.name}/migration.sql"
        candidate = _contained_no_symlink(source, candidate_rel)
        if candidate is not None and candidate.is_file():
            sql_files.append(candidate_rel)
    if not sql_files:
        return None
    return MigrationPlan(
        tool=MigrationTool.PRISMA_SQL,
        cwd=base_rel,
        argv=None,
        sql_files=tuple(sql_files),
        runs_repo_code=False,
        reads=tuple(sorted({schema_rel, *sql_files})),
    )


def _detect_drizzle_sql(source: Path, base: Path) -> MigrationPlan | None:
    base_rel = _rel_posix(base, source)
    config_rel: str | None = None
    config_path: Path | None = None
    for name in _DRIZZLE_CONFIG_NAMES:
        rel = name if base_rel == "." else f"{base_rel}/{name}"
        candidate = _contained_no_symlink(source, rel)
        if candidate is not None and candidate.is_file():
            config_rel = rel
            config_path = candidate
            break
    if config_path is None or config_rel is None:
        return None
    try:
        config_text = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    out_raw = "drizzle"
    if config_path.suffix == ".json":
        try:
            parsed = json.loads(config_text)
            if (
                isinstance(parsed, dict)
                and isinstance(parsed.get("out"), str)
                and parsed["out"].strip()
            ):
                out_raw = parsed["out"].strip()
        except ValueError:
            pass
    else:
        match = _DRIZZLE_OUT_RE.search(config_text)
        if match:
            out_raw = match.group(1).strip()
    while out_raw.startswith("./"):
        out_raw = out_raw[2:]
    if not out_raw or Path(out_raw).is_absolute() or ".." in Path(out_raw).parts:
        return None
    out_rel = out_raw if base_rel == "." else f"{base_rel}/{out_raw}"
    out_dir = _contained_no_symlink(source, out_rel)
    if out_dir is None or not out_dir.is_dir():
        return None
    journal_rel = f"{out_rel}/meta/_journal.json"
    journal_path = _contained_no_symlink(source, journal_rel)
    if journal_path is None or not journal_path.is_file():
        return None
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = journal.get("entries") if isinstance(journal, dict) else None
    if not isinstance(entries, list) or not entries:
        return None
    sql_files: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        tag = entry.get("tag")
        if not isinstance(tag, str) or not tag.strip():
            return None
        tag = tag.strip()
        if "/" in tag or "\\" in tag or ".." in tag:
            return None
        file_rel = f"{out_rel}/{tag}.sql"
        file_path = _contained_no_symlink(source, file_rel)
        if file_path is None or not file_path.is_file():
            return None
        sql_files.append(file_rel)
    if not sql_files:
        return None
    return MigrationPlan(
        tool=MigrationTool.DRIZZLE_SQL,
        cwd=base_rel,
        argv=None,
        sql_files=tuple(sql_files),
        runs_repo_code=False,
        reads=tuple(sorted({config_rel, journal_rel, *sql_files})),
    )


def _detect_knex(source: Path, base: Path) -> MigrationPlan | None:
    base_rel = _rel_posix(base, source)
    knex_rel: str | None = None
    for name in _KNEX_FILES:
        rel = name if base_rel == "." else f"{base_rel}/{name}"
        candidate = _contained_no_symlink(source, rel)
        if candidate is not None and candidate.is_file():
            knex_rel = rel
            break
    if knex_rel is None:
        return None
    reads = [knex_rel]
    _, pkg_rel = _package_json_deps(base, source)
    if pkg_rel is not None:
        reads.append(pkg_rel)
    for msub in ("migrations", "db/migrations"):
        mrel = msub if base_rel == "." else f"{base_rel}/{msub}"
        mdir = _contained_no_symlink(source, mrel)
        if mdir is not None and mdir.is_dir():
            reads.extend(_walk_contained_files(source, mdir))
    return MigrationPlan(
        tool=MigrationTool.KNEX,
        cwd=base_rel,
        argv=_TOOL_ARGV[MigrationTool.KNEX],
        sql_files=(),
        runs_repo_code=True,
        reads=tuple(sorted(set(reads))),
    )


def _detect_sequelize(source: Path, base: Path) -> MigrationPlan | None:
    deps, pkg_rel = _package_json_deps(base, source)
    if "sequelize-cli" not in deps or pkg_rel is None:
        return None
    base_rel = _rel_posix(base, source)
    rc_rel = ".sequelizerc" if base_rel == "." else f"{base_rel}/.sequelizerc"
    rc_path = _contained_no_symlink(source, rc_rel)
    mig_rel = "migrations" if base_rel == "." else f"{base_rel}/migrations"
    mig_dir = _contained_no_symlink(source, mig_rel)
    mig_js: list[str] = []
    if mig_dir is not None and mig_dir.is_dir():
        try:
            for item in sorted(mig_dir.iterdir(), key=lambda p: p.name):
                if item.is_symlink() or not item.is_file():
                    continue
                if item.suffix.lower() in {".js", ".cjs", ".ts"}:
                    item_rel = _rel_posix(item, source)
                    if _contained_no_symlink(source, item_rel) is not None:
                        mig_js.append(item_rel)
        except OSError:
            pass
    has_rc = rc_path is not None and rc_path.is_file()
    if not has_rc and not any(p.endswith(".js") for p in mig_js):
        return None
    reads = [pkg_rel, *mig_js]
    if has_rc:
        reads.append(rc_rel)
    return MigrationPlan(
        tool=MigrationTool.SEQUELIZE,
        cwd=base_rel,
        argv=_TOOL_ARGV[MigrationTool.SEQUELIZE],
        sql_files=(),
        runs_repo_code=True,
        reads=tuple(sorted(set(reads))),
    )


def _detect_typeorm(source: Path, base: Path) -> MigrationPlan | None:
    deps, pkg_rel = _package_json_deps(base, source)
    if "typeorm" not in deps or pkg_rel is None:
        return None
    base_rel = _rel_posix(base, source)
    matches: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _EXTRA_VENDOR_DIRS and not (current / d).is_symlink()
        ]
        for filename in sorted(filenames):
            if filename in ("data-source.js", "data-source.ts"):
                candidate = current / filename
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if (
                    _contained_no_symlink(source, _rel_posix(candidate, source))
                    is not None
                ):
                    matches.append(candidate)
    if len(matches) != 1:
        return None
    ds_path = matches[0]
    ds_rel_base = _rel_posix(ds_path, base)
    if ds_rel_base.startswith("-") or ".." in Path(ds_rel_base).parts:
        return None
    reads = [pkg_rel, _rel_posix(ds_path, source)]
    for msub in ("migrations", "src/migrations"):
        mrel = msub if base_rel == "." else f"{base_rel}/{msub}"
        mdir = _contained_no_symlink(source, mrel)
        if mdir is not None and mdir.is_dir():
            reads.extend(_walk_contained_files(source, mdir))
    return MigrationPlan(
        tool=MigrationTool.TYPEORM,
        cwd=base_rel,
        argv=(*_TOOL_ARGV[MigrationTool.TYPEORM], ds_rel_base),
        sql_files=(),
        runs_repo_code=True,
        reads=tuple(sorted(set(reads))),
    )


def _detect_numbered_sql(source: Path, base: Path) -> MigrationPlan | None:
    base_rel = _rel_posix(base, source)
    for msub in _NUMBERED_SQL_DIRS:
        mrel = msub if base_rel == "." else f"{base_rel}/{msub}"
        mdir = _contained_no_symlink(source, mrel)
        if mdir is None or not mdir.is_dir():
            continue
        files: list[Path] = []
        try:
            for item in mdir.iterdir():
                if item.is_symlink() or not item.is_file():
                    continue
                if not _NUMBERED_SQL_FILE.match(item.name):
                    continue
                if is_down_migration_file(item):
                    continue
                item_rel = _rel_posix(item, source)
                if _contained_no_symlink(source, item_rel) is not None:
                    files.append(item)
        except OSError:
            continue
        if files:
            ordered = sorted(files, key=lambda p: _natural_sort_key(p.name))
            sql_files = tuple(_rel_posix(p, source) for p in ordered)
            return MigrationPlan(
                tool=MigrationTool.NUMBERED_SQL,
                cwd=base_rel,
                argv=None,
                sql_files=sql_files,
                runs_repo_code=False,
                reads=sql_files,
            )
    return None


def _detect_boot(
    source: Path, base: Path, contract: Mapping[str, Any] | None
) -> MigrationPlan | None:
    env_vars = _declared_env_vars(contract)
    if not any(DB_URL_NAME.match(name) for name in env_vars):
        return None
    base_rel = _rel_posix(base, source)
    reads = _walk_contained_files(
        source, base, extensions=_BOOT_READ_EXTENSIONS, limit=_MAX_BOOT_READS
    )
    return MigrationPlan(
        tool=MigrationTool.BOOT,
        cwd=base_rel,
        argv=None,
        sql_files=(),
        runs_repo_code=True,
        reads=tuple(reads),
    )


def detect(source: Path, contract: dict[str, Any] | None) -> list[MigrationPlan]:
    """Detect ordered migration plans for ``source`` without executing any repo code."""
    source_root = Path(source)
    if not source_root.is_dir():
        return []
    bases: list[Path] = []
    folder = (
        recorded_folder((contract or {}).get("runtime"))
        if isinstance(contract, Mapping)
        else ""
    )
    if folder:
        sub = _contained_no_symlink(source_root, folder)
        if sub is not None and sub.is_dir():
            bases.append(sub)
    if source_root not in bases:
        bases.append(source_root)

    detectors = (
        _detect_alembic,
        _detect_django,
        _detect_prisma_sql,
        _detect_drizzle_sql,
        _detect_knex,
        _detect_sequelize,
        _detect_typeorm,
        _detect_numbered_sql,
    )
    plans: list[MigrationPlan] = []
    seen_keys: set[tuple[MigrationTool, str]] = set()
    for detector in detectors:
        for base in bases:
            plan = detector(source_root, base)
            if plan is None:
                continue
            key = (plan.tool, plan.cwd)
            if key not in seen_keys:
                seen_keys.add(key)
                plans.append(plan)
    if not plans:
        boot_plan = _detect_boot(source_root, bases[0], contract)
        if boot_plan is not None:
            plans.append(boot_plan)
    return plans


# --- Source digest & captured artifact reading ------------------------------------------------


def source_digest(source: Path, plan: MigrationPlan) -> str:
    """Compute a deterministic SHA-256 digest of ``plan`` and all its contained ``reads``."""
    source_root = Path(source)
    hasher = hashlib.sha256()
    header = json.dumps(
        {
            "tool": plan.tool.value,
            "cwd": plan.cwd,
            "argv": list(plan.argv) if plan.argv is not None else None,
            "sql_files": list(plan.sql_files),
            "reads": sorted(set(plan.reads)),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    hasher.update(header)
    hasher.update(b"\n")
    for rel in sorted(set(plan.reads)):
        path = _contained_no_symlink(source_root, rel)
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        if path is None or not path.is_file():
            hasher.update(b"MISSING\x00")
            continue
        data = path.read_bytes()
        hasher.update(str(len(data)).encode("ascii"))
        hasher.update(b"\x00")
        hasher.update(data)
        hasher.update(b"\x00")
    return "sha256:" + hasher.hexdigest()


def _load_contract_quietly(authoring: Path) -> dict[str, Any] | None:
    contract_path = authoring / "contract.json"
    if contract_path.is_symlink() or not contract_path.is_file():
        return None
    try:
        data = json.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def captured(
    authoring: Path, source: Path, *, job: HarnessJob | None = None
) -> list[_SourceSchemaArtifact]:
    """Read-only, exec-free reader for a previously captured live schema artifact.

    Returns ``[_SourceSchemaArtifact(...)]`` only when ``live_schema`` is enabled, both
    the SQL and metadata files exist (non-symlink), are valid, and match the current
    ``source_digest``. Otherwise returns ``[]``.
    """
    if not features.enabled("live_schema", job):
        return []

    from ..bundle_author_v2 import _SourceSchemaArtifact

    sql_path = authoring / CAPTURED
    meta_path = authoring / CAPTURED_META
    if (
        sql_path.is_symlink()
        or meta_path.is_symlink()
        or not sql_path.is_file()
        or not meta_path.is_file()
    ):
        return []
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        sql_text = sql_path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    if not isinstance(meta, dict) or not sql_text.strip():
        return []
    if meta.get("schema_version") != 1:
        return []
    raw_tool = meta.get("tool")
    if not isinstance(raw_tool, str):
        return []
    try:
        tool = MigrationTool(raw_tool)
    except ValueError:
        return []
    expected_digest = meta.get("source_digest")
    if not isinstance(expected_digest, str) or not expected_digest.startswith(
        "sha256:"
    ):
        return []

    contract = _load_contract_quietly(authoring)
    detected = detect(source, contract)
    raw_reads = meta.get("reads")
    if (
        isinstance(raw_reads, list)
        and all(isinstance(r, str) for r in raw_reads)
        and raw_reads
    ):
        cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else "."
        if cwd != "." and _contained_no_symlink(source, cwd) is None:
            return []
        raw_sql_files = meta.get("sql_files")
        sql_files = (
            tuple(raw_sql_files)
            if isinstance(raw_sql_files, list)
            and all(isinstance(s, str) for s in raw_sql_files)
            else ()
        )
        raw_argv = meta.get("argv")
        argv: tuple[str, ...] | None
        if raw_argv is None or tool is MigrationTool.BOOT:
            argv = None
        elif isinstance(raw_argv, list) and all(isinstance(a, str) for a in raw_argv):
            argv = tuple(raw_argv)
        else:
            return []
        # Every file in reads must still exist and be contained without symlinks.
        for rel in raw_reads:
            path = _contained_no_symlink(source, rel)
            if path is None or not path.is_file():
                return []
        rebuilt = MigrationPlan(
            tool=tool,
            cwd=cwd,
            argv=argv,
            sql_files=sql_files,
            runs_repo_code=tool not in _SQL_TOOLS,
            reads=tuple(raw_reads),
        )
        if source_digest(source, rebuilt) != expected_digest:
            return []
        # If detect() sees the same (tool, cwd), ensure newly added files also invalidate the digest.
        for plan in detected:
            if plan.tool is tool and plan.cwd == cwd:
                if source_digest(source, plan) != expected_digest:
                    return []
                break
    else:
        matched = any(
            plan.tool is tool and source_digest(source, plan) == expected_digest
            for plan in detected
        )
        if not matched:
            return []

    return [
        _SourceSchemaArtifact(
            relative_path=f"{tool.value}#live-capture",
            sql=sql_text,
            is_postgres_ddl=True,
        )
    ]


# --- Namespace & environment helpers ----------------------------------------------------------


def namespace_argv(argv: Sequence[str]) -> list[str]:
    """Wrap ``argv`` in an unprivileged network+mount namespace hiding ``/run``, ``/home``, ``/tmp``.

    Resolves ``unshare`` and ``mount`` from ``_TRUSTED_SYSTEM_PATH`` so a repository cannot
    hijack them via ``.venv/bin`` or ``node_modules/.bin`` on ``PATH``.
    """
    if not argv:
        raise ValueError("namespace_argv requires a non-empty argv")
    unshare_bin = _trusted_system_binary("unshare", "/usr/bin/unshare")
    mount_bin = _trusted_system_binary("mount", "/bin/mount")
    return [
        unshare_bin,
        "-r",
        "--net",
        "--mount",
        "--",
        "/bin/sh",
        "-ec",
        _namespace_shell(mount_bin),
        "alk-migrate",
        *argv,
    ]


def _tool_env(
    *,
    build_dir: Path,
    control: SourceProcess,
    contract: Mapping[str, Any] | None,
    socket_dir: Path,
    port: int,
    password: str,
) -> dict[str, str]:
    """Build the isolated migration tool environment with Unix-socket DB URL and no real secrets."""
    env = _base_process_env(build_dir, control.build_environment)
    db_url = (
        f"postgresql://{_CAPTURE_ROLE}:{urllib.parse.quote(password, safe='')}"
        f"@/{_CAPTURE_DB}?host={urllib.parse.quote(str(socket_dir), safe='/')}&port={port}"
    )
    env["PGHOST"] = str(socket_dir)
    env["PGPORT"] = str(port)
    env["PGUSER"] = _CAPTURE_ROLE
    env["PGPASSWORD"] = password
    env["PGDATABASE"] = _CAPTURE_DB
    env["DATABASE_URL"] = db_url
    # Inside `namespace_argv`, `/home` is replaced with an empty tmpfs while `/tmp` is a writable 1777 tmpfs.
    env["HOME"] = "/tmp"

    # Strip dynamic-linker injection variables so repo/model-authored build_environment
    # cannot hijack trusted `/usr/bin/unshare` or `/bin/mount` before namespace setup.
    unsafe_loader_vars = frozenset({"LD_PRELOAD", "LD_AUDIT", "DYLD_INSERT_LIBRARIES"})
    for var in unsafe_loader_vars:
        env.pop(var, None)

    protected = (
        frozenset(
            {
                "PATH",
                "PGHOST",
                "PGPORT",
                "PGUSER",
                "PGPASSWORD",
                "PGDATABASE",
                "DATABASE_URL",
                "HOME",
            }
        )
        | unsafe_loader_vars
    )
    for name in _declared_env_vars(contract):
        if DB_URL_NAME.match(name):
            env[name] = db_url
        elif name not in protected and name not in env:
            env[name] = "alk-placeholder"
    return env


# --- Dump sanitization (bundle_statements ONLY; never ddl.py) ---------------------------------

_IDENT_RE = r'(?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*)'
_QUAL_IDENT_RE = rf"(?:(?P<schema>{_IDENT_RE})\.)?(?P<name>{_IDENT_RE})"

# PG 16.15 (CVE-2025-8714) emits `\restrict <token>` / `\unrestrict <token>` lines at dump boundaries.
# Only strip strict single-token restrict/unrestrict lines; any other psql backslash command is refused.
_PG_DUMP_RESTRICT_LINE = re.compile(
    r"^[ \t]*\\(?:un)?restrict(?:\s+[A-Za-z0-9_=-]+)?[ \t]*$"
)
_DROP_SET_RE = re.compile(r"^SET\s+", re.IGNORECASE)
_DROP_SET_CONFIG_RE = re.compile(
    r"^SELECT\s+(?:pg_catalog\.)?set_config\s*\(", re.IGNORECASE
)
_DROP_CREATE_PUBLIC_RE = re.compile(
    r'^CREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?"?public"?(?:\s+AUTHORIZATION\s+[^;]+)?\s*;$',
    re.IGNORECASE,
)
_DROP_COMMENT_PUBLIC_RE = re.compile(
    r'^COMMENT\s+ON\s+SCHEMA\s+"?public"?\s+IS\b', re.IGNORECASE
)
_DROP_COMMENT_EXTENSION_RE = re.compile(r"^COMMENT\s+ON\s+EXTENSION\b", re.IGNORECASE)
_DROP_OWNER_TO_RE = re.compile(
    rf"^ALTER\s+(?:TABLE|SEQUENCE|VIEW|MATERIALIZED\s+VIEW|FOREIGN\s+TABLE|INDEX|TYPE|DOMAIN|"
    rf"SCHEMA|FUNCTION|PROCEDURE|AGGREGATE|ROUTINE|COLLATION|CONVERSION|EVENT\s+TRIGGER|EXTENSION|"
    rf"FOREIGN\s+DATA\s+WRAPPER|LANGUAGE|LARGE\s+OBJECT|OPERATOR(?:\s+CLASS|\s+FAMILY)?|"
    rf"PUBLICATION|SERVER|STATISTICS|SUBSCRIPTION|TABLESPACE|TEXT\s+SEARCH\s+(?:CONFIGURATION|DICTIONARY))\s+"
    rf"(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?"
    rf"(?:{_IDENT_RE}\.)?{_IDENT_RE}(?:\s*\([^;]*\))?\s+"
    rf"OWNER\s+TO\s+{_IDENT_RE}\s*;$",
    re.IGNORECASE | re.DOTALL,
)

_CREATE_TABLE_RE = re.compile(
    rf"^CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<table>{_QUAL_IDENT_RE})\s*\(",
    re.IGNORECASE,
)
_CREATE_SEQUENCE_RE = re.compile(
    rf"^CREATE\s+SEQUENCE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<seq>{_QUAL_IDENT_RE})(?=\s|;|$)",
    re.IGNORECASE,
)
_ALTER_SEQUENCE_OWNED_RE = re.compile(
    rf"^ALTER\s+SEQUENCE\s+(?:IF\s+EXISTS\s+)?(?P<seq>{_QUAL_IDENT_RE})\s+"
    rf"OWNED\s+BY\s+(?P<owner>{_IDENT_RE}(?:\.{_IDENT_RE}){{1,2}})\s*;$",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_SET_DEFAULT_RE = re.compile(
    rf"^ALTER\s+TABLE\s+(?:ONLY\s+)?(?P<table>{_QUAL_IDENT_RE})\s+"
    rf"ALTER\s+COLUMN\s+(?P<column>{_IDENT_RE})\s+"
    r"SET\s+DEFAULT\s+(?P<expr>.+?)\s*;$",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_ADD_IDENTITY_RE = re.compile(
    rf"^ALTER\s+TABLE\s+(?:ONLY\s+)?(?P<table>{_QUAL_IDENT_RE})\s+"
    rf"ALTER\s+COLUMN\s+(?P<column>{_IDENT_RE})\s+"
    r"ADD\s+(?P<gen>GENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY(?:\s*\(.*\))?)\s*;$",
    re.IGNORECASE | re.DOTALL,
)
_NEXTVAL_SEQ_RE = re.compile(
    r"nextval\(\s*'([^']+)'(?:::regclass)?\s*\)", re.IGNORECASE
)
_CHECKPOINT_TARGET_PATTERNS = (
    re.compile(
        rf"^CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_QUAL_IDENT_RE}(?=\s|\(|;|$)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?{_QUAL_IDENT_RE}(?=\s|;|$)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?{_IDENT_RE}\s+ON\s+(?:ONLY\s+)?{_QUAL_IDENT_RE}(?=\s|\(|;|$)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^CREATE\s+SEQUENCE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_QUAL_IDENT_RE}(?=\s|;|$)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"^ALTER\s+SEQUENCE\s+(?:IF\s+EXISTS\s+)?{_QUAL_IDENT_RE}(?=\s|;|$)",
        re.IGNORECASE,
    ),
    re.compile(rf"^INSERT\s+INTO\s+{_QUAL_IDENT_RE}(?=\s|\(|;|$)", re.IGNORECASE),
)
_TABLE_CONSTRAINT_KEYWORDS = frozenset(
    {"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "EXCLUDE", "LIKE"}
)
_FIRST_IDENT_RE = re.compile(rf"^\s*({_IDENT_RE})(?=\s|,|\)|$)")


def _norm_ident(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1].replace('""', '"')
    return raw.lower()


def _parse_qual_ident(raw: str) -> tuple[str, str]:
    """Parse ``[schema.]name`` into normalized ``(schema, name)`` (default schema ``public``)."""
    parts: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        while i < n and raw[i].isspace():
            i += 1
        if i >= n:
            break
        if raw[i] == '"':
            j = i + 1
            while j < n:
                if raw[j] == '"':
                    if j + 1 < n and raw[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            parts.append(_norm_ident(raw[i:j]))
            i = j
        else:
            j = i
            while j < n and raw[j] != ".":
                j += 1
            parts.append(_norm_ident(raw[i:j]))
            i = j
        while i < n and (raw[i].isspace() or raw[i] == "."):
            i += 1
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    if len(parts) == 1:
        return "public", parts[0]
    return "public", ""


def _parse_owner_table(owner: str) -> tuple[str, str]:
    """Parse ``[schema.]table.column`` from ``ALTER SEQUENCE ... OWNED BY`` -> ``(schema, table)``."""
    parts: list[str] = []
    i, n = 0, len(owner)
    while i < n:
        while i < n and owner[i].isspace():
            i += 1
        if i >= n:
            break
        if owner[i] == '"':
            j = i + 1
            while j < n:
                if owner[j] == '"':
                    if j + 1 < n and owner[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            parts.append(_norm_ident(owner[i:j]))
            i = j
        else:
            j = i
            while j < n and owner[j] != ".":
                j += 1
            parts.append(_norm_ident(owner[i:j]))
            i = j
        while i < n and (owner[i].isspace() or owner[i] == "."):
            i += 1
    if len(parts) == 3:
        return parts[0], parts[1]
    if len(parts) == 2:
        return "public", parts[0]
    return "public", ""


def _is_checkpoint_statement(statement: str) -> bool:
    for pattern in _CHECKPOINT_TARGET_PATTERNS:
        match = pattern.match(statement)
        if match is not None:
            name = _norm_ident(match.group("name"))
            if name.startswith("checkpoint"):
                return True
    return False


def _strip_restrict_lines(text: str) -> str:
    """Remove PG 16.15 ``\\restrict`` / ``\\unrestrict`` meta-command lines outside dollar quotes."""
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    dollar_tag: str | None = None
    dollar_re = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
    for line in lines:
        if dollar_tag is None and _PG_DUMP_RESTRICT_LINE.fullmatch(line.rstrip("\r\n")):
            continue
        kept.append(line)
        # Track dollar-quote delimiters across lines so we never alter function bodies.
        pos = 0
        while pos < len(line):
            if dollar_tag is None:
                m = dollar_re.search(line, pos)
                if m is None:
                    break
                dollar_tag = m.group(0)
                pos = m.end()
            else:
                end = line.find(dollar_tag, pos)
                if end < 0:
                    break
                pos = end + len(dollar_tag)
                dollar_tag = None
    return "".join(kept)


def _split_create_table_body(
    statement: str, open_paren: int
) -> tuple[list[tuple[int, int]], int] | None:
    """Locate top-level comma-separated item spans inside ``CREATE TABLE (...)``."""
    n = len(statement)
    i = open_paren + 1
    depth = 1
    state: str | None = None
    item_start = i
    spans: list[tuple[int, int]] = []
    while i < n:
        ch = statement[i]
        if state is None:
            if statement.startswith("--", i):
                end = statement.find("\n", i)
                i = n if end < 0 else end + 1
                continue
            if statement.startswith("/*", i):
                end = statement.find("*/", i + 2)
                i = n if end < 0 else end + 2
                continue
            if ch in ("'", '"'):
                state = ch
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    spans.append((item_start, i))
                    return spans, i
            elif ch == "," and depth == 1:
                spans.append((item_start, i))
                item_start = i + 1
            i += 1
        else:
            if ch == state:
                if i + 1 < n and statement[i + 1] == state:
                    i += 2
                    continue
                state = None
            i += 1
    return None


def _fold_into_create_table(
    statement: str,
    defaults: Mapping[str, str],
    identities: Mapping[str, str],
) -> tuple[str, set[str], set[str]]:
    """Fold column ``SET DEFAULT`` and ``ADD GENERATED ... AS IDENTITY`` clauses into ``CREATE TABLE``.

    Returns ``(rewritten_sql, folded_default_cols, folded_identity_cols)``.
    """
    match = _CREATE_TABLE_RE.match(statement)
    if match is None:
        return statement, set(), set()
    open_paren = match.end() - 1
    parsed = _split_create_table_body(statement, open_paren)
    if parsed is None:
        return statement, set(), set()
    spans, close_paren = parsed
    folded_defaults: set[str] = set()
    folded_identities: set[str] = set()
    rebuilt_parts: list[str] = []
    cursor = open_paren + 1
    for start, end in spans:
        chunk = statement[start:end]
        ident_match = _FIRST_IDENT_RE.match(chunk)
        new_chunk = chunk
        if ident_match is not None:
            raw_col = ident_match.group(1)
            if raw_col.upper() not in _TABLE_CONSTRAINT_KEYWORDS:
                col_key = _norm_ident(raw_col)
                upper_chunk = chunk.upper()
                stripped_r = chunk.rstrip()
                trailing_ws = chunk[len(stripped_r) :]
                if col_key in defaults and not re.search(r"\bDEFAULT\b", upper_chunk):
                    new_chunk = f"{stripped_r} DEFAULT {defaults[col_key]}{trailing_ws}"
                    folded_defaults.add(col_key)
                elif col_key in identities and not re.search(
                    r"\bGENERATED\b", upper_chunk
                ):
                    collapsed = " ".join(identities[col_key].split())
                    new_chunk = f"{stripped_r} {collapsed}{trailing_ws}"
                    folded_identities.add(col_key)
        rebuilt_parts.append(statement[cursor:start])
        rebuilt_parts.append(new_chunk)
        cursor = end
    rebuilt_parts.append(statement[cursor:close_paren])
    result = (
        statement[: open_paren + 1] + "".join(rebuilt_parts) + statement[close_paren:]
    )
    return result, folded_defaults, folded_identities


_DOLLAR_TAG_RE = re.compile(
    r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$"
)


def _assert_no_unquoted_backslash(statement: str, line: int) -> None:
    """Refuse any backslash outside SQL string literals, quoted identifiers, dollar quotes, or comments."""
    i, n = 0, len(statement)
    state: str | None = None
    while i < n:
        ch = statement[i]
        if state is None:
            if statement.startswith("--", i):
                end = statement.find("\n", i)
                i = n if end < 0 else end + 1
                continue
            if statement.startswith("/*", i):
                state, i = "/*1", i + 2
                continue
            if ch == "'":
                before = statement[i - 1] if i else " "
                earlier = statement[i - 2] if i > 1 else " "
                in_name = (
                    earlier.isascii() and (earlier.isalnum() or earlier in "_$")
                ) or ord(earlier) >= 0x80
                state = "E'" if (before in "eE" and not in_name) else "'"
                i += 1
                continue
            if ch == '"':
                state, i = '"', i + 1
                continue
            if ch == "$":
                tag = _DOLLAR_TAG_RE.match(statement, i)
                before = statement[i - 1] if i else " "
                before_in_name = (
                    before.isascii() and (before.isalnum() or before in "_$")
                ) or ord(before) >= 0x80
                if tag is not None and not before_in_name:
                    state, i = tag.group(0), tag.end()
                    continue
            if ch == "\\":
                raise ValueError(
                    f"line {line}: psql command refused in captured schema: unquoted backslash"
                )
            i += 1
        elif state == "E'":
            if ch == "\\":
                i += 2
            elif ch == "'":
                if statement.startswith("''", i):
                    i += 2
                else:
                    state, i = None, i + 1
            else:
                i += 1
        elif state in ("'", '"'):
            closing = statement.find(state, i)
            if closing < 0:
                break
            if statement.startswith(state * 2, closing):
                i = closing + 2
            else:
                state, i = None, closing + 1
        elif state.startswith("/*"):
            depth = int(state[2:])
            opening, closing = statement.find("/*", i), statement.find("*/", i)
            if closing < 0:
                break
            if 0 <= opening < closing:
                state, i = f"/*{depth + 1}", opening + 2
            else:
                state, i = (f"/*{depth - 1}" if depth > 1 else None), closing + 2
        else:
            closing = statement.find(state, i)
            if closing < 0:
                break
            state, i = None, closing + len(state)


def sanitize_dump(text: str, *, langgraph_checkpointer: bool) -> str:
    """Sanitize a ``pg_dump`` script using ``bundle_statements`` (never ``source_schema/ddl.py``).

    - Strips PG 16.15 ``\\restrict`` / ``\\unrestrict`` lines while refusing any other psql command
      (including mid-statement unquoted backslashes such as ``\\gexec`` or ``\\!``).
    - Drops ``SET``, ``set_config``, ``CREATE SCHEMA public``, ``COMMENT ON SCHEMA public``,
      ``COMMENT ON EXTENSION``, and ``ALTER ... OWNER TO ...`` statements.
    - Folds ``ALTER TABLE ... ALTER COLUMN ... SET DEFAULT`` and
      ``ALTER TABLE ... ALTER COLUMN ... ADD GENERATED ... AS IDENTITY`` into ``CREATE TABLE``.
    - Moves sequences referenced by folded defaults (or owned by a table) before their ``CREATE TABLE``,
      and places ``ALTER SEQUENCE ... OWNED BY`` immediately after ``CREATE TABLE``.
    - Drops ``checkpoint*`` tables and statements targeting them when ``langgraph_checkpointer`` is True.
    """
    pre_stripped = _strip_restrict_lines(text)
    raw_statements: list[str] = []
    for kind, statement, _data, line in bundle_statements(pre_stripped):
        if kind == "command":
            if _PG_DUMP_RESTRICT_LINE.fullmatch(statement.strip()):
                continue
            raise ValueError(
                f"line {line}: psql command refused in captured schema: {statement.split()[0]}"
            )
        if kind == "copy":
            raise ValueError(
                f"line {line}: COPY FROM STDIN is not supported in captured schema"
            )
        cleaned = statement.strip()
        if not cleaned:
            continue
        _assert_no_unquoted_backslash(cleaned, line)
        if (
            _DROP_SET_RE.match(cleaned)
            or _DROP_SET_CONFIG_RE.match(cleaned)
            or _DROP_CREATE_PUBLIC_RE.fullmatch(cleaned)
            or _DROP_COMMENT_PUBLIC_RE.match(cleaned)
            or _DROP_COMMENT_EXTENSION_RE.match(cleaned)
            or _DROP_OWNER_TO_RE.fullmatch(cleaned)
        ):
            continue
        if langgraph_checkpointer and _is_checkpoint_statement(cleaned):
            continue
        raw_statements.append(cleaned)

    # First pass: index CREATE TABLE, CREATE SEQUENCE, ALTER SEQUENCE OWNED BY, SET DEFAULT, ADD IDENTITY.
    table_indices: dict[tuple[str, str], int] = {}
    seq_create_idx: dict[tuple[str, str], int] = {}
    seq_owned_by: dict[tuple[str, str], list[int]] = {}
    table_owned_seqs: dict[tuple[str, str], list[tuple[str, str]]] = {}
    pending_defaults: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}
    pending_identities: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}

    for idx, stmt in enumerate(raw_statements):
        if m := _CREATE_TABLE_RE.match(stmt):
            tkey = _parse_qual_ident(m.group("table"))
            table_indices.setdefault(tkey, idx)
        elif m := _CREATE_SEQUENCE_RE.match(stmt):
            skey = _parse_qual_ident(m.group("seq"))
            seq_create_idx.setdefault(skey, idx)
        elif m := _ALTER_SEQUENCE_OWNED_RE.match(stmt):
            skey = _parse_qual_ident(m.group("seq"))
            tkey = _parse_owner_table(m.group("owner"))
            seq_owned_by.setdefault(tkey, []).append(idx)
            table_owned_seqs.setdefault(tkey, []).append(skey)
        elif m := _ALTER_SET_DEFAULT_RE.match(stmt):
            tkey = _parse_qual_ident(m.group("table"))
            col_key = _norm_ident(m.group("column"))
            pending_defaults.setdefault(tkey, {})[col_key] = (
                idx,
                m.group("expr").strip(),
            )
        elif m := _ALTER_ADD_IDENTITY_RE.match(stmt):
            tkey = _parse_qual_ident(m.group("table"))
            col_key = _norm_ident(m.group("column"))
            pending_identities.setdefault(tkey, {})[col_key] = (
                idx,
                m.group("gen").strip(),
            )

    # Fold defaults and identities into CREATE TABLE statements; track consumed ALTER statements
    # and sequences that must be created before each CREATE TABLE.
    consumed: set[int] = set()
    rewritten: dict[int, str] = {}
    table_prereq_seqs: dict[tuple[str, str], list[tuple[str, str]]] = {}

    for tkey, tidx in table_indices.items():
        prereqs: list[tuple[str, str]] = []
        defaults_map = {
            col: expr for col, (_, expr) in pending_defaults.get(tkey, {}).items()
        }
        ident_map = {
            col: gen for col, (_, gen) in pending_identities.get(tkey, {}).items()
        }
        if defaults_map or ident_map:
            new_stmt, folded_defs, folded_ids = _fold_into_create_table(
                raw_statements[tidx], defaults_map, ident_map
            )
            rewritten[tidx] = new_stmt
            for col in folded_defs:
                stmt_idx, expr = pending_defaults[tkey][col]
                consumed.add(stmt_idx)
                for seq_match in _NEXTVAL_SEQ_RE.finditer(expr):
                    skey = _parse_qual_ident(seq_match.group(1))
                    if skey in seq_create_idx and skey not in prereqs:
                        prereqs.append(skey)
            for col in folded_ids:
                stmt_idx, _ = pending_identities[tkey][col]
                consumed.add(stmt_idx)
        # Any sequence with `ALTER SEQUENCE s OWNED BY t.c` must be created BEFORE
        # `CREATE TABLE t`, because the OWNED BY statement is emitted right after `CREATE TABLE t`.
        for skey in table_owned_seqs.get(tkey, ()):
            if skey in seq_create_idx and skey not in prereqs:
                prereqs.append(skey)
        if prereqs:
            table_prereq_seqs[tkey] = prereqs

    # Emit statements deterministically:
    # - Before CREATE TABLE t, emit any prerequisite CREATE SEQUENCE s not yet emitted.
    # - Immediately after CREATE TABLE t, emit any ALTER SEQUENCE s OWNED BY t.c not yet emitted.
    emitted: set[int] = set()
    output: list[str] = []
    idx_to_table = {tidx: tkey for tkey, tidx in table_indices.items()}

    for idx, stmt in enumerate(raw_statements):
        if idx in consumed or idx in emitted:
            continue
        tkey = idx_to_table.get(idx)
        if tkey is not None:
            for skey in table_prereq_seqs.get(tkey, ()):
                sidx = seq_create_idx.get(skey)
                if sidx is not None and sidx not in emitted and sidx not in consumed:
                    output.append(raw_statements[sidx])
                    emitted.add(sidx)
            output.append(rewritten.get(idx, stmt))
            emitted.add(idx)
            for oidx in seq_owned_by.get(tkey, ()):
                if oidx not in emitted and oidx not in consumed:
                    output.append(raw_statements[oidx])
                    emitted.add(oidx)
            continue
        output.append(rewritten.get(idx, stmt))
        emitted.add(idx)

    if not output:
        return ""
    # pg_dump emits functions before tables and relies on `check_function_bodies = false`
    # so `LANGUAGE sql` function bodies referencing later tables replay cleanly in both
    # round-trip verification and world seeding. All other input `SET` statements are dropped.
    return "SET check_function_bodies = false;\n" + "\n".join(output) + "\n"


# --- Live capture execution -------------------------------------------------------------------


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _terminate_capture_backends(super_dsn: str) -> None:
    """Terminate all active sessions of ``alk_capture`` on a pinned superuser connection."""
    import psycopg

    with psycopg.connect(
        super_dsn, autocommit=True, connect_timeout=5, options=PINNED_SEARCH_PATH
    ) as conn:
        conn.execute(
            "SELECT pg_catalog.pg_terminate_backend(pid) "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE usename = %s AND pid <> pg_catalog.pg_backend_pid()",
            (_CAPTURE_ROLE,),
        )


@contextmanager
def _sql_backend_watchdog(
    super_dsn: str, timeout_s: float
) -> Iterator[threading.Event]:
    """Client-side watchdog that terminates ``alk_capture`` backends after ``timeout_s``.

    Defends against migration SQL that overrides role ``statement_timeout`` (e.g.
    ``SET statement_timeout = 0; SELECT pg_sleep(1e9);``).
    """
    fired = threading.Event()

    def _on_timeout() -> None:
        fired.set()
        try:
            _terminate_capture_backends(super_dsn)
        except Exception as exc:  # noqa: BLE001 - best-effort watchdog cleanup
            logger.warning("live_schema: watchdog backend termination failed: %s", exc)

    timer = threading.Timer(max(0.1, timeout_s), _on_timeout)
    timer.daemon = True
    timer.start()
    try:
        yield fired
    finally:
        timer.cancel()


def _reset_databases(super_dsn: str) -> None:
    import psycopg

    with psycopg.connect(
        super_dsn, autocommit=True, options=PINNED_SEARCH_PATH
    ) as conn:
        conn.execute(
            "SELECT pg_catalog.pg_terminate_backend(pid) "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE (datname IN (%s, %s) OR usename = %s) "
            "AND pid <> pg_catalog.pg_backend_pid()",
            (_CAPTURE_DB, _ROUNDTRIP_DB, _CAPTURE_ROLE),
        )
        conn.execute(f"DROP DATABASE IF EXISTS {_ROUNDTRIP_DB}")
        conn.execute(f"DROP DATABASE IF EXISTS {_CAPTURE_DB}")
        conn.execute(
            f"CREATE DATABASE {_CAPTURE_DB} OWNER {_CAPTURE_ROLE} TEMPLATE template0"
        )


def _prepare_roundtrip_database(super_dsn: str) -> None:
    """Create a fresh ``alk_roundtrip`` database strictly AFTER migration execution finishes."""
    import psycopg

    with psycopg.connect(
        super_dsn, autocommit=True, options=PINNED_SEARCH_PATH
    ) as conn:
        conn.execute(
            "SELECT pg_catalog.pg_terminate_backend(pid) "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE (datname = %s OR usename = %s) "
            "AND pid <> pg_catalog.pg_backend_pid()",
            (_ROUNDTRIP_DB, _CAPTURE_ROLE),
        )
        conn.execute(f"DROP DATABASE IF EXISTS {_ROUNDTRIP_DB}")
        conn.execute(
            f"CREATE DATABASE {_ROUNDTRIP_DB} OWNER {_CAPTURE_ROLE} TEMPLATE template0"
        )


def _user_schemas(conn: Any) -> list[str]:
    rows = conn.execute(
        "SELECT nspname FROM pg_catalog.pg_namespace "
        "WHERE nspname NOT IN ('pg_catalog', 'information_schema') "
        "AND nspname NOT LIKE 'pg\\_%' "
        "ORDER BY nspname"
    ).fetchall()
    return [str(row[0]) for row in rows if row]


def _existing_bookkeeping_tables(conn: Any) -> list[str]:
    rows = conn.execute(
        "SELECT cls.relname "
        "FROM pg_catalog.pg_class cls "
        "JOIN pg_catalog.pg_namespace ns ON ns.oid = cls.relnamespace "
        "WHERE ns.nspname = 'public' AND cls.relkind = 'r' AND cls.relname = ANY(%s) "
        "ORDER BY cls.relname",
        (list(BOOKKEEPING),),
    ).fetchall()
    return [str(row[0]) for row in rows if row]


def _check_escalations(super_conn_info: Mapping[str, Any], *, dbname: str) -> list[str]:
    """Run ``_refuse_seed_escalation``'s queries plus unconditional SECURITY DEFINER refusal."""
    import psycopg

    findings: list[str] = []
    queries = seed_escalation_queries(WORLD_ROLE_GROUP)

    def _connect(target_db: str) -> Any:
        return psycopg.connect(
            host=str(super_conn_info.get("host") or "localhost"),
            port=int(super_conn_info["port"]),
            user=str(super_conn_info["user"]),
            password=str(super_conn_info.get("password") or ""),
            dbname=target_db,
            autocommit=True,
            options=PINNED_SEARCH_PATH,
        )

    with _connect("postgres") as pg_conn:
        for query in (
            PG_CATALOG_PLANTS,
            queries.our_roles,
            queries.other_roles,
            queries.code,
        ):
            for row in pg_conn.execute(query).fetchall():
                if row:
                    findings.append(str(row[0]))

    any_secdef_query = (
        "SELECT 'security definer function ' || p.oid::regprocedure::text "
        "FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
        "AND p.prosecdef"
    )
    with _connect(dbname) as db_conn:
        for query in (
            PG_CATALOG_PLANTS,
            queries.code,
            queries.harness_tables,
            any_secdef_query,
        ):
            for row in db_conn.execute(query).fetchall():
                if row:
                    findings.append(str(row[0]))
    return findings


def _inspect_all_schemas(
    conn_kwargs: Mapping[str, Any],
    *,
    source_digest_value: str,
    drop_checkpoints: bool,
) -> tuple[dict[str, Any], list[str]]:
    import psycopg

    with psycopg.connect(
        **conn_kwargs, autocommit=True, options=PINNED_SEARCH_PATH
    ) as conn:
        schemas = _user_schemas(conn)
        models: dict[str, Any] = {}
        table_names: list[str] = []
        for schema in schemas:
            model = inspect_postgres(
                conn, source_digest=source_digest_value, schema=schema
            )
            if drop_checkpoints:
                filtered_tables = tuple(
                    table
                    for table in model.tables
                    if not table.name.lower().startswith("checkpoint")
                )
                filtered_unsupported = tuple(
                    item
                    for item in model.unsupported
                    if not (item.location or "").lower().startswith("checkpoint")
                )
                model = SourceModel.create(
                    source_digest=model.source_digest,
                    engine=model.engine,
                    engine_version=model.engine_version,
                    tables=filtered_tables,
                    configuration_names=model.configuration_names,
                    unsupported=filtered_unsupported,
                )
            models[schema] = model
            for table in model.tables:
                table_names.append(
                    table.name if schema == "public" else f"{schema}.{table.name}"
                )
    return models, sorted(table_names)


def _resolve_control_process(
    source: Path,
    job: HarnessJob,
    contract: Mapping[str, Any] | None,
) -> SourceProcess:
    from ..bundle_author_v2 import _agent_scope, resolve_environment_plan
    from ..bundle_v2 import SourceProcess

    contract_body = dict(contract) if isinstance(contract, Mapping) else {}
    contract_modality = str(contract_body.get("modality") or "").strip().lower() or None
    runtime = contract_body.get("runtime")
    runtime = dict(runtime) if isinstance(runtime, Mapping) else {}
    subfolder = job.source.subfolder
    if subfolder:
        runtime, _agent_root, _run_folder = _agent_scope(
            source.resolve(), subfolder, runtime
        )
        contract_body = {**contract_body, "runtime": runtime}
    interface = runtime.get("interface") if isinstance(runtime, Mapping) else None
    contract_interface_kind = (
        str(interface.get("kind") or "").strip().lower() or None
        if isinstance(interface, Mapping)
        else None
    )
    env_plan = resolve_environment_plan(
        source,
        job,
        scenario_build=False,
        contract_modality=contract_modality,
        contract_interface_kind=contract_interface_kind,
        contract_runtime=(runtime if runtime else None),
        contract_model=contract_body.get("model"),
        contract_media_input=contract_body.get("media_input")
        if isinstance(contract_body.get("media_input"), Mapping)
        else None,
        runtime_dependencies=contract_body.get("runtime_dependencies"),
        tool_entrypoints=contract_body.get("tool_entrypoints"),
        dependencies=contract_body.get("dependencies"),
        data_store=contract_body.get("data_store"),
        environment_needs=contract_body.get("environment_needs"),
    )
    source_processes = [
        proc for proc in env_plan.processes if isinstance(proc, SourceProcess)
    ]
    for proc in source_processes:
        if proc.name == env_plan.control_service:
            return proc
    if source_processes:
        return source_processes[0]
    raise RuntimeError("no control source process found in environment plan")


def _resolve_tool_cwd(
    build_dir: Path, control_workdir: str, plan_cwd: str
) -> Path | None:
    """Resolve ``plan_cwd`` inside ``build_dir``, returning ``None`` if it lies outside ``control_workdir``."""
    norm_control = Path(control_workdir or ".").as_posix().strip("/") or "."
    norm_plan = Path(plan_cwd or ".").as_posix().strip("/") or "."
    if norm_plan == norm_control:
        return build_dir
    if norm_control == ".":
        candidate = _contained_no_symlink(build_dir, norm_plan)
        if candidate is not None and candidate.is_dir():
            return candidate
        return None
    if norm_plan.startswith(norm_control + "/"):
        rel = norm_plan[len(norm_control) + 1 :]
        candidate = _contained_no_symlink(build_dir, rel)
        if candidate is not None and candidate.is_dir():
            return candidate
    return None


def _dump_database(
    pg_dump_bin: str,
    *,
    port: int,
    password: str,
    bookkeeping_tables: Sequence[str],
    timeout_s: float = 60.0,
    deadline: float | None = None,
) -> tuple[str | None, str]:
    dump_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PGPASSWORD": password,
    }
    schema_budget = _remaining_budget(deadline, timeout_s)
    if schema_budget is not None and schema_budget <= 0:
        return None, "tool_timeout"
    try:
        schema_proc = subprocess.run(
            [
                pg_dump_bin,
                "--schema-only",
                "--no-owner",
                "--no-privileges",
                "--no-comments",
                "-h",
                "localhost",
                "-p",
                str(port),
                "-U",
                _CAPTURE_ROLE,
                "-d",
                _CAPTURE_DB,
            ],
            env=dump_env,
            capture_output=True,
            text=True,
            timeout=max(0.1, schema_budget if schema_budget is not None else timeout_s),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, "tool_timeout"
    except OSError as exc:
        logger.warning("live_schema: pg_dump --schema-only failed: %s", exc)
        return None, "tool_exit"
    if schema_proc.returncode != 0:
        logger.warning(
            "live_schema: pg_dump --schema-only exited %d: %s",
            schema_proc.returncode,
            (schema_proc.stderr or "")[-500:],
        )
        return None, "tool_exit"
    parts = [schema_proc.stdout]
    for table in sorted(bookkeeping_tables):
        if table not in BOOKKEEPING:
            continue
        table_budget = _remaining_budget(deadline, timeout_s)
        if table_budget is not None and table_budget <= 0:
            return None, "tool_timeout"
        try:
            data_proc = subprocess.run(
                [
                    pg_dump_bin,
                    "--data-only",
                    "--column-inserts",
                    f'--table=public."{table}"',
                    "-h",
                    "localhost",
                    "-p",
                    str(port),
                    "-U",
                    _CAPTURE_ROLE,
                    "-d",
                    _CAPTURE_DB,
                ],
                env=dump_env,
                capture_output=True,
                text=True,
                timeout=max(
                    0.1, table_budget if table_budget is not None else timeout_s
                ),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, "tool_timeout"
        except OSError as exc:
            logger.warning(
                "live_schema: pg_dump --data-only for %s failed: %s", table, exc
            )
            return None, "tool_exit"
        if data_proc.returncode != 0:
            logger.warning(
                "live_schema: pg_dump --data-only for %s exited %d",
                table,
                data_proc.returncode,
            )
            return None, "tool_exit"
        if data_proc.stdout.strip():
            parts.append(data_proc.stdout)
    return "\n".join(parts), "ok"


def _remaining_budget(deadline: float | None, cap: float) -> float | None:
    """Return remaining seconds up to ``cap``; ``0.0`` when ``deadline`` has passed."""
    if deadline is None:
        return cap
    return max(0.0, min(cap, deadline - time.monotonic()))


def _deadline_bounded_run(
    run: Callable[..., Any],
    deadline: float | None,
) -> Callable[..., Any]:
    """Wrap ``run`` so every invocation's ``timeout`` is capped at remaining ``deadline``."""
    if deadline is None:
        return run

    def _bounded(argv: Any, *args: Any, **kwargs: Any) -> Any:
        requested = kwargs.get("timeout")
        cap = float(requested) if requested is not None else float(TOOL_SECONDS)
        remaining = _remaining_budget(deadline, cap)
        if remaining is not None and remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        if remaining is not None:
            kwargs["timeout"] = max(0.1, remaining)
        return run(argv, *args, **kwargs)

    return _bounded


def _try_reset_databases(super_dsn: str) -> bool:
    import psycopg

    try:
        _reset_databases(super_dsn)
    except (psycopg.Error, OSError) as exc:
        logger.warning("live_schema: failed to reset scratch databases: %s", exc)
        return False
    return True


def _find_pg_binary(name: str) -> str | None:
    """Locate a PostgreSQL binary on ``PATH`` or standard ``/usr/lib/postgresql/*/bin`` dirs."""
    extra_dirs = [
        str(p)
        for p in sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True)
        if p.is_dir()
    ]
    search_path = os.pathsep.join(
        part for part in (os.environ.get("PATH", ""), *extra_dirs) if part
    )
    return shutil.which(name, path=search_path)


def _run_tool_bounded(
    run: Callable[..., subprocess.CompletedProcess],
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
    user: int,
    group: int,
) -> tuple[int, str]:
    """Run a code-tier migration tool with ``stdout`` discarded and ``stderr`` capped at 256 KiB."""
    r_fd, w_fd = os.pipe()
    tail = bytearray()

    def _drain() -> None:
        try:
            while True:
                chunk = os.read(r_fd, 8192)
                if not chunk:
                    break
                tail.extend(chunk)
                if len(tail) > _MAX_TOOL_OUTPUT_BYTES:
                    del tail[: len(tail) - _MAX_TOOL_OUTPUT_BYTES]
        except OSError:
            pass
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        try:
            proc = run(
                argv,
                cwd=cwd,
                env=env,
                timeout=timeout,
                user=user,
                group=group,
                stdout=subprocess.DEVNULL,
                stderr=w_fd,
                check=False,
            )
        finally:
            try:
                os.close(w_fd)
            except OSError:
                pass
    finally:
        reader.join(timeout=5.0)
    captured_err = tail.decode("utf-8", errors="replace")
    if not captured_err and getattr(proc, "stderr", None):
        raw_err = proc.stderr
        if isinstance(raw_err, bytes):
            captured_err = raw_err[-_MAX_TOOL_OUTPUT_BYTES:].decode(
                "utf-8", errors="replace"
            )
        else:
            captured_err = str(raw_err)[-_MAX_TOOL_OUTPUT_BYTES:]
    return int(proc.returncode), captured_err


def capture(
    *,
    job: HarnessJob,
    source: Path,
    authoring: Path,
    work: Path,
    run: Callable[..., subprocess.CompletedProcess] = declared_user_run,
    deadline: float | None = None,
) -> CaptureResult:
    """Capture a repository's live PostgreSQL schema against a throwaway scratch cluster."""
    import psycopg
    from psycopg import conninfo, sql

    source_root = Path(source)
    authoring_root = Path(authoring)
    work_root = Path(work)
    contract = _load_contract_quietly(authoring_root)
    plans = detect(source_root, contract)[:_MAX_PLANS]
    if not plans:
        return CaptureResult("skipped", None, "no_plan")

    if (
        all(plan.runs_repo_code for plan in plans)
        and isolation_mode() is not IsolationMode.PER_USER
    ):
        return CaptureResult("skipped", plans[0].tool, "isolation")

    pg_dump_bin = _find_pg_binary("pg_dump")
    if (
        not pg_dump_bin
        or not _find_pg_binary("initdb")
        or not _find_pg_binary("postgres")
    ):
        return CaptureResult("skipped", None, "no_pg_dump")

    if deadline is not None and time.monotonic() >= deadline:
        return CaptureResult("failed", plans[0].tool, "tool_timeout")

    work_root.mkdir(parents=True, exist_ok=True)
    os.chmod(work_root, 0o711)
    has_code_plan = any(plan.runs_repo_code for plan in plans)
    candidate_sock = work_root / "sock"
    ephemeral_sock_dir: Path | None = None
    # AF_UNIX sun_path is capped at 104 bytes on macOS and 108 on Linux; leave headroom for `/.s.PGSQL.<port>`.
    # Never place a code-tier socket under /tmp, which `namespace_argv` hides with a fresh tmpfs.
    sock_hidden = has_code_plan and any(
        candidate_sock.resolve() == h or candidate_sock.resolve().is_relative_to(h)
        for h in (Path("/tmp"), Path("/run"), Path("/home"))
    )
    if len(str(candidate_sock)) <= 80 and not sock_hidden:
        socket_dir = candidate_sock
        socket_dir.mkdir(parents=True, exist_ok=True)
    else:
        search_bases: tuple[Path, ...] = (
            (Path("/work"), Path("/var/tmp"))
            if has_code_plan
            else (Path("/work"), Path("/var/tmp"), Path("/tmp"))
        )
        sock_parent: Path | None = None
        for base in search_bases:
            if base.is_dir() and os.access(base, os.W_OK | os.X_OK):
                sock_parent = base
                break
        if sock_parent is None:
            return CaptureResult("failed", plans[0].tool, "tool_exit")
        ephemeral_sock_dir = Path(tempfile.mkdtemp(prefix="alks-", dir=sock_parent))
        socket_dir = ephemeral_sock_dir
    os.chmod(socket_dir, 0o711)

    folder = (
        recorded_folder((contract or {}).get("runtime"))
        if isinstance(contract, Mapping)
        else ""
    )
    check_root = (
        _contained_no_symlink(source_root, folder) if folder else source_root
    ) or source_root
    lg_checkpointer = uses_langgraph_postgres_checkpointer(check_root)

    capture_password = secrets.token_urlsafe(24)
    last_failure: CaptureResult | None = None
    skipped_isolation = False
    control: SourceProcess | None = None
    build_dir: Path | None = None

    with ExitStack() as stack:
        if ephemeral_sock_dir is not None:
            stack.callback(shutil.rmtree, ephemeral_sock_dir, True)
        try:
            super_dsn = stack.enter_context(
                scratch_cluster(parent=work_root, socket_dir=socket_dir)
            )
            super_info = conninfo.conninfo_to_dict(super_dsn)
            port = int(super_info["port"])
            with psycopg.connect(
                super_dsn, autocommit=True, options=PINNED_SEARCH_PATH
            ) as conn:
                conn.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOREPLICATION PASSWORD {}"
                    ).format(
                        sql.Identifier(_CAPTURE_ROLE), sql.Literal(capture_password)
                    )
                )
                conn.execute(
                    sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
                        sql.Identifier(_CAPTURE_ROLE), sql.Literal(STATEMENT_TIMEOUT)
                    )
                )
                conn.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
                        sql.Identifier(_CAPTURE_DB), sql.Identifier(_CAPTURE_ROLE)
                    )
                )
                ver_row = conn.execute(
                    "SELECT pg_catalog.current_setting('server_version_num')::int / 10000"
                ).fetchone()
                pg_major = int(ver_row[0]) if ver_row else 16
        except (psycopg.Error, OSError, RuntimeError) as exc:
            logger.warning("live_schema: scratch Postgres bootstrap failed: %s", exc)
            return CaptureResult("failed", plans[0].tool, "tool_exit")

        for idx, plan in enumerate(plans):
            if deadline is not None and time.monotonic() >= deadline:
                return CaptureResult("failed", plan.tool, "tool_timeout")

            executed_argv: tuple[str, ...] | None = plan.argv
            if not plan.runs_repo_code:
                sql_stage = work_root / f"sql-stage-{idx}"
                sql_stage.mkdir(parents=True, exist_ok=True)
                ok = True
                sql_timed_out = False
                for file_idx, rel_file in enumerate(plan.sql_files):
                    step_budget = _remaining_budget(deadline, SQL_STEP_TIMEOUT_SECONDS)
                    if step_budget is not None and step_budget <= 0:
                        return CaptureResult("failed", plan.tool, "tool_timeout")
                    sql_file = _contained_no_symlink(source_root, rel_file)
                    if sql_file is None or not sql_file.is_file():
                        ok = False
                        break
                    target_file = sql_file
                    if plan.tool is MigrationTool.NUMBERED_SQL:
                        stripped = strip_inline_down_migrations(
                            sql_file.read_text(encoding="utf-8-sig")
                        )
                        target_file = sql_stage / f"{file_idx:04d}_{sql_file.name}"
                        target_file.write_text(stripped, encoding="utf-8")
                    with _sql_backend_watchdog(
                        super_dsn, step_budget or SQL_STEP_TIMEOUT_SECONDS
                    ) as watchdog_fired:
                        try:
                            run_bundle_sql(
                                target_file,
                                port=port,
                                dbname=_CAPTURE_DB,
                                user=_CAPTURE_ROLE,
                                password=capture_password,
                            )
                        except (BundleSqlRefused, psycopg.Error, OSError) as exc:
                            logger.warning(
                                "live_schema: SQL file %s failed under %s: %s",
                                rel_file,
                                plan.tool.value,
                                exc,
                            )
                            ok = False
                            if watchdog_fired.is_set():
                                sql_timed_out = True
                            break
                if not ok:
                    last_failure = CaptureResult(
                        "failed",
                        plan.tool,
                        "tool_timeout" if sql_timed_out else "tool_exit",
                    )
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue
            else:
                if isolation_mode() is not IsolationMode.PER_USER:
                    skipped_isolation = True
                    continue
                build_budget = _remaining_budget(deadline, float(TOOL_SECONDS))
                if build_budget is not None and build_budget <= 0:
                    return CaptureResult("failed", plan.tool, "tool_timeout")
                try:
                    if control is None:
                        control = _resolve_control_process(source_root, job, contract)
                    if build_dir is None:
                        # Under PER_USER isolation (`os.umask(0o077)`), `build_root` must be
                        # traversable (`0o711`) by the declared process user (`svc-agent`),
                        # mirroring `process_runtime._open_for_declared_users`.
                        build_root = work_root / "build"
                        build_root.mkdir(parents=True, exist_ok=True)
                        os.chmod(build_root, 0o711)
                        build_dir = build_process_tree(
                            control,
                            source_root=source_root,
                            build_root=build_root,
                            run=_deadline_bounded_run(run, deadline),
                            build_step_timeout_seconds=build_budget
                            or float(TOOL_SECONDS),
                            build_step_network_retries=0,
                            **hosted_user_resolution(),
                        )
                except (
                    ProcessRuntimeError,
                    subprocess.TimeoutExpired,
                    OSError,
                    RuntimeError,
                ) as exc:
                    reason = (
                        "tool_timeout"
                        if isinstance(exc, subprocess.TimeoutExpired)
                        or (
                            isinstance(exc, ProcessRuntimeError)
                            and "timeout" in str(exc).lower()
                        )
                        else "tool_exit"
                    )
                    logger.warning("live_schema: build_process_tree failed: %s", exc)
                    last_failure = CaptureResult("failed", plan.tool, reason)
                    if (
                        reason == "tool_timeout"
                        and deadline is not None
                        and (_remaining_budget(deadline, 1.0) or 0.0) <= 0
                    ):
                        return last_failure
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue

                if plan.tool is MigrationTool.BOOT:
                    executed_argv = tuple(control.run_command)
                if not executed_argv:
                    last_failure = CaptureResult("failed", plan.tool, "tool_exit")
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue

                resolver = hosted_user_resolution()["user_resolver"]
                resolved_user = resolver(control.user.value)
                if resolved_user is None:
                    last_failure = CaptureResult("failed", plan.tool, "isolation")
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue

                tool_cwd = _resolve_tool_cwd(
                    build_dir, control.working_directory, plan.cwd
                )
                if tool_cwd is None:
                    logger.warning(
                        "live_schema: plan cwd %r is outside control working_directory %r",
                        plan.cwd,
                        control.working_directory,
                    )
                    last_failure = CaptureResult("failed", plan.tool, "tool_exit")
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue

                tool_argv: tuple[str, ...] = executed_argv
                if tool_cwd != build_dir and tool_argv[0].startswith(
                    (".venv/", "./node_modules/")
                ):
                    rel_bin = tool_argv[0].removeprefix("./")
                    if _contained_no_symlink(tool_cwd, rel_bin) is None:
                        root_bin = _contained_no_symlink(build_dir, rel_bin)
                        if root_bin is not None:
                            tool_argv = (str(root_bin), *tool_argv[1:])

                tool_budget = _remaining_budget(deadline, float(TOOL_SECONDS))
                if tool_budget is not None and tool_budget <= 0:
                    return CaptureResult("failed", plan.tool, "tool_timeout")
                env = _tool_env(
                    build_dir=build_dir,
                    control=control,
                    contract=contract,
                    socket_dir=socket_dir,
                    port=port,
                    password=capture_password,
                )
                try:
                    returncode, stderr_tail = _run_tool_bounded(
                        run,
                        namespace_argv(tool_argv),
                        cwd=tool_cwd,
                        env=env,
                        timeout=tool_budget or float(TOOL_SECONDS),
                        user=resolved_user.pw_uid,
                        group=resolved_user.pw_gid,
                    )
                except subprocess.TimeoutExpired:
                    last_failure = CaptureResult("failed", plan.tool, "tool_timeout")
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue
                except OSError as exc:
                    logger.warning(
                        "live_schema: %s exec failed: %s", plan.tool.value, exc
                    )
                    last_failure = CaptureResult("failed", plan.tool, "tool_exit")
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue
                if returncode != 0:
                    logger.warning(
                        "live_schema: %s exited %d: %s",
                        plan.tool.value,
                        returncode,
                        stderr_tail[-500:],
                    )
                    last_failure = CaptureResult("failed", plan.tool, "tool_exit")
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue

            # Dump schema + bookkeeping rows from alk_capture.
            dump_budget = _remaining_budget(deadline, 60.0)
            if dump_budget is not None and dump_budget <= 0:
                return CaptureResult("failed", plan.tool, "tool_timeout")
            try:
                _terminate_capture_backends(super_dsn)
                with psycopg.connect(
                    host="localhost",
                    port=port,
                    user=_CAPTURE_ROLE,
                    password=capture_password,
                    dbname=_CAPTURE_DB,
                    autocommit=True,
                    options=PINNED_SEARCH_PATH,
                ) as cap_conn:
                    existing_bookkeeping = _existing_bookkeeping_tables(cap_conn)
            except (psycopg.Error, OSError) as exc:
                logger.warning("live_schema: bookkeeping probe failed: %s", exc)
                last_failure = CaptureResult("failed", plan.tool, "tool_exit")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue

            raw_dump, dump_reason = _dump_database(
                pg_dump_bin,
                port=port,
                password=capture_password,
                bookkeeping_tables=existing_bookkeeping,
                timeout_s=dump_budget or 60.0,
                deadline=deadline,
            )
            if raw_dump is None:
                last_failure = CaptureResult("failed", plan.tool, dump_reason)
                if (
                    dump_reason == "tool_timeout"
                    and deadline is not None
                    and (_remaining_budget(deadline, 1.0) or 0.0) <= 0
                ):
                    return last_failure
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue

            try:
                sanitized = sanitize_dump(
                    raw_dump, langgraph_checkpointer=lg_checkpointer
                )
            except ValueError as exc:
                logger.warning("live_schema: sanitize_dump failed: %s", exc)
                last_failure = CaptureResult("failed", plan.tool, "sanitize")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue
            if not sanitized.strip():
                last_failure = CaptureResult("failed", plan.tool, "sanitize")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue

            # Create alk_roundtrip fresh AFTER migration execution so no migration can pre-seed it.
            roundtrip_budget = _remaining_budget(deadline, SQL_STEP_TIMEOUT_SECONDS)
            if roundtrip_budget is not None and roundtrip_budget <= 0:
                return CaptureResult("failed", plan.tool, "tool_timeout")
            try:
                _prepare_roundtrip_database(super_dsn)
            except (psycopg.Error, OSError) as exc:
                logger.warning("live_schema: failed to create roundtrip DB: %s", exc)
                last_failure = CaptureResult("failed", plan.tool, "roundtrip_mismatch")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue

            # Round-trip sanitized dump into alk_roundtrip as alk_capture.
            roundtrip_file = work_root / f"roundtrip-{idx}.sql"
            roundtrip_file.write_text(sanitized, encoding="utf-8")
            with _sql_backend_watchdog(
                super_dsn, roundtrip_budget or SQL_STEP_TIMEOUT_SECONDS
            ) as rt_watchdog_fired:
                try:
                    run_bundle_sql(
                        roundtrip_file,
                        port=port,
                        dbname=_ROUNDTRIP_DB,
                        user=_CAPTURE_ROLE,
                        password=capture_password,
                    )
                except (BundleSqlRefused, psycopg.Error, OSError) as exc:
                    logger.warning("live_schema: roundtrip SQL failed: %s", exc)
                    last_failure = CaptureResult(
                        "failed",
                        plan.tool,
                        "tool_timeout"
                        if rt_watchdog_fired.is_set()
                        else "roundtrip_mismatch",
                    )
                    if not _try_reset_databases(super_dsn):
                        return last_failure
                    continue

            # Escalation checks on alk_roundtrip + postgres.
            try:
                escalations = _check_escalations(super_info, dbname=_ROUNDTRIP_DB)
            except (psycopg.Error, OSError) as exc:
                logger.warning("live_schema: escalation check failed: %s", exc)
                last_failure = CaptureResult("failed", plan.tool, "escalation")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue
            if escalations:
                logger.warning("live_schema: escalation detected: %s", escalations)
                last_failure = CaptureResult("failed", plan.tool, "escalation")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue

            # Catalogue equality between alk_capture and alk_roundtrip.
            digest = source_digest(source_root, plan)
            try:
                capture_models, _ = _inspect_all_schemas(
                    {
                        "host": "localhost",
                        "port": port,
                        "user": _CAPTURE_ROLE,
                        "password": capture_password,
                        "dbname": _CAPTURE_DB,
                    },
                    source_digest_value=digest,
                    drop_checkpoints=lg_checkpointer,
                )
                roundtrip_models, roundtrip_tables = _inspect_all_schemas(
                    {
                        "host": "localhost",
                        "port": port,
                        "user": _CAPTURE_ROLE,
                        "password": capture_password,
                        "dbname": _ROUNDTRIP_DB,
                    },
                    source_digest_value=digest,
                    drop_checkpoints=False,
                )
            except (psycopg.Error, OSError) as exc:
                logger.warning("live_schema: catalogue inspection failed: %s", exc)
                last_failure = CaptureResult("failed", plan.tool, "roundtrip_mismatch")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue
            if not roundtrip_tables:
                last_failure = CaptureResult("failed", plan.tool, "sanitize")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue
            if capture_models != roundtrip_models:
                last_failure = CaptureResult("failed", plan.tool, "roundtrip_mismatch")
                if not _try_reset_databases(super_dsn):
                    return last_failure
                continue

            if deadline is not None and time.monotonic() >= deadline:
                return CaptureResult("failed", plan.tool, "tool_timeout")

            # Write SQL then metadata atomically.
            meta = {
                "schema_version": 1,
                "tool": plan.tool.value,
                "cwd": plan.cwd,
                "argv": list(executed_argv) if executed_argv is not None else None,
                "sql_files": list(plan.sql_files),
                "reads": list(plan.reads),
                "source_digest": digest,
                "pg_major": pg_major,
                "tables": roundtrip_tables,
                "bookkeeping": sorted(existing_bookkeeping),
            }
            _atomic_write_text(authoring_root / CAPTURED, sanitized)
            _atomic_write_text(
                authoring_root / CAPTURED_META,
                json.dumps(meta, indent=2, sort_keys=True) + "\n",
            )
            return CaptureResult("captured", plan.tool, "ok")

    if last_failure is not None:
        return last_failure
    if skipped_isolation:
        return CaptureResult("skipped", plans[0].tool, "isolation")
    return CaptureResult("skipped", None, "no_plan")


# --- kit_adapt.Adapter implementation ---------------------------------------------------------


def _make_capture_work_dir(authoring: Path) -> Path:
    """Create a work dir outside ``/tmp``, ``/run``, and ``/home`` so ``namespace_argv`` keeps it visible."""
    work_base = Path("/work")
    if work_base.is_dir() and os.access(work_base, os.W_OK | os.X_OK):
        return Path(tempfile.mkdtemp(prefix="alk-live-schema-", dir=work_base))
    parent = authoring.resolve().parent
    hidden_roots = (Path("/tmp"), Path("/run"), Path("/home"))
    if not any(
        parent == hidden or parent.is_relative_to(hidden) for hidden in hidden_roots
    ):
        return Path(tempfile.mkdtemp(prefix=".alk-live-schema-", dir=parent))
    var_tmp = Path("/var/tmp")
    if var_tmp.is_dir() and os.access(var_tmp, os.W_OK | os.X_OK):
        return Path(tempfile.mkdtemp(prefix="alk-live-schema-", dir=var_tmp))
    return Path(tempfile.mkdtemp(prefix=".alk-live-schema-", dir=parent))


_EXCEPTION_PREFIXES: tuple[str, ...] = (
    "RuntimeValidationError: ",
    "BundleAuthorError: ",
    "AlembicSchemaUnsupported: ",
)


class LiveSchemaAdapter:
    """Terminal adaptation lever that captures live PostgreSQL schema on static-schema refusal."""

    name: str = "live_schema"
    feature: str = "live_schema"
    requires_isolation: bool = False  # SQL tiers run without PER_USER; code tiers enforce PER_USER inside capture()

    def applies(self, ctx: AdaptContext) -> bool:
        message = str(ctx.exc).strip()
        changed = True
        while changed:
            changed = False
            for prefix in _EXCEPTION_PREFIXES:
                if message.startswith(prefix):
                    message = message[len(prefix) :].lstrip()
                    changed = True
        return any(message.startswith(prefix) for prefix in TRIGGERS)

    async def __call__(self, ctx: AdaptContext) -> Adapted | None:
        from ..kit_adapt import Adapted

        remaining = ctx.headroom()
        timeout_s = 600.0 if remaining is None else min(600.0, float(remaining))
        if timeout_s <= 0:
            print("kit adaptation: live_schema skipped - tool_timeout", flush=True)
            return None
        work = _make_capture_work_dir(ctx.authoring)
        deadline = time.monotonic() + timeout_s

        def _run_and_cleanup() -> CaptureResult:
            try:
                kwargs: dict[str, Any] = {
                    "job": ctx.job,
                    "source": ctx.source,
                    "authoring": ctx.authoring,
                    "work": work,
                }
                sig = inspect.signature(capture)
                if "deadline" in sig.parameters or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                ):
                    kwargs["deadline"] = deadline
                return capture(**kwargs)
            finally:
                # Cleanup runs strictly after capture() exits so we never rmtree a live cluster/build tree.
                shutil.rmtree(work, ignore_errors=True)

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_run_and_cleanup),
                timeout=timeout_s + 5.0,
            )
        except (TimeoutError, asyncio.TimeoutError):
            print("kit adaptation: live_schema failed - tool_timeout", flush=True)
            return None
        tool_label = result.tool.value if result.tool is not None else "-"
        print(
            f"kit adaptation: live_schema {result.status} {tool_label} {result.reason}",
            flush=True,
        )
        if result.status == "captured":
            return Adapted(self.name)
        return None


__all__ = [
    "BOOKKEEPING",
    "CAPTURED",
    "CAPTURED_META",
    "DB_URL_NAME",
    "STATEMENT_TIMEOUT",
    "TOOL_SECONDS",
    "TRIGGERS",
    "CaptureResult",
    "LiveSchemaAdapter",
    "MigrationPlan",
    "MigrationTool",
    "capture",
    "captured",
    "detect",
    "namespace_argv",
    "sanitize_dump",
    "source_digest",
]
