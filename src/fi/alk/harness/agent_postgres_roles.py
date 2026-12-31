"""Static discovery and idempotent seeding for PostgreSQL roles an agent switches to with SET ROLE."""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .world_roles import DECLARED_ROLES_MARKER, is_harness_role

_SKIPPED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".mypy_cache",
        ".pytest_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "env",
        "node_modules",
        "site-packages",
        "venv",
    }
)

_SIDE_DIRECTORIES = frozenset(
    {
        "tests",
        "test",
        "__tests__",
        "examples",
        "example",
        "samples",
        "sample",
        "demos",
        "demo",
        "docs",
        "doc",
        "evals",
        "eval",
        "scripts",
        "legacy",
        "notebooks",
        "vendor",
        "vendored",
    }
)

_SOURCE_SUFFIXES = frozenset(
    {
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".mts",
        ".cts",
        ".jsx",
        ".tsx",
        ".sql",
        ".go",
        ".rb",
        ".java",
        ".rs",
        ".php",
    }
)

_MAX_FILE_BYTES = 1_048_576

_SET_ROLE_RE = re.compile(
    r"""\bSET\s+(?:(?:LOCAL|SESSION)\s+)?ROLE\s+(?:"([^"\r\n;]+)"|'([^'\r\n;]+)'|([^\s;,'"()]+))""",
    re.IGNORECASE,
)

_CREATE_ROLE_RE = re.compile(
    r"""\bCREATE\s+(?:ROLE|USER|GROUP)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"([^"\r\n;]+)"|([A-Za-z_][A-Za-z0-9_$]*))""",
    re.IGNORECASE,
)

_SAFE_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")

_RESERVED_ROLE_NAMES = frozenset(
    {
        "postgres",
        "public",
        "current_user",
        "session_user",
        "current_role",
    }
)

_SQL_LINE_COMMENT_RE = re.compile(r"--[^\r\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


@dataclass(frozen=True)
class AgentRoleDiscovery:
    """Static PostgreSQL roles an agent switches to via SET [LOCAL|SESSION] ROLE."""

    roles: tuple[str, ...] = ()
    sources: dict[str, tuple[str, ...]] | None = None
    unseedable: tuple[tuple[str, str, str], ...] = ()


def unseedable_role_reason(role: str) -> str | None:
    """Return a refusal reason if ``role`` cannot be safely seeded in world-db, else None."""
    if not role or not role.strip():
        return "empty PostgreSQL role name"
    lower = role.lower()
    if lower in _RESERVED_ROLE_NAMES:
        return f"reserved PostgreSQL role {role!r} cannot be seeded by a bundle"
    if lower.startswith("pg_"):
        return f"PostgreSQL system role {role!r} cannot be seeded by a bundle"
    if is_harness_role(lower, include_migrator=True) or lower == DECLARED_ROLES_MARKER:
        return f"harness-owned role {role!r} cannot be seeded by a bundle"
    if not _SAFE_PG_IDENTIFIER_RE.fullmatch(role):
        return f"invalid PostgreSQL role identifier {role!r}"
    return None


def _is_dynamic_placeholder(token: str) -> bool:
    stripped = token.strip()
    if not stripped:
        return True
    if stripped[0] in "%$?:{<[@":
        return True
    return any(ch in stripped for ch in ("{", "}", "$", "%", "+", "=", "(", ")", "[", "]"))


def _extract_set_roles_from_text(text: str) -> list[str]:
    found: list[str] = []
    for match in _SET_ROLE_RE.finditer(text):
        quoted = match.group(1) if match.group(1) is not None else match.group(2)
        unquoted = match.group(3)
        if unquoted is not None:
            lower = unquoted.lower()
            if lower in {"none", "default"}:
                continue
            if _is_dynamic_placeholder(unquoted):
                continue
            found.append(lower)
        elif quoted is not None:
            if _is_dynamic_placeholder(quoted):
                continue
            found.append(quoted)
    return found


def _strip_sql_comments(sql_text: str) -> str:
    without_block = _SQL_BLOCK_COMMENT_RE.sub(" ", sql_text)
    return _SQL_LINE_COMMENT_RE.sub(" ", without_block)


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


def _extract_roles_from_python(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        roles: list[str] = []
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            roles.extend(_extract_set_roles_from_text(line))
        return roles
    docstrings = _docstring_constant_ids(tree)
    roles = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            roles.extend(_extract_set_roles_from_text(node.value))
    return roles


def _extract_roles_from_source(path: Path, text: str) -> list[str]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _extract_roles_from_python(text)
    if suffix == ".sql":
        return _extract_set_roles_from_text(_strip_sql_comments(text))
    roles: list[str] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("//", "/*", "*", "#", "--")):
            continue
        roles.extend(_extract_set_roles_from_text(line))
    return roles


def _iter_source_files(root: Path, *, suffixes: frozenset[str]) -> Iterable[Path]:
    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _SKIPPED_DIRECTORIES
            and d not in _SIDE_DIRECTORIES
            and not d.startswith(".")
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() not in suffixes:
                continue
            if path.is_symlink():
                try:
                    if not path.resolve().is_relative_to(resolved_root):
                        continue
                except (OSError, RuntimeError, ValueError):
                    continue
            try:
                if path.stat().st_size > _MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield path


def discover_agent_postgres_roles(agent_root: Path) -> AgentRoleDiscovery:
    """Scan agent source files for static ``SET [LOCAL|SESSION] ROLE <name>`` targets."""
    resolved_root = agent_root.resolve()
    if not resolved_root.is_dir():
        return AgentRoleDiscovery()
    seedable_sources: dict[str, set[str]] = {}
    unseedable: list[tuple[str, str, str]] = []
    seen_unseedable: set[tuple[str, str]] = set()
    for path in _iter_source_files(resolved_root, suffixes=_SOURCE_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "role" not in text.lower():
            continue
        roles = _extract_roles_from_source(path, text)
        if not roles:
            continue
        rel = path.resolve().relative_to(resolved_root).as_posix()
        for role in roles:
            reason = unseedable_role_reason(role)
            if reason is not None:
                key = (role, rel)
                if key not in seen_unseedable:
                    seen_unseedable.add(key)
                    unseedable.append((role, rel, reason))
                continue
            seedable_sources.setdefault(role, set()).add(rel)
    sorted_roles = tuple(sorted(seedable_sources))
    sources_map = {role: tuple(sorted(paths)) for role, paths in sorted(seedable_sources.items())}
    return AgentRoleDiscovery(
        roles=sorted_roles,
        sources=sources_map,
        unseedable=tuple(sorted(unseedable)),
    )


def sql_created_roles(sql_text: str) -> set[str]:
    """Return the set of role names created by ``CREATE ROLE/USER/GROUP`` statements in ``sql_text``."""
    if not sql_text or "create" not in sql_text.lower():
        return set()
    cleaned = _strip_sql_comments(sql_text)
    created: set[str] = set()
    for match in _CREATE_ROLE_RE.finditer(cleaned):
        quoted = match.group(1)
        unquoted = match.group(2)
        if quoted is not None:
            created.add(quoted)
        elif unquoted is not None:
            created.add(unquoted.lower())
    return created


def find_role_definition_sql_files(
    agent_root: Path,
    missing_roles: Iterable[str],
    *,
    already_included: Iterable[Path] = (),
) -> list[Path]:
    """Find repository ``.sql`` files not already included that define any role in ``missing_roles``."""
    needed = set(missing_roles)
    if not needed:
        return []
    resolved_root = agent_root.resolve()
    included_resolved = {p.resolve() for p in already_included}
    matched: list[Path] = []
    for path in _iter_source_files(resolved_root, suffixes=frozenset({".sql"})):
        if path.resolve() in included_resolved:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if sql_created_roles(text) & needed:
            matched.append(path)
    return matched


def agent_postgres_roles_ddl(roles: Sequence[str]) -> str:
    """Generate idempotent PostgreSQL DDL that creates NOLOGIN roles and grants read access on customer schemas."""
    unique_roles = list(dict.fromkeys(roles))
    if not unique_roles:
        return ""
    blocks: list[str] = []
    for role in unique_roles:
        reason = unseedable_role_reason(role)
        if reason is not None:
            raise ValueError(f"agent_postgres_role_unseedable: {reason}")
        blocks.append(
            "DO $$ DECLARE s text; tbl record; seq record; BEGIN\n"
            f"    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') THEN\n"
            f'        CREATE ROLE "{role}" NOLOGIN;\n'
            "    END IF;\n"
            "    FOR s IN SELECT nspname FROM pg_namespace\n"
            "        WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema' LOOP\n"
            "        IF s <> 'public' THEN\n"
            f"            EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', s, '{role}');\n"
            "        END IF;\n"
            "        FOR tbl IN SELECT c.relname FROM pg_class c\n"
            "            JOIN pg_namespace n ON n.oid = c.relnamespace\n"
            "            WHERE n.nspname = s\n"
            "              AND c.relkind IN ('r', 'p', 'v', 'm', 'f')\n"
            "              AND NOT (c.relname LIKE '\\_alk\\_%' OR c.relname = 'harness_seed_sentinel') LOOP\n"
            f"            EXECUTE format('GRANT SELECT ON TABLE %I.%I TO %I', s, tbl.relname, '{role}');\n"
            "        END LOOP;\n"
            "        FOR seq IN SELECT c.relname FROM pg_class c\n"
            "            JOIN pg_namespace n ON n.oid = c.relnamespace\n"
            "            WHERE n.nspname = s\n"
            "              AND c.relkind = 'S'\n"
            "              AND NOT (c.relname LIKE '\\_alk\\_%' OR c.relname = 'harness_seed_sentinel') LOOP\n"
            f"            EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %I.%I TO %I', s, seq.relname, '{role}');\n"
            "        END LOOP;\n"
            "    END LOOP;\n"
            "END $$;"
        )
    return "\n" + "\n".join(blocks) + "\n"
