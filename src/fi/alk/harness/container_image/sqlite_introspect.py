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
if (
    "DEFAULT_CONTAINER_SEARCH_ROOTS" not in globals()
    or "VENDOR_DIR_NAMES" not in globals()
):
    try:
        from .ddl_introspect import (
            DEFAULT_CONTAINER_SEARCH_ROOTS,
            VENDOR_DIR_NAMES,
        )
    except ImportError:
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

_DEFAULT_SEARCH_ROOTS = DEFAULT_CONTAINER_SEARCH_ROOTS
_DEFAULT_DDL_ROOTS = DEFAULT_CONTAINER_SEARCH_ROOTS
_VENDOR_DIRS = VENDOR_DIR_NAMES
_DDL_RUNTIMES = frozenset({"postgres_rest", "postgres_mcp", "mysql_rest", "mysql_mcp"})
_SQLITE_RUNTIMES = frozenset({"sqlite_rest", "sqlite_mcp"})
_MYSQL_DIALECT_RE = re.compile(
    r"\bAUTO_INCREMENT\b|\bENGINE\s*=|`[A-Za-z_][A-Za-z0-9_]*`",
    re.IGNORECASE,
)
_POSTGRES_ONLY_DIALECT_RE = re.compile(
    r"\b(?:BIG|SMALL)?SERIAL\b|\bCREATE\s+TYPE\b|\bJSONB\b|\bTIMESTAMPTZ\b",
    re.IGNORECASE,
)


def _detect_ddl_engine(ddl_text: str) -> str:
    """Infer ``'mysql'``, ``'postgres'``, or dialect-neutral ``'sql'`` from DDL text."""
    text = ddl_text or ""
    if _MYSQL_DIALECT_RE.search(text):
        return "mysql"
    if _POSTGRES_ONLY_DIALECT_RE.search(text):
        return "postgres"
    return "sql"
_OPENAPI_FILENAMES = (
    "openapi.json",
    "swagger.json",
    "openapi.yaml",
    "openapi.yml",
    "swagger.yaml",
    "swagger.yml",
)


def _get_ddl_helpers() -> tuple[Any, Any] | None:
    """Resolve DDL introspect helpers whether imported as a package or bundled in-container."""
    discover = globals().get("discover_ddl_files")
    introspect = globals().get("introspect_ddl_files")
    if callable(discover) and callable(introspect):
        return discover, introspect
    try:
        from .ddl_introspect import (
            discover_ddl_files as pkg_discover,
            introspect_ddl_files as pkg_introspect,
        )

        return pkg_discover, pkg_introspect
    except ImportError:
        return None


if "topological_table_order" not in globals():
    try:
        from .ddl_introspect import (
            SQL_IDENT_RE,
            quote_sql_identifier,
            require_sql_identifier,
            topological_table_order,
        )
    except ImportError:
        SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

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


def _get_check_extractor() -> Any:
    fn = globals().get("extract_check_enums_from_create_sql")
    if callable(fn):
        return fn
    try:
        from .ddl_introspect import extract_check_enums_from_create_sql as pkg_fn

        return pkg_fn
    except ImportError:
        return None


def _add_error(
    errors: list[str],
    error_items: list[dict[str, str]],
    *,
    code: str,
    detail: str,
    stage: str = "inspect_schema",
) -> None:
    errors.append(detail)
    error_items.append({"code": code, "stage": stage, "detail": detail})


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
        conn.execute("PRAGMA trusted_schema=OFF")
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
            check_extractor = _get_check_extractor()
            col_enums: dict[str, list[str]] = {}
            table_checks: list[dict[str, str]] = []
            if check_extractor is not None:
                col_enums, table_checks = check_extractor(table_name, str(create_sql))
            columns: list[dict[str, Any]] = []
            for col in col_rows:
                col_name = require_sql_identifier(str(col[1]), label="column name")
                col_entry: dict[str, Any] = {
                    "name": col_name,
                    "type": str(col[2] or ""),
                    "nullable": not bool(col[3]) and not bool(col[5]),
                    "primary_key": bool(col[5]),
                    "pk_order": int(col[5]),
                    "default": str(col[4]) if col[4] is not None else None,
                }
                if col_name in col_enums:
                    col_entry["enum_values"] = list(col_enums[col_name])
                columns.append(col_entry)

            unique_keys: list[list[str]] = []
            for idx_row in conn.execute(f"PRAGMA index_list({quoted})").fetchall():
                if not bool(idx_row[2]) or str(idx_row[3] or "") == "pk":
                    continue
                if len(idx_row) > 4 and bool(idx_row[4]):
                    continue
                idx_name = str(idx_row[1])
                idx_quoted = '"' + idx_name.replace('"', '""') + '"'
                idx_cols = conn.execute(f"PRAGMA index_info({idx_quoted})").fetchall()
                if any(c[2] is None for c in idx_cols):
                    continue
                key = [
                    require_sql_identifier(str(c[2]), label="unique key column")
                    for c in sorted(idx_cols, key=lambda item: int(item[0]))
                ]
                if key and key not in unique_keys:
                    unique_keys.append(key)
            unique_keys.sort()

            count_row = conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
            row_count = int(count_row[0]) if count_row else 0
            tables_by_name[table_name] = {
                "name": table_name,
                "columns": columns,
                "row_count": row_count,
                "unique_keys": unique_keys,
                "check_constraints": table_checks,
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


def _in_vendor_dir(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    return any(part in _VENDOR_DIRS for part in parts)


def _find_first(roots: list[Path], patterns: tuple[str, ...]) -> Path | None:
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in patterns:
            matches = sorted(
                p
                for p in root.rglob(pattern)
                if p.is_file() and not _in_vendor_dir(p, root)
            )
            if matches:
                return matches[0]
    return None


def _safe_load_yaml_no_aliases(raw_text: str) -> Any:
    """Parse YAML using CSafeLoader/SafeLoader with aliases disabled (prevents alias bombs)."""
    try:
        import yaml
    except ImportError as exc:
        raise ValueError(
            f"PyYAML is unavailable to parse YAML OpenAPI spec: {exc}"
        ) from exc

    loader_cls = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        for event in yaml.parse(raw_text, Loader=loader_cls):
            if isinstance(event, yaml.AliasEvent):
                raise ValueError("YAML aliases are not allowed in OpenAPI specs")
        return yaml.load(raw_text, Loader=loader_cls)  # nosec B506 - CSafeLoader/SafeLoader after alias scan
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc


def _parse_openapi_file(path: Path) -> Any:
    raw_text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        return _safe_load_yaml_no_aliases(raw_text)
    return json.loads(raw_text)


def probe_filesystem(config: dict[str, Any]) -> dict[str, Any]:
    """Run bounded, fail-loud read-only metadata discovery on exported container files."""
    runtime = str(config.get("runtime") or "auto").strip()
    is_auto = runtime == "auto"
    is_ddl_runtime = runtime in _DDL_RUNTIMES
    raw_roots = config.get("search_roots") or list(_DEFAULT_SEARCH_ROOTS)
    roots = [Path(r) for r in raw_roots]
    errors: list[str] = []
    error_items: list[dict[str, str]] = []
    tables: list[dict[str, Any]] = []
    relationships: list[dict[str, str]] = []
    schema_sql = ""
    openapi_spec: dict[str, Any] | None = None
    mcp_tools: list[dict[str, Any]] | None = None
    declared_runtime: str | None = None
    detected_engine: str | None = None
    detected_schema_source: str | None = None
    detected_openapi_source: str | None = None
    detected_mcp_source: str | None = None

    marker_file = _find_first(roots, ("alk_runtime.json", "runtime.json"))
    if marker_file is not None:
        try:
            marker_payload = json.loads(marker_file.read_text(encoding="utf-8"))
            if isinstance(marker_payload, dict) and isinstance(
                marker_payload.get("runtime"), str
            ):
                declared_runtime = marker_payload["runtime"].strip() or None
        except (OSError, ValueError) as exc:
            _add_error(
                errors,
                error_items,
                code="runtime_marker_invalid",
                stage="detect_runtime",
                detail=f"failed to parse runtime marker {marker_file}: {exc}",
            )
    if declared_runtime is None:
        raw_label_rt = config.get("label_runtime")
        if isinstance(raw_label_rt, str) and raw_label_rt.strip():
            declared_runtime = raw_label_rt.strip()

    explicit_ddl = config.get("ddl_path")
    explicit_db = config.get("db_path")

    def _run_ddl_introspect() -> bool:
        nonlocal tables, relationships, schema_sql, detected_engine, detected_schema_source
        helpers = _get_ddl_helpers()
        if helpers is None:
            _add_error(
                errors,
                error_items,
                code="ddl_introspect_failed",
                detail="DDL introspector module unavailable for SQL DDL inspection",
            )
            return False
        discover_fn, introspect_fn = helpers
        ddl_targets: list[Path] = []
        if explicit_ddl:
            if isinstance(explicit_ddl, list):
                ddl_targets = [Path(p) for p in explicit_ddl]
            else:
                ddl_targets = [Path(explicit_ddl)]
            missing_ddl = [str(p) for p in ddl_targets if not p.exists()]
            if missing_ddl:
                _add_error(
                    errors,
                    error_items,
                    code="ddl_path_not_found",
                    detail=f"explicit ddl_path not found: {', '.join(missing_ddl)}",
                )
                return False
        else:
            ddl_targets = discover_fn(roots)
        if not ddl_targets:
            return False
        try:
            raw_sql_chunks: list[str] = []
            for item in ddl_targets:
                if item.is_dir():
                    for sub in discover_fn([item]):
                        raw_sql_chunks.append(sub.read_text(encoding="utf-8"))
                elif item.is_file():
                    raw_sql_chunks.append(item.read_text(encoding="utf-8"))
            extracted = introspect_fn(ddl_targets)
            tables = extracted["tables"]
            relationships = extracted["relationships"]
            schema_sql = extracted["schema_sql"]
            detected_engine = _detect_ddl_engine("\n".join(raw_sql_chunks))
            detected_schema_source = str(ddl_targets[0])
            return True
        except (OSError, ValueError) as exc:
            _add_error(
                errors,
                error_items,
                code="ddl_introspect_failed",
                detail=f"SQL DDL introspection failed: {exc}",
            )
            return False

    def _run_sqlite_introspect() -> bool:
        nonlocal tables, relationships, schema_sql, detected_engine, detected_schema_source
        db_file = (
            Path(explicit_db)
            if explicit_db
            else _find_first(roots, ("*.sqlite", "*.sqlite3", "*.db"))
        )
        if explicit_db and (db_file is None or not db_file.is_file()):
            _add_error(
                errors,
                error_items,
                code="db_path_not_found",
                detail=f"explicit db_path not found: {explicit_db}",
            )
            return False
        if db_file is None:
            return False
        try:
            extracted = introspect_sqlite_file(db_file)
            tables = extracted["tables"]
            relationships = extracted["relationships"]
            schema_sql = extracted["schema_sql"]
            detected_engine = "sqlite"
            detected_schema_source = str(db_file)
            return True
        except (OSError, ValueError, sqlite3.Error) as exc:
            _add_error(
                errors,
                error_items,
                code="sqlite_introspect_failed",
                detail=f"sqlite introspection failed for {db_file}: {exc}",
            )
            return False

    skip_schema = bool(config.get("skip_schema"))
    skip_openapi = bool(config.get("skip_openapi"))
    skip_mcp = bool(config.get("skip_mcp"))

    if not skip_schema:
        if is_auto:
            if explicit_ddl:
                _run_ddl_introspect()
            elif explicit_db:
                _run_sqlite_introspect()
            elif declared_runtime in _DDL_RUNTIMES:
                _run_ddl_introspect()
            elif declared_runtime in _SQLITE_RUNTIMES:
                _run_sqlite_introspect()
            else:
                if not _run_sqlite_introspect() and not errors:
                    _run_ddl_introspect()
        elif is_ddl_runtime or explicit_ddl:
            _run_ddl_introspect()
        else:
            _run_sqlite_introspect()

    if not skip_openapi:
        explicit_openapi = config.get("openapi_path")
        openapi_file = (
            Path(explicit_openapi)
            if explicit_openapi
            else _find_first(roots, _OPENAPI_FILENAMES)
        )
        if explicit_openapi and (openapi_file is None or not openapi_file.is_file()):
            _add_error(
                errors,
                error_items,
                code="openapi_path_not_found",
                detail=f"explicit openapi_path not found: {explicit_openapi}",
            )
        elif openapi_file is not None:
            try:
                parsed = _parse_openapi_file(openapi_file)
                if not isinstance(parsed, dict):
                    _add_error(
                        errors,
                        error_items,
                        code="openapi_parse_failed",
                        detail=f"openapi spec must be a JSON/YAML object: {openapi_file}",
                    )
                else:
                    openapi_spec = parsed
                    detected_openapi_source = str(openapi_file)
            except (OSError, ValueError) as exc:
                _add_error(
                    errors,
                    error_items,
                    code="openapi_parse_failed",
                    detail=f"failed to parse OpenAPI spec {openapi_file}: {exc}",
                )

    if not skip_mcp:
        explicit_mcp = config.get("mcp_tools_path")
        mcp_file = (
            Path(explicit_mcp)
            if explicit_mcp
            else _find_first(roots, ("mcp_tools.json",))
        )
        if explicit_mcp and (mcp_file is None or not mcp_file.is_file()):
            _add_error(
                errors,
                error_items,
                code="mcp_tools_path_not_found",
                detail=f"explicit mcp_tools_path not found: {explicit_mcp}",
            )
        elif mcp_file is not None:
            try:
                parsed_mcp = json.loads(mcp_file.read_text(encoding="utf-8"))
                if isinstance(parsed_mcp, list):
                    mcp_tools = parsed_mcp
                    detected_mcp_source = str(mcp_file)
                elif isinstance(parsed_mcp, dict) and isinstance(
                    parsed_mcp.get("tools"), list
                ):
                    mcp_tools = parsed_mcp["tools"]
                    detected_mcp_source = str(mcp_file)
                else:
                    _add_error(
                        errors,
                        error_items,
                        code="mcp_tools_parse_failed",
                        detail=f"MCP tools file must be a JSON list or object with 'tools' list: {mcp_file}",
                    )
            except (OSError, ValueError) as exc:
                _add_error(
                    errors,
                    error_items,
                    code="mcp_tools_parse_failed",
                    detail=f"failed to parse MCP tools file {mcp_file}: {exc}",
                )

    return {
        "tables": tables,
        "relationships": relationships,
        "schema_sql": schema_sql,
        "openapi_spec": openapi_spec,
        "mcp_tools": mcp_tools,
        "declared_runtime": declared_runtime,
        "detected_engine": detected_engine,
        "detected_schema_source": detected_schema_source,
        "detected_openapi_source": detected_openapi_source,
        "detected_mcp_source": detected_mcp_source,
        "errors": errors,
        "error_items": error_items,
    }


def _main(argv: list[str]) -> int:
    config: dict[str, Any] = {}
    if len(argv) > 1 and argv[1]:
        try:
            loaded = json.loads(argv[1])
            if isinstance(loaded, dict):
                config = loaded
            else:
                detail = "probe config must be a JSON object"
                print(
                    json.dumps(
                        {
                            "errors": [detail],
                            "error_items": [
                                {
                                    "code": "probe_config_invalid",
                                    "stage": "inspect_schema",
                                    "detail": detail,
                                }
                            ],
                        }
                    ),
                    flush=True,
                )
                return 1
        except ValueError as exc:
            detail = f"invalid probe config JSON: {exc}"
            print(
                json.dumps(
                    {
                        "errors": [detail],
                        "error_items": [
                            {
                                "code": "probe_config_invalid",
                                "stage": "inspect_schema",
                                "detail": detail,
                            }
                        ],
                    }
                ),
                flush=True,
            )
            return 1

    result = probe_filesystem(config)
    print(json.dumps(result), flush=True)
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
