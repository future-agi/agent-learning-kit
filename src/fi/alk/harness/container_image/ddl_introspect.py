"""Stdlib-only Postgres & MySQL SQL DDL / migration schema introspector.

Single source of truth shared by host-side Python and in-container isolated
execution (``python3 -I -c``). Parses DDL structure and counts ``INSERT`` / ``COPY``
row tuples WITHOUT ever extracting, storing, or returning raw row values.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEFAULT_CONTAINER_SEARCH_ROOTS = (
    "/docker-entrypoint-initdb.d",
    "/app",
    "/data",
    "/srv",
    "/usr/src/app",
    "/opt/app",
    "/code",
    "/workspace",
    "/migrations",
    "/db",
)
_DEFAULT_DDL_SEARCH_ROOTS = DEFAULT_CONTAINER_SEARCH_ROOTS
VENDOR_DIR_NAMES = frozenset(
    {
        "node_modules",
        "site-packages",
        "dist-packages",
        "vendor",
        ".git",
        "__pycache__",
    }
)
_FLYWAY_UNDO_RE = re.compile(r"^U[0-9][^/]*__.*\.sql$", re.IGNORECASE)
_INLINE_DOWN_MARKER_RE = re.compile(
    r"^\s*--\s*(?:\+goose\s+Down\b|migrate:down\b)", re.IGNORECASE
)
_INLINE_UP_MARKER_RE = re.compile(
    r"^\s*--\s*(?:\+goose\s+Up\b|migrate:up\b)", re.IGNORECASE
)


def strip_inline_down_migrations(sql_text: str) -> str:
    """Drop inline rollback sections (Goose ``-- +goose Down``, dbmate ``-- migrate:down``)."""
    kept: list[str] = []
    in_down = False
    for line in sql_text.splitlines():
        if _INLINE_DOWN_MARKER_RE.match(line):
            in_down = True
            continue
        if _INLINE_UP_MARKER_RE.match(line):
            in_down = False
            continue
        if not in_down:
            kept.append(line)
    return "\n".join(kept)


def is_down_migration_file(path: Path) -> bool:
    """Return True for down/rollback/undo SQL migration files that must not be applied."""
    name = path.name
    lowered = name.lower()
    if (
        lowered == "down.sql"
        or lowered.endswith(".down.sql")
        or lowered.endswith("_down.sql")
    ):
        return True
    return _FLYWAY_UNDO_RE.match(name) is not None


def has_vendor_segment(path: Path, root: Path | None = None) -> bool:
    """Return True if ``path`` (relative to ``root`` when given) traverses a vendor directory."""
    if root is not None:
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            parts = path.parts
    else:
        parts = path.parts
    return any(part in VENDOR_DIR_NAMES for part in parts)

_CREATE_TYPE_ENUM_RE = re.compile(
    r"^\s*CREATE\s+TYPE\s+(?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)"
    r"\s+AS\s+ENUM\s*\((.+)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_TABLE_HEAD_RE = re.compile(
    r"^\s*CREATE\s+(?:(?:TEMP|TEMPORARY|UNLOGGED|GLOBAL|LOCAL)\s+)*TABLE\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))\s*\(",
    re.IGNORECASE,
)
_ALTER_TABLE_HEAD_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_HEAD_RE = re.compile(
    r"^\s*INSERT\s+(?:(?:LOW_PRIORITY|DELAYED|HIGH_PRIORITY|IGNORE|OR\s+\w+)\s+)*"
    r"(?:INTO\s+)?"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))",
    re.IGNORECASE,
)
_COPY_STDIN_RE = re.compile(
    r"^\s*COPY\s+"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))"
    r"(?:\s*\([^)]*\))?\s+FROM\s+STDIN\b[^;]*;\s*$",
    re.IGNORECASE,
)
_TABLE_CONSTRAINT_START_RE = re.compile(
    r"^\s*(?:CONSTRAINT\s+(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s+)?"
    r"(PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE(?:\s+(?:KEY|INDEX))?|CHECK|KEY|INDEX|FULLTEXT(?:\s+(?:KEY|INDEX))?|SPATIAL(?:\s+(?:KEY|INDEX))?|EXCLUDE)\b",
    re.IGNORECASE,
)
_TABLE_PK_RE = re.compile(
    r"^\s*(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\s*\(([^)]+)\)",
    re.IGNORECASE,
)
_TABLE_FK_RE = re.compile(
    r"^\s*(?:CONSTRAINT\s+\S+\s+)?FOREIGN\s+KEY\s*(?:\S+\s*)?\(([^)]+)\)\s+"
    r"REFERENCES\s+"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))"
    r"(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_INLINE_FK_RE = re.compile(
    r"\bREFERENCES\s+"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))"
    r"(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_CHECK_IN_CLAUSE_RE = re.compile(
    r"\bCHECK\s*\(\s*(?:\"|`|')?([A-Za-z_][A-Za-z0-9_]*)(?:\"|`|')?\s+IN\s*\(([^)]+)\)\s*\)",
    re.IGNORECASE,
)
_ENUM_TYPE_RE = re.compile(r"^ENUM\s*\((.+)\)$", re.IGNORECASE | re.DOTALL)
_COLUMN_HEAD_RE = re.compile(
    r"^\s*(\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_CONSTRAINT_STOP_RE = re.compile(
    r"\b(?:NOT\s+NULL|NULL|PRIMARY\s+KEY|UNIQUE|DEFAULT|REFERENCES|CHECK|"
    r"AUTO_INCREMENT|GENERATED|CONSTRAINT|COMMENT|COLLATE|CHARACTER\s+SET|"
    r"ON\s+UPDATE|ON\s+DELETE)\b",
    re.IGNORECASE,
)
_ALTER_ADD_FK_RE = re.compile(
    r"^\s*ADD\s+(?:CONSTRAINT\s+\S+\s+)?FOREIGN\s+KEY\s*(?:\S+\s*)?\(([^)]+)\)\s+"
    r"REFERENCES\s+"
    r"((?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?"
    r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*))"
    r"(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_ALTER_ADD_PK_RE = re.compile(
    r"^\s*ADD\s+(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY\s*\(([^)]+)\)",
    re.IGNORECASE,
)
_ALTER_ADD_COL_RE = re.compile(
    r"^\s*ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_ALTER_DROP_COL_RE = re.compile(
    r"^\s*DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?"
    r"(\"[A-Za-z_][A-Za-z0-9_]*\"|`[A-Za-z_][A-Za-z0-9_]*`|[A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_DOLLAR_TAG_RE = re.compile(r"\$[A-Za-z_0-9]*\$")
_VALUES_KW_RE = re.compile(r"VALUES\b", re.IGNORECASE)
_INSERT_END_KW_RE = re.compile(
    r"(?:ON\s+(?:CONFLICT|DUPLICATE)|RETURNING)\b", re.IGNORECASE
)


def require_sql_identifier(name: str, *, label: str = "identifier") -> str:
    """Validate a SQL identifier strictly as ``^[A-Za-z_][A-Za-z0-9_]*$``."""
    if not isinstance(name, str) or not SQL_IDENT_RE.fullmatch(name):
        raise ValueError(f"invalid SQL {label}: {name!r}")
    return name


def quote_sql_identifier(name: str) -> str:
    require_sql_identifier(name)
    return f'"{name}"'


def topological_table_order(
    table_names: list[str], relationships: list[dict[str, str]]
) -> list[str]:
    """Order tables parent-first using FK edges, breaking ties/cycles alphabetically."""
    known = set(table_names)
    deps: dict[str, set[str]] = {name: set() for name in known}
    children: dict[str, set[str]] = defaultdict(set)
    for rel in relationships:
        src = rel["from_table"]
        dst = rel["to_table"]
        if src in known and dst in known and src != dst:
            deps[src].add(dst)
            children[dst].add(src)

    in_degree = {name: len(parents) for name, parents in deps.items()}
    ready = deque(sorted(name for name, deg in in_degree.items() if deg == 0))
    ordered: list[str] = []
    while ready:
        current = ready.popleft()
        ordered.append(current)
        for child in sorted(children.get(current, ())):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                ready.append(child)
        ready = deque(sorted(ready))

    if len(ordered) < len(known):
        ordered.extend(sorted(known - set(ordered)))
    return ordered


def _unquote_ident(raw: str, *, label: str = "identifier") -> str:
    """Strip schema prefix and double-quote/backtick quoting, then strictly validate."""
    cleaned = raw.strip()
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1].strip()
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (
        cleaned.startswith("`") and cleaned.endswith("`")
    ):
        cleaned = cleaned[1:-1]
    return require_sql_identifier(cleaned, label=label)


def _extract_copy_counts_and_strip_stdin(sql: str) -> tuple[str, dict[str, int]]:
    """Count Postgres ``COPY ... FROM stdin`` rows without storing any row values."""
    counts: dict[str, int] = defaultdict(int)
    out_lines: list[str] = []
    in_copy_table: str | None = None

    for line in sql.splitlines():
        if in_copy_table is not None:
            if line.strip() == r"\.":
                in_copy_table = None
            elif line.strip():
                counts[in_copy_table] += 1
            continue

        match = _COPY_STDIN_RE.match(line)
        if match is not None:
            table_name = _unquote_ident(match.group(1), label="table name")
            in_copy_table = table_name
            continue
        out_lines.append(line)

    return "\n".join(out_lines), dict(counts)


def _strip_sql_comments(sql: str) -> str:
    """Remove SQL line/block comments without touching string literals or quoted identifiers."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Single-quoted string literal
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        out.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        # Double-quoted or backtick identifier
        if ch in ('"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                out.append(c)
                i += 1
                if c == quote:
                    if i < n and sql[i] == quote:
                        out.append(sql[i])
                        i += 1
                        continue
                    break
            continue
        # Line comment: -- or MySQL #
        if (ch == "-" and i + 1 < n and sql[i + 1] == "-") or ch == "#":
            while i < n and sql[i] != "\n":
                i += 1
            out.append("\n")
            continue
        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_sql_statements(sql: str) -> list[str]:
    """Split comment-stripped SQL into semicolon-delimited statements safely."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            buf.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                buf.append(c)
                if c == "\\" and i + 1 < n:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                if c == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in ('"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                buf.append(c)
                i += 1
                if c == quote:
                    if i < n and sql[i] == quote:
                        buf.append(sql[i])
                        i += 1
                        continue
                    break
            continue
        # Postgres dollar-quoted block $tag$ ... $tag$
        if ch == "$":
            tag_match = _DOLLAR_TAG_RE.match(sql, i)
            if tag_match is not None:
                tag = tag_match.group(0)
                end_idx = sql.find(tag, i + len(tag))
                if end_idx != -1:
                    buf.append(sql[i : end_idx + len(tag)])
                    i = end_idx + len(tag)
                    continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _extract_balanced_parens(text: str, open_idx: int) -> tuple[str, int] | None:
    """Extract content inside balanced parentheses starting at ``open_idx``."""
    if open_idx >= len(text) or text[open_idx] != "(":
        return None
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in ('"', "`"):
            quote = ch
            i += 1
            while i < n:
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i
        i += 1
    return None


def _split_top_level_commas(text: str) -> list[str]:
    """Split a comma-separated SQL clause respecting parentheses and quoted strings."""
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            buf.append(ch)
            i += 1
            while i < n:
                c = text[i]
                buf.append(c)
                if c == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if c == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in ('"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            while i < n:
                c = text[i]
                buf.append(c)
                i += 1
                if c == quote:
                    break
            continue
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(buf).strip()
            if part:
                items.append(part)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _count_insert_tuples(stmt: str) -> tuple[str, int] | None:
    """Count top-level ``VALUES (...), (...)`` tuples without extracting any row values."""
    head = _INSERT_HEAD_RE.match(stmt)
    if head is None:
        return None
    table_name = _unquote_ident(head.group(1), label="table name")

    # Find the keyword VALUES outside parentheses and quotes.
    i = head.end()
    n = len(stmt)
    depth = 0
    values_pos: int | None = None
    while i < n:
        ch = stmt[i]
        if ch == "'":
            i += 1
            while i < n:
                if stmt[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if stmt[i] == "'":
                    if i + 1 < n and stmt[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and _VALUES_KW_RE.match(stmt, i):
            values_pos = i + len("VALUES")
            break
        i += 1

    if values_pos is None:
        return table_name, 0

    # Count top-level (...) tuples after VALUES; stop at ON CONFLICT / ON DUPLICATE / RETURNING.
    tuple_count = 0
    depth = 0
    i = values_pos
    while i < n:
        ch = stmt[i]
        if ch == "'":
            i += 1
            while i < n:
                if stmt[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if stmt[i] == "'":
                    if i + 1 < n and stmt[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if depth == 0 and _INSERT_END_KW_RE.match(stmt, i):
            break
        if ch == "(":
            if depth == 0:
                tuple_count += 1
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        i += 1

    return table_name, tuple_count


def _normalize_sqlite_type(
    raw_type: str, custom_enums: Mapping[str, list[str]]
) -> tuple[str, list[str] | None]:
    """Map Postgres/MySQL column types to canonical SQLite types + optional ENUM values."""
    cleaned = " ".join(raw_type.strip().split())
    enum_match = _ENUM_TYPE_RE.match(cleaned)
    if enum_match is not None:
        literals = re.findall(r"'([^']*)'", enum_match.group(1))
        return "TEXT", literals or None

    # Check custom Postgres CREATE TYPE ... AS ENUM
    bare_type = cleaned.split("(", 1)[0].strip().strip('"`').lower()
    if "." in bare_type:
        bare_type = bare_type.rsplit(".", 1)[-1].strip('"`')
    if bare_type in custom_enums:
        return "TEXT", list(custom_enums[bare_type])

    upper = cleaned.upper()
    if re.match(r"^TINYINT\s*\(\s*1\s*\)", upper) or upper in ("BOOL", "BOOLEAN"):
        return "BOOLEAN", None
    if any(
        tok in upper
        for tok in (
            "SERIAL",
            "INT",
            "INTEGER",
            "BIGINT",
            "SMALLINT",
            "MEDIUMINT",
            "TINYINT",
            "YEAR",
        )
    ):
        return "INTEGER", None
    if any(
        tok in upper
        for tok in ("FLOAT", "DOUBLE", "REAL", "DECIMAL", "NUMERIC", "MONEY")
    ):
        return "REAL", None
    if any(tok in upper for tok in ("BYTEA", "BLOB", "BINARY", "VARBINARY")):
        return "BLOB", None
    return "TEXT", None


def _parse_column_def(
    item: str,
    table_name: str,
    custom_enums: Mapping[str, list[str]],
) -> tuple[dict[str, Any], list[dict[str, str]], list[str] | None] | None:
    """Parse one column definition inside CREATE TABLE or ALTER TABLE ADD COLUMN."""
    match = _COLUMN_HEAD_RE.match(item)
    if match is None:
        return None
    col_name = _unquote_ident(match.group(1), label="column name")
    rest = match.group(2).strip()

    # Extract type portion before first column constraint keyword outside parentheses.
    depth = 0
    split_at = len(rest)
    i = 0
    while i < len(rest):
        ch = rest[i]
        if ch == "'":
            i += 1
            while i < len(rest):
                if rest[i] == "\\" and i + 1 < len(rest):
                    i += 2
                    continue
                if rest[i] == "'":
                    if i + 1 < len(rest) and rest[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (i == 0 or rest[i - 1].isspace()):
            stop = _CONSTRAINT_STOP_RE.match(rest, i)
            if stop is not None:
                split_at = i
                break
        i += 1

    raw_type = rest[:split_at].strip()
    constraints = rest[split_at:].strip()

    # Strip MySQL UNSIGNED / ZEROFILL decorations from raw_type
    raw_type_clean = re.sub(
        r"\b(?:UNSIGNED|SIGNED|ZEROFILL)\b", "", raw_type, flags=re.IGNORECASE
    ).strip()
    sqlite_type, enum_literals = _normalize_sqlite_type(raw_type_clean, custom_enums)

    is_serial = bool(
        re.search(r"\b(?:SMALL|BIG)?SERIAL\b", raw_type_clean, re.IGNORECASE)
    )
    is_pk = bool(re.search(r"\bPRIMARY\s+KEY\b", constraints, re.IGNORECASE))
    is_not_null = (
        is_pk
        or is_serial
        or bool(re.search(r"\bNOT\s+NULL\b", constraints, re.IGNORECASE))
    )

    fks: list[dict[str, str]] = []
    for fk_match in _INLINE_FK_RE.finditer(constraints):
        ref_table = _unquote_ident(fk_match.group(1), label="referenced table name")
        raw_ref_col = fk_match.group(2)
        ref_col = (
            _unquote_ident(raw_ref_col.split(",", 1)[0], label="referenced column")
            if raw_ref_col
            else "id"
        )
        fks.append(
            {
                "from_table": table_name,
                "from_column": col_name,
                "to_table": ref_table,
                "to_column": ref_col,
            }
        )

    check_values: list[str] | None = enum_literals
    check_match = _CHECK_IN_CLAUSE_RE.search(constraints)
    if check_match is not None:
        lits = re.findall(r"'([^']*)'", check_match.group(2))
        if lits:
            check_values = lits

    col_info = {
        "name": col_name,
        "type": sqlite_type,
        "nullable": not is_not_null,
        "primary_key": is_pk,
        "default": None,
    }
    return col_info, fks, check_values


def render_sqlite_schema_sql(
    tables: Sequence[Mapping[str, Any]],
    relationships: Sequence[Mapping[str, str]],
    check_enums: Mapping[tuple[str, str], Sequence[str]] | None = None,
) -> str:
    """Emit canonical parent-first SQLite-compatible ``CREATE TABLE`` DDL."""
    tables_by_name = {str(t["name"]): t for t in tables}
    known_tables = set(tables_by_name)
    rels_list = [
        {
            "from_table": str(r["from_table"]),
            "from_column": str(r["from_column"]),
            "to_table": str(r["to_table"]),
            "to_column": str(r["to_column"]),
        }
        for r in relationships
    ]
    ordered = topological_table_order(list(tables_by_name.keys()), rels_list)

    fks_by_table: dict[str, list[dict[str, str]]] = defaultdict(list)
    for rel in rels_list:
        if rel["from_table"] in known_tables and rel["to_table"] in known_tables:
            fks_by_table[rel["from_table"]].append(rel)

    enums = check_enums or {}
    ddl_blocks: list[str] = []
    for table_name in ordered:
        table = tables_by_name[table_name]
        columns = list(table["columns"])
        pk_cols = [col["name"] for col in columns if col.get("primary_key")]
        single_pk = pk_cols[0] if len(pk_cols) == 1 else None

        col_lines: list[str] = []
        for col in columns:
            c_name = require_sql_identifier(str(col["name"]), label="column name")
            c_type, _ = _normalize_sqlite_type(str(col.get("type") or "TEXT"), {})
            parts = [quote_sql_identifier(c_name), c_type]
            if single_pk == c_name:
                parts.append("PRIMARY KEY")
            elif not col.get("nullable", True):
                parts.append("NOT NULL")
            allowed = enums.get((table_name, c_name))
            if allowed:
                escaped = ", ".join(
                    "'" + str(v).replace("'", "''") + "'" for v in allowed
                )
                parts.append(f"CHECK ({quote_sql_identifier(c_name)} IN ({escaped}))")
            col_lines.append("    " + " ".join(parts))

        if len(pk_cols) > 1:
            pk_list = ", ".join(quote_sql_identifier(c) for c in pk_cols)
            col_lines.append(f"    PRIMARY KEY ({pk_list})")

        seen_fks: set[tuple[str, str, str]] = set()
        for rel in sorted(
            fks_by_table.get(table_name, ()),
            key=lambda r: (r["from_column"], r["to_table"], r["to_column"]),
        ):
            key = (rel["from_column"], rel["to_table"], rel["to_column"])
            if key in seen_fks:
                continue
            seen_fks.add(key)
            col_lines.append(
                f"    FOREIGN KEY ({quote_sql_identifier(rel['from_column'])}) "
                f"REFERENCES {quote_sql_identifier(rel['to_table'])}"
                f"({quote_sql_identifier(rel['to_column'])})"
            )

        body = ",\n".join(col_lines)
        ddl_blocks.append(
            f"CREATE TABLE {quote_sql_identifier(table_name)} (\n{body}\n);"
        )

    return "\n\n".join(ddl_blocks)


def introspect_ddl_sql(
    sql_text: str,
    *,
    explicit_row_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Parse Postgres/MySQL DDL & migrations into metadata + canonical SQLite ``schema_sql``.

    Never extracts, stores, or returns any raw row values: only counts ``INSERT`` / ``COPY``
    tuples for scale metadata.
    """
    if not isinstance(sql_text, str):
        raise ValueError("DDL SQL text must be a string")

    up_only = strip_inline_down_migrations(sql_text)
    cleaned_copy, copy_counts = _extract_copy_counts_and_strip_stdin(up_only)
    stripped = _strip_sql_comments(cleaned_copy)
    statements = _split_sql_statements(stripped)

    custom_enums: dict[str, list[str]] = {}
    tables_by_name: dict[str, dict[str, Any]] = {}
    relationships: list[dict[str, str]] = []
    check_enums: dict[tuple[str, str], list[str]] = {}
    row_counts: dict[str, int] = defaultdict(int, copy_counts)

    for stmt in statements:
        enum_match = _CREATE_TYPE_ENUM_RE.match(stmt)
        if enum_match is not None:
            type_name = _unquote_ident(enum_match.group(1), label="enum type").lower()
            literals = re.findall(r"'([^']*)'", enum_match.group(2))
            if literals:
                custom_enums[type_name] = literals
            continue

        create_match = _CREATE_TABLE_HEAD_RE.match(stmt)
        if create_match is not None:
            table_name = _unquote_ident(create_match.group(1), label="table name")
            if table_name.startswith(("sqlite_", "_alk_")):
                continue
            open_paren = create_match.end() - 1
            extracted = _extract_balanced_parens(stmt, open_paren)
            if extracted is None:
                raise ValueError(f"unbalanced parentheses in CREATE TABLE {table_name}")
            body, _ = extracted
            columns: list[dict[str, Any]] = []
            pk_from_table: list[str] = []

            for raw_item in _split_top_level_commas(body):
                item = raw_item.strip()
                if not item:
                    continue
                if _TABLE_CONSTRAINT_START_RE.match(item):
                    pk_match = _TABLE_PK_RE.match(item)
                    if pk_match is not None:
                        for col_tok in _split_top_level_commas(pk_match.group(1)):
                            pk_from_table.append(
                                _unquote_ident(col_tok, label="primary key column")
                            )
                        continue
                    fk_match = _TABLE_FK_RE.match(item)
                    if fk_match is not None:
                        from_cols = [
                            _unquote_ident(tok, label="foreign key column")
                            for tok in _split_top_level_commas(fk_match.group(1))
                        ]
                        ref_table = _unquote_ident(
                            fk_match.group(2), label="referenced table name"
                        )
                        ref_cols = (
                            [
                                _unquote_ident(tok, label="referenced column")
                                for tok in _split_top_level_commas(fk_match.group(3))
                            ]
                            if fk_match.group(3)
                            else ["id"] * len(from_cols)
                        )
                        for idx, from_col in enumerate(from_cols):
                            to_col = ref_cols[idx] if idx < len(ref_cols) else "id"
                            relationships.append(
                                {
                                    "from_table": table_name,
                                    "from_column": from_col,
                                    "to_table": ref_table,
                                    "to_column": to_col,
                                }
                            )
                        continue
                    check_match = _CHECK_IN_CLAUSE_RE.search(item)
                    if check_match is not None:
                        col_ref = require_sql_identifier(
                            check_match.group(1), label="check column"
                        )
                        lits = re.findall(r"'([^']*)'", check_match.group(2))
                        if lits:
                            check_enums[(table_name, col_ref)] = lits
                    continue

                parsed_col = _parse_column_def(item, table_name, custom_enums)
                if parsed_col is None:
                    continue
                col_info, inline_fks, col_checks = parsed_col
                columns.append(col_info)
                relationships.extend(inline_fks)
                if col_checks:
                    check_enums[(table_name, col_info["name"])] = col_checks

            if pk_from_table:
                pk_set = set(pk_from_table)
                for col in columns:
                    if col["name"] in pk_set:
                        col["primary_key"] = True
                        col["nullable"] = False

            tables_by_name[table_name] = {
                "name": table_name,
                "columns": columns,
                "row_count": row_counts.get(table_name, 0),
            }
            continue

        alter_match = _ALTER_TABLE_HEAD_RE.match(stmt)
        if alter_match is not None:
            table_name = _unquote_ident(alter_match.group(1), label="table name")
            if table_name not in tables_by_name:
                continue
            action_body = alter_match.group(2).strip()
            for sub_action in _split_top_level_commas(action_body):
                sub = sub_action.strip()
                fk_match = _ALTER_ADD_FK_RE.match(sub)
                if fk_match is not None:
                    from_cols = [
                        _unquote_ident(tok, label="foreign key column")
                        for tok in _split_top_level_commas(fk_match.group(1))
                    ]
                    ref_table = _unquote_ident(
                        fk_match.group(2), label="referenced table name"
                    )
                    ref_cols = (
                        [
                            _unquote_ident(tok, label="referenced column")
                            for tok in _split_top_level_commas(fk_match.group(3))
                        ]
                        if fk_match.group(3)
                        else ["id"] * len(from_cols)
                    )
                    for idx, from_col in enumerate(from_cols):
                        to_col = ref_cols[idx] if idx < len(ref_cols) else "id"
                        relationships.append(
                            {
                                "from_table": table_name,
                                "from_column": from_col,
                                "to_table": ref_table,
                                "to_column": to_col,
                            }
                        )
                    continue
                pk_match = _ALTER_ADD_PK_RE.match(sub)
                if pk_match is not None:
                    pk_set = {
                        _unquote_ident(tok, label="primary key column")
                        for tok in _split_top_level_commas(pk_match.group(1))
                    }
                    for col in tables_by_name[table_name]["columns"]:
                        if col["name"] in pk_set:
                            col["primary_key"] = True
                            col["nullable"] = False
                    continue
                drop_match = _ALTER_DROP_COL_RE.match(sub)
                if drop_match is not None:
                    drop_col = _unquote_ident(drop_match.group(1), label="column name")
                    tables_by_name[table_name]["columns"] = [
                        col
                        for col in tables_by_name[table_name]["columns"]
                        if col["name"] != drop_col
                    ]
                    continue
                if re.match(
                    r"^\s*ADD\s+(?:CONSTRAINT|UNIQUE|CHECK|INDEX|KEY)\b",
                    sub,
                    re.IGNORECASE,
                ):
                    continue
                add_col_match = _ALTER_ADD_COL_RE.match(sub)
                if add_col_match is not None:
                    parsed_col = _parse_column_def(
                        add_col_match.group(1), table_name, custom_enums
                    )
                    if parsed_col is not None:
                        col_info, inline_fks, col_checks = parsed_col
                        existing_names = {
                            col["name"] for col in tables_by_name[table_name]["columns"]
                        }
                        if col_info["name"] not in existing_names:
                            tables_by_name[table_name]["columns"].append(col_info)
                        relationships.extend(inline_fks)
                        if col_checks:
                            check_enums[(table_name, col_info["name"])] = col_checks
            continue

        insert_count = _count_insert_tuples(stmt)
        if insert_count is not None:
            tbl, cnt = insert_count
            if cnt > 0:
                row_counts[tbl] += cnt

    if explicit_row_counts:
        for tbl_name, count in explicit_row_counts.items():
            if isinstance(count, int) and count >= 0:
                row_counts[tbl_name] = count

    known_tables = set(tables_by_name)
    dedup_rels: list[dict[str, str]] = []
    seen_rels: set[tuple[str, str, str, str]] = set()
    for rel in relationships:
        if rel["from_table"] not in known_tables or rel["to_table"] not in known_tables:
            continue
        key = (
            rel["from_table"],
            rel["from_column"],
            rel["to_table"],
            rel["to_column"],
        )
        if key not in seen_rels:
            seen_rels.add(key)
            dedup_rels.append(rel)

    dedup_rels.sort(
        key=lambda r: (r["from_table"], r["from_column"], r["to_table"], r["to_column"])
    )
    for name, table in tables_by_name.items():
        table["row_count"] = int(row_counts.get(name, 0))
        table_checks: list[dict[str, str]] = []
        for col in table["columns"]:
            col_enums = check_enums.get((name, col["name"]))
            if col_enums:
                col["enum_values"] = list(col_enums)
                escaped = ", ".join(
                    "'" + str(v).replace("'", "''") + "'" for v in col_enums
                )
                table_checks.append(
                    {
                        "name": f"ck_{name}_{col['name']}_in",
                        "expression": f"{quote_sql_identifier(col['name'])} IN ({escaped})",
                    }
                )
        table_checks.sort(key=lambda item: item["name"])
        table["check_constraints"] = table_checks

    tables = [tables_by_name[name] for name in sorted(tables_by_name)]
    schema_sql = render_sqlite_schema_sql(tables, dedup_rels, check_enums)
    return {
        "tables": tables,
        "relationships": dedup_rels,
        "schema_sql": schema_sql,
    }


def extract_check_enums_from_create_sql(
    table_name: str, create_sql: str
) -> tuple[dict[str, list[str]], list[dict[str, str]]]:
    """Extract CHECK (... IN (...)) enums and CheckConstraint dicts from a CREATE TABLE statement."""
    col_enums: dict[str, list[str]] = {}
    checks: list[dict[str, str]] = []
    seen_names: set[str] = set()
    for match in _CHECK_IN_CLAUSE_RE.finditer(create_sql or ""):
        col_name = match.group(1)
        literals = re.findall(r"'([^']*)'", match.group(2))
        if not literals:
            continue
        col_enums[col_name] = literals
        ck_name = f"ck_{table_name}_{col_name}_in"
        if ck_name not in seen_names:
            seen_names.add(ck_name)
            escaped = ", ".join("'" + str(v).replace("'", "''") + "'" for v in literals)
            checks.append(
                {
                    "name": ck_name,
                    "expression": f"{quote_sql_identifier(col_name)} IN ({escaped})",
                }
            )
    checks.sort(key=lambda item: item["name"])
    return col_enums, checks


def discover_ddl_files(roots: Iterable[Path]) -> list[Path]:
    """Deterministically discover SQL schema/migration/initdb files under ``roots``."""
    discovered: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        if root.is_file() and root.suffix.lower() == ".sql":
            resolved = root.resolve()
            if resolved not in seen:
                seen.add(resolved)
                discovered.append(root)
            continue
        if not root.is_dir():
            continue
        matches = sorted(
            p
            for p in root.rglob("*.sql")
            if p.is_file()
            and not has_vendor_segment(p, root)
            and not is_down_migration_file(p)
        )
        # Put base schema/init files ahead of numbered migrations within each root.
        matches.sort(
            key=lambda p: (
                0
                if p.name.lower() in ("schema.sql", "init.sql", "00_schema.sql")
                else 1,
                p.as_posix(),
            )
        )
        for path in matches:
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                discovered.append(path)
    return discovered


def introspect_ddl_files(
    paths: Sequence[Path],
    *,
    explicit_row_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Read and parse one or more SQL DDL/migration files into canonical metadata."""
    sql_files: list[Path] = []
    for item in paths:
        p = Path(item)
        if not p.exists():
            raise FileNotFoundError(f"DDL path not found: {p}")
        if p.is_dir():
            sql_files.extend(discover_ddl_files([p]))
        else:
            sql_files.append(p)
    if not sql_files:
        raise FileNotFoundError("no .sql DDL or migration files found")

    chunks = [
        strip_inline_down_migrations(file.read_text(encoding="utf-8"))
        for file in sql_files
    ]
    return introspect_ddl_sql(
        "\n\n".join(chunks),
        explicit_row_counts=explicit_row_counts,
    )
