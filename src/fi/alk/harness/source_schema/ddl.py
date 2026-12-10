"""Shared DDL statement filtering for repository-owned SQL."""

from __future__ import annotations

import re

DOCUMENTED_DDL = re.compile(
    r"^(?:CREATE\s+(?:UNIQUE\s+)?(?:EXTENSION|INDEX|SEQUENCE|TABLE|TYPE)|ALTER\s+TABLE)\b",
    re.IGNORECASE,
)

_SQL_IDENT = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
_SAFE_SCHEMA_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$", re.ASCII)
_CREATE_SCHEMA = re.compile(
    r"CREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]{0,62})\s*;?",
    re.IGNORECASE | re.ASCII,
)
# PostgreSQL reserved and type/func keywords cannot be used as unquoted schema identifiers
# (e.g. `CREATE SCHEMA default;` or `CREATE SCHEMA user;` is a syntax error, and
# `SET search_path TO DEFAULT` resets the search path rather than targeting a schema).
_PG_RESERVED_KEYWORDS = frozenset(
    {
        "all",
        "analyse",
        "analyze",
        "and",
        "any",
        "array",
        "as",
        "asc",
        "asymmetric",
        "authorization",
        "binary",
        "both",
        "case",
        "cast",
        "check",
        "collate",
        "collation",
        "column",
        "concurrently",
        "constraint",
        "create",
        "cross",
        "current_catalog",
        "current_date",
        "current_role",
        "current_schema",
        "current_time",
        "current_timestamp",
        "current_user",
        "default",
        "deferrable",
        "desc",
        "distinct",
        "do",
        "else",
        "end",
        "except",
        "false",
        "fetch",
        "for",
        "foreign",
        "freeze",
        "from",
        "full",
        "grant",
        "group",
        "having",
        "ilike",
        "in",
        "initially",
        "inner",
        "intersect",
        "into",
        "is",
        "isnull",
        "join",
        "lateral",
        "leading",
        "left",
        "like",
        "limit",
        "localtime",
        "localtimestamp",
        "natural",
        "not",
        "notnull",
        "null",
        "offset",
        "on",
        "only",
        "or",
        "order",
        "outer",
        "overlaps",
        "placing",
        "primary",
        "references",
        "returning",
        "right",
        "select",
        "session_user",
        "similar",
        "some",
        "symmetric",
        "system_user",
        "table",
        "tablesample",
        "then",
        "to",
        "trailing",
        "true",
        "union",
        "unique",
        "user",
        "using",
        "variadic",
        "verbose",
        "when",
        "where",
        "window",
        "with",
    }
)
# Shortcut: matches sole-action ALTER TABLE statements only; a multi-action
# ALTER TABLE mixing schema DDL (e.g. ADD COLUMN) with ENABLE ROW LEVEL SECURITY
# passes through unchanged (producing a deny-all world, not a security bypass).
# Revisit if a real repository emits multi-action RLS ALTER TABLE statements.
_UNSAFE_WORLD_ALTER_TABLE = re.compile(
    rf"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:{_SQL_IDENT}\.){{0,2}}{_SQL_IDENT}(?:\s*\*)?\s+"
    r"(?:(?:ENABLE|DISABLE|NO\s+FORCE|FORCE)\s+ROW\s+LEVEL\s+SECURITY\b|OWNER\s+TO\b)",
    re.IGNORECASE,
)


def safe_schema_name(name: str) -> bool:
    """Whether ``name`` is a plain ASCII unquoted customer schema identifier safe for world seeding."""
    if _SAFE_SCHEMA_NAME.fullmatch(name) is None:
        return False
    lowered = name.lower()
    return (
        lowered not in {"public", "information_schema"}
        and lowered not in _PG_RESERVED_KEYWORDS
        and not lowered.startswith(("pg_", "alk_"))
    )


def _keep_ddl_statement(statement: str) -> bool:
    if (match := _CREATE_SCHEMA.fullmatch(statement)) is not None:
        return safe_schema_name(match.group("name"))
    return bool(DOCUMENTED_DDL.match(statement)) and not _UNSAFE_WORLD_ALTER_TABLE.match(statement)


def documented_ddl_statements(sql: str) -> list[str]:
    """Extract source schema DDL from a documented SQL block.

    The hosted world owns its database and rows. Setup blocks and migrations may define schema
    objects, but database creation, psql commands, and fixture mutations stay out of the adopted
    schema.
    """

    source = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("\\")
    )
    cleaned_chars: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(source):
        char = source[index]
        if quote is not None:
            cleaned_chars.append(char)
            if char == quote:
                if index + 1 < len(source) and source[index + 1] == quote:
                    index += 1
                    cleaned_chars.append(source[index])
                else:
                    quote = None
        elif char in {"'", '"'}:
            quote = char
            cleaned_chars.append(char)
        elif char == "-" and index + 1 < len(source) and source[index + 1] == "-":
            index = source.find("\n", index)
            if index == -1:
                break
            cleaned_chars.append("\n")
        else:
            cleaned_chars.append(char)
        index += 1
    cleaned = "".join(cleaned_chars)
    statements: list[str] = []
    start = 0
    quote = None
    index = 0
    while index < len(cleaned):
        char = cleaned[index]
        if quote is not None:
            if char == quote:
                if index + 1 < len(cleaned) and cleaned[index + 1] == quote:
                    index += 1
                else:
                    quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char == ";":
            statement = cleaned[start : index + 1].strip()
            if _keep_ddl_statement(statement):
                statements.append(statement + "\n")
            start = index + 1
        index += 1
    tail = cleaned[start:].strip()
    if tail and _keep_ddl_statement(tail):
        statements.append(tail + ";\n")
    return statements
