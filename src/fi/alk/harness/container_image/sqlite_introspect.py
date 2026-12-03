"""Stdlib-only SQLite schema & container filesystem metadata introspector.

Single source of truth shared by host-side Python (``extract_sqlite_schema``) and
in-container isolated execution (``python3 -I -c <this file>``). Never reads row values.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VIRTUAL_TABLE_RE = re.compile(r"^\s*CREATE\s+VIRTUAL\s+TABLE\b", re.IGNORECASE)
_VIRTUAL_SHADOW_SUFFIXES = (
    "_content",
    "_data",
    "_idx",
    "_docsize",
    "_config",
    "_segdir",
    "_segments",
    "_stat",
)
_DEFAULT_SEARCH_ROOTS = ("/app", "/data", "/srv")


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


def _is_virtual_shadow(table_name: str, virtual_tables: set[str]) -> bool:
    return any(
        table_name == f"{vt}{suffix}"
        for vt in virtual_tables
        for suffix in _VIRTUAL_SHADOW_SUFFIXES
    )


def introspect_sqlite_file(db_path: Path) -> dict[str, Any]:
    """Read SQLite table/column/FK/DDL metadata read-only with ``immutable=1``.

    Skips ``sqlite_*``, ``_alk_*``, virtual tables (e.g. FTS5), and their shadow tables.
    Never reads row data (only ``COUNT(*)``).
    """
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"SQLite database not found: {path}")

    uri = f"file:{path.resolve()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND sql IS NOT NULL ORDER BY name"
        ).fetchall()

        virtual_tables: set[str] = {
            str(name)
            for name, sql in rows
            if _VIRTUAL_TABLE_RE.match(str(sql)) is not None
        }

        tables_by_name: dict[str, dict[str, Any]] = {}
        ddl_by_name: dict[str, str] = {}
        relationships: list[dict[str, str]] = []

        for raw_name, create_sql in rows:
            table_name = str(raw_name)
            if (
                table_name.startswith(("sqlite_", "_alk_"))
                or table_name in virtual_tables
                or _is_virtual_shadow(table_name, virtual_tables)
            ):
                continue

            require_sql_identifier(table_name, label="table name")
            quoted = quote_sql_identifier(table_name)
            col_rows = conn.execute(f"PRAGMA table_info({quoted})").fetchall()
            columns: list[dict[str, Any]] = []
            for col in col_rows:
                col_name = require_sql_identifier(str(col[1]), label="column name")
                columns.append(
                    {
                        "name": col_name,
                        "type": str(col[2] or "TEXT"),
                        "nullable": not bool(col[3]),
                        "primary_key": bool(col[5]),
                        "default": str(col[4]) if col[4] is not None else None,
                    }
                )

            count_row = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
            row_count = int(count_row[0]) if count_row else 0
            tables_by_name[table_name] = {
                "name": table_name,
                "columns": columns,
                "row_count": row_count,
            }
            ddl_by_name[table_name] = str(create_sql).strip().rstrip(";") + ";"

            fk_rows = conn.execute(f"PRAGMA foreign_key_list({quoted})").fetchall()
            for fk in fk_rows:
                ref_table = str(fk[2])
                if (
                    ref_table.startswith(("sqlite_", "_alk_"))
                    or ref_table in virtual_tables
                    or _is_virtual_shadow(ref_table, virtual_tables)
                ):
                    continue
                require_sql_identifier(ref_table, label="referenced table name")
                from_col = require_sql_identifier(
                    str(fk[3]), label="foreign key column"
                )
                to_col = require_sql_identifier(
                    str(fk[4] or "id"), label="referenced column"
                )
                relationships.append(
                    {
                        "from_table": table_name,
                        "from_column": from_col,
                        "to_table": ref_table,
                        "to_column": to_col,
                    }
                )

        ordered_names = topological_table_order(
            list(tables_by_name.keys()), relationships
        )
        tables = [tables_by_name[name] for name in sorted(tables_by_name)]
        relationships.sort(
            key=lambda rel: (
                rel["from_table"],
                rel["from_column"],
                rel["to_table"],
                rel["to_column"],
            )
        )
        schema_sql = "\n\n".join(ddl_by_name[name] for name in ordered_names)
        return {
            "tables": tables,
            "relationships": relationships,
            "schema_sql": schema_sql,
        }
    finally:
        conn.close()


def _find_first(roots: list[Path], patterns: tuple[str, ...]) -> Path | None:
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in patterns:
            matches = sorted(p for p in root.rglob(pattern) if p.is_file())
            if matches:
                return matches[0]
    return None


def probe_filesystem(config: dict[str, Any]) -> dict[str, Any]:
    """Run bounded, fail-loud read-only metadata discovery inside a container filesystem."""
    raw_roots = config.get("search_roots") or list(_DEFAULT_SEARCH_ROOTS)
    roots = [Path(r) for r in raw_roots]
    errors: list[str] = []
    tables: list[dict[str, Any]] = []
    relationships: list[dict[str, str]] = []
    schema_sql = ""
    openapi_spec: dict[str, Any] | None = None
    mcp_tools: list[dict[str, Any]] | None = None

    explicit_db = config.get("db_path")
    db_file = (
        Path(explicit_db)
        if explicit_db
        else _find_first(roots, ("*.sqlite", "*.sqlite3", "*.db"))
    )
    if explicit_db and (db_file is None or not db_file.is_file()):
        errors.append(f"explicit db_path not found: {explicit_db}")
    elif db_file is not None:
        try:
            extracted = introspect_sqlite_file(db_file)
            tables = extracted["tables"]
            relationships = extracted["relationships"]
            schema_sql = extracted["schema_sql"]
        except (OSError, ValueError, sqlite3.Error) as exc:
            errors.append(f"sqlite introspection failed for {db_file}: {exc}")

    explicit_openapi = config.get("openapi_path")
    openapi_file = (
        Path(explicit_openapi)
        if explicit_openapi
        else _find_first(roots, ("openapi.json", "swagger.json"))
    )
    if explicit_openapi and (openapi_file is None or not openapi_file.is_file()):
        errors.append(f"explicit openapi_path not found: {explicit_openapi}")
    elif openapi_file is not None:
        try:
            parsed = json.loads(openapi_file.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                errors.append(f"openapi spec must be a JSON object: {openapi_file}")
            else:
                openapi_spec = parsed
        except (OSError, ValueError) as exc:
            errors.append(f"failed to parse OpenAPI spec {openapi_file}: {exc}")

    explicit_mcp = config.get("mcp_tools_path")
    mcp_file = (
        Path(explicit_mcp) if explicit_mcp else _find_first(roots, ("mcp_tools.json",))
    )
    if explicit_mcp and (mcp_file is None or not mcp_file.is_file()):
        errors.append(f"explicit mcp_tools_path not found: {explicit_mcp}")
    elif mcp_file is not None:
        try:
            parsed_mcp = json.loads(mcp_file.read_text(encoding="utf-8"))
            if isinstance(parsed_mcp, list):
                mcp_tools = parsed_mcp
            elif isinstance(parsed_mcp, dict) and isinstance(
                parsed_mcp.get("tools"), list
            ):
                mcp_tools = parsed_mcp["tools"]
            else:
                errors.append(
                    f"MCP tools file must be a JSON list or object with 'tools' list: {mcp_file}"
                )
        except (OSError, ValueError) as exc:
            errors.append(f"failed to parse MCP tools file {mcp_file}: {exc}")

    return {
        "tables": tables,
        "relationships": relationships,
        "schema_sql": schema_sql,
        "openapi_spec": openapi_spec,
        "mcp_tools": mcp_tools,
        "errors": errors,
    }


def _main(argv: list[str]) -> int:
    config: dict[str, Any] = {}
    if len(argv) > 1 and argv[1]:
        try:
            loaded = json.loads(argv[1])
            if isinstance(loaded, dict):
                config = loaded
            else:
                print(
                    json.dumps({"errors": ["probe config must be a JSON object"]}),
                    flush=True,
                )
                return 1
        except ValueError as exc:
            print(
                json.dumps({"errors": [f"invalid probe config JSON: {exc}"]}),
                flush=True,
            )
            return 1

    result = probe_filesystem(config)
    print(json.dumps(result), flush=True)
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
