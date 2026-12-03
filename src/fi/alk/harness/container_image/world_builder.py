"""Synthetic non-PII world materialization and deterministic handler synthesis."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from ..releases import POLICY_TABLE
from ..world.runtime import GeneratedWorld
from ..world.snapshot import world_state_digest
from .ddl_introspect import render_sqlite_schema_sql
from .models import (
    ColumnInfo,
    ContainerImageError,
    ContainerImageInspection,
    DiscoveredTool,
    TableInfo,
)
from .sqlite_introspect import (
    quote_sql_identifier,
    require_sql_identifier,
    topological_table_order,
)

_CHECK_IN_RE = re.compile(
    r"CHECK\s*\(\s*[\"`']?([A-Za-z_][A-Za-z0-9_]*)[\"`']?\s+IN\s*\(([^)]+)\)\s*\)",
    re.IGNORECASE,
)

# Static handler bodies — identifiers are NEVER pasted into source or f-string templates.
# Only repr-encoded module constants (_TABLE, _PK, etc.) are prepended at generation time.

_READ_HANDLER_BODY = """
def handle(args, db):
    target = None
    for key in _ID_KEYS:
        if args.get(key) is not None:
            target = args[key]
            break
    table_q = '"' + _TABLE + '"'
    pk_q = '"' + _PK + '"'
    if target is not None:
        row = db.one(f"SELECT * FROM {table_q} WHERE {pk_q} = ?", (target,))
        if not row:
            raise ToolError(f"No {_TABLE} record for {target!r}", category="not_found")
        return dict(row)
    rows = db.query(f"SELECT * FROM {table_q} ORDER BY {pk_q} LIMIT 50")
    return {"items": [dict(row) for row in rows], "count": len(rows)}
""".lstrip()

_DELETE_HANDLER_BODY = """
def handle(args, db):
    target = None
    for key in _ID_KEYS:
        if args.get(key) is not None:
            target = args[key]
            break
    if target is None:
        raise ToolError(f"Missing record identifier for {_TOOL_NAME}", category="invalid_input")
    table_q = '"' + _TABLE + '"'
    pk_q = '"' + _PK + '"'
    row = db.one(f"SELECT * FROM {table_q} WHERE {pk_q} = ?", (target,))
    if not row:
        raise ToolError(f"No {_TABLE} record for {target!r}", category="not_found")
    db.execute(f"DELETE FROM {table_q} WHERE {pk_q} = ?", (target,))
    return {"deleted": True, _PK: target}
""".lstrip()

_UPDATE_HANDLER_BODY = """
def handle(args, db):
    target = None
    for key in _ID_KEYS:
        if args.get(key) is not None:
            target = args[key]
            break
    if target is None:
        raise ToolError(f"Missing record identifier for {_TOOL_NAME}", category="invalid_input")
    table_q = '"' + _TABLE + '"'
    pk_q = '"' + _PK + '"'
    row = db.one(f"SELECT * FROM {table_q} WHERE {pk_q} = ?", (target,))
    if not row:
        raise ToolError(f"No {_TABLE} record for {target!r}", category="not_found")
    updates = {col: args[col] for col in _UPDATABLE if col in args and args[col] is not None}
    if not updates and _FALLBACK_COL:
        updates[_FALLBACK_COL] = (
            _FALLBACK_ALT if row.get(_FALLBACK_COL) == _FALLBACK_VAL else _FALLBACK_VAL
        )
    if updates:
        clauses = ", ".join('"' + col + '" = ?' for col in updates)
        db.execute(
            f"UPDATE {table_q} SET {clauses} WHERE {pk_q} = ?",
            (*updates.values(), target),
        )
    updated = db.one(f"SELECT * FROM {table_q} WHERE {pk_q} = ?", (target,))
    return dict(updated) if updated else dict(row)
""".lstrip()

_CREATE_HANDLER_BODY = """
def handle(args, db):
    record = {}
    table_q = '"' + _TABLE + '"'
    pk_q = '"' + _PK + '"'
    existing = db.query(f"SELECT {pk_q} FROM {table_q}")
    next_idx = len(existing) + 100
    for col in _COLUMNS:
        if col in args and args[col] is not None:
            record[col] = args[col]
        elif col == _PK:
            record[col] = next_idx if _PK_IS_INT else f"{_DEFAULTS[col]}_{next_idx}"
        elif col in _FK_LOOKUP:
            parent_table, parent_col = _FK_LOOKUP[col]
            parent_tq = '"' + parent_table + '"'
            parent_cq = '"' + parent_col + '"'
            parent = db.one(f"SELECT {parent_cq} FROM {parent_tq} LIMIT 1")
            record[col] = parent[parent_col] if parent else _DEFAULTS[col]
        else:
            record[col] = _DEFAULTS[col]
    cols_sql = ", ".join('"' + col + '"' for col in _COLUMNS)
    marks = ", ".join("?" for _ in _COLUMNS)
    db.execute(
        f"INSERT INTO {table_q} ({cols_sql}) VALUES ({marks})",
        [record[col] for col in _COLUMNS],
    )
    created = db.one(f"SELECT * FROM {table_q} WHERE {pk_q} = ?", (record[_PK],))
    return dict(created) if created else record
""".lstrip()


class _ReadOnlyStateView:
    """Thin adapter letting ``snapshot.world_state_digest`` read a ``GeneratedWorld``."""

    def __init__(self, world: GeneratedWorld) -> None:
        self._world = world

    def read_only(self) -> GeneratedWorld:
        return self._world


def compute_world_state_digest(world: GeneratedWorld) -> str:
    """Canonical state digest delegated strictly to ``fi.alk.harness.world.snapshot``."""
    return world_state_digest(_ReadOnlyStateView(world))


def _is_int_type(sql_type: str) -> bool:
    return "INT" in (sql_type or "").upper()


def _is_real_type(sql_type: str) -> bool:
    upper = (sql_type or "").upper()
    return any(tok in upper for tok in ("REAL", "FLOA", "DOUB", "NUM", "DEC"))


def _is_bool_type(sql_type: str) -> bool:
    return "BOOL" in (sql_type or "").upper()


def _is_blob_type(sql_type: str) -> bool:
    return "BLOB" in (sql_type or "").upper()


def _parse_check_enums(schema_sql: str) -> dict[str, list[str]]:
    enums: dict[str, list[str]] = {}
    for match in _CHECK_IN_RE.finditer(schema_sql or ""):
        col = match.group(1)
        literals = re.findall(r"'([^']*)'", match.group(2))
        if literals:
            enums[col.lower()] = literals
    return enums


def _synthetic_pii_value(kind: str, col: ColumnInfo, idx: int) -> Any:
    if _is_int_type(col.type):
        return 1000 + idx
    if kind == "email":
        return f"synthetic.user.{idx}@example.test"
    if kind == "phone":
        return f"+1-555-010-{idx:04d}"
    if kind == "postal_address":
        return f"{100 + idx} Synthetic Ave, Example City, EX 0000{idx}"
    if kind == "payment_card":
        return f"0000-0000-0000-{idx:04d}"
    if kind == "ssn":
        return f"000-00-{idx:04d}"
    if kind == "date_of_birth":
        return f"1990-01-{idx:02d}"
    if kind == "person_name":
        return f"Synthetic Person {idx}"
    if kind == "ip_address":
        return f"192.0.2.{idx}"
    if kind == "government_id":
        return f"SYNTH-ID-{idx:04d}"
    return f"synthetic_{col.name}_{idx}"


def _synthetic_column_value(
    table: TableInfo,
    col: ColumnInfo,
    idx: int,
    *,
    pii_kind: str | None,
    check_enums: Mapping[str, list[str]],
) -> Any:
    if pii_kind is not None:
        return _synthetic_pii_value(pii_kind, col, idx)
    enum_values = check_enums.get(col.name.lower())
    if enum_values:
        return enum_values[(idx - 1) % len(enum_values)]
    if _is_int_type(col.type):
        return idx if col.primary_key else 100 * idx
    if _is_real_type(col.type):
        return round(10.0 * idx, 2)
    if _is_bool_type(col.type):
        return idx % 2
    if _is_blob_type(col.type):
        return f"synthetic_blob_{idx}".encode()
    lower = col.name.lower()
    if col.primary_key or lower == "id" or lower.endswith("_id"):
        return f"{table.name}_{idx}"
    if "status" in lower or "state" in lower:
        return "open" if idx % 2 == 1 else "completed"
    if any(tok in lower for tok in ("created", "updated", "timestamp", "_at", "date")):
        return f"2026-01-{idx:02d}T00:00:00Z"
    return f"synthetic_{table.name}_{col.name}_{idx}"


def primary_key_column(table: TableInfo) -> ColumnInfo:
    for col in table.columns:
        if col.primary_key:
            return col
    return table.columns[0]


def match_tool_table(
    tool: DiscoveredTool, tables: Sequence[TableInfo]
) -> TableInfo | None:
    if not tables:
        return None
    haystack = f"{tool.name} {tool.label}".lower()
    tokens = set(re.findall(r"[a-z0-9]+", haystack))
    best: tuple[int, TableInfo] | None = None
    for table in tables:
        t_low = table.name.lower()
        singular = t_low[:-1] if t_low.endswith("s") and len(t_low) > 2 else t_low
        score = 0
        if t_low in tokens:
            score = 3
        elif singular in tokens:
            score = 2
        elif t_low in haystack or singular in haystack:
            score = 1
        if score and (best is None or score > best[0]):
            best = (score, table)
    return best[1] if best is not None else tables[0]


def tool_action_kind(
    tool: DiscoveredTool,
) -> Literal["read", "create", "update", "delete"]:
    if not tool.mutates_state:
        return "read"
    combined = f"{tool.name} {tool.label}".lower()
    if combined.startswith(("delete", "remove")) or "delete " in combined:
        return "delete"
    if (
        combined.startswith(
            ("patch", "put", "update", "cancel", "refund", "set", "close")
        )
        or "patch " in combined
        or "put " in combined
    ):
        return "update"
    return "create"


def _safe_ident(name: str, *, label: str) -> str:
    try:
        return require_sql_identifier(name, label=label)
    except ValueError as exc:
        raise ContainerImageError("image_schema_invalid", str(exc)) from exc


def build_handler_source(
    tool: DiscoveredTool,
    table: TableInfo | None,
    *,
    fk_parents: Mapping[tuple[str, str], tuple[str, str]],
    pii_map: Mapping[tuple[str, str], str],
    check_enums: Mapping[str, list[str]],
) -> str:
    """Emit a deterministic stdlib-only handler with repr-only constant bindings."""
    if table is None or not table.columns:
        return (
            f"_TOOL_NAME = {tool.name!r}\n\n"
            "def handle(args, db):\n"
            "    return {'ok': True, 'tool': _TOOL_NAME, 'args': dict(args)}\n"
        )

    table_name = _safe_ident(table.name, label="table name")
    col_names = [_safe_ident(col.name, label="column name") for col in table.columns]
    pk = primary_key_column(table)
    pk_name = _safe_ident(pk.name, label="primary key column")
    action = tool_action_kind(tool)

    id_arg_candidates = [pk_name, "id", f"{table_name.rstrip('s')}_id"]
    for param_name in tool.parameters.get("properties") or {}:
        if (
            param_name == "id" or param_name.endswith("_id")
        ) and param_name not in id_arg_candidates:
            id_arg_candidates.append(param_name)

    if action == "read":
        header = (
            f"_TABLE = {table_name!r}\n"
            f"_PK = {pk_name!r}\n"
            f"_ID_KEYS = {id_arg_candidates!r}\n\n"
        )
        return header + _READ_HANDLER_BODY

    if action == "delete":
        header = (
            f"_TOOL_NAME = {tool.name!r}\n"
            f"_TABLE = {table_name!r}\n"
            f"_PK = {pk_name!r}\n"
            f"_ID_KEYS = {id_arg_candidates!r}\n\n"
        )
        return header + _DELETE_HANDLER_BODY

    if action == "update":
        non_pk_cols = [col for col in table.columns if col.name != pk_name]
        non_fk_cols = [
            col for col in non_pk_cols if (table_name, col.name) not in fk_parents
        ]
        candidate_cols = non_fk_cols or non_pk_cols
        fallback_col = next(
            (col.name for col in candidate_cols if "status" in col.name.lower()),
            candidate_cols[0].name if candidate_cols else "",
        )
        fallback_val: Any = "updated"
        fallback_alt: Any = "updated_alt"
        if fallback_col:
            fb_info = next(c for c in candidate_cols if c.name == fallback_col)
            fallback_val = _synthetic_column_value(
                table,
                fb_info,
                2,
                pii_kind=pii_map.get((table_name, fallback_col)),
                check_enums=check_enums,
            )
            fallback_alt = _synthetic_column_value(
                table,
                fb_info,
                3,
                pii_kind=pii_map.get((table_name, fallback_col)),
                check_enums=check_enums,
            )
        header = (
            f"_TOOL_NAME = {tool.name!r}\n"
            f"_TABLE = {table_name!r}\n"
            f"_PK = {pk_name!r}\n"
            f"_ID_KEYS = {id_arg_candidates!r}\n"
            f"_UPDATABLE = {[c.name for c in non_pk_cols]!r}\n"
            f"_FALLBACK_COL = {fallback_col!r}\n"
            f"_FALLBACK_VAL = {fallback_val!r}\n"
            f"_FALLBACK_ALT = {fallback_alt!r}\n\n"
        )
        return header + _UPDATE_HANDLER_BODY

    # action == "create"
    defaults: dict[str, Any] = {}
    fk_lookup: dict[str, tuple[str, str]] = {}
    for col in table.columns:
        fk = fk_parents.get((table_name, col.name))
        if fk is not None:
            fk_lookup[col.name] = (
                _safe_ident(fk[0], label="referenced table"),
                _safe_ident(fk[1], label="referenced column"),
            )
        defaults[col.name] = _synthetic_column_value(
            table,
            col,
            100,
            pii_kind=pii_map.get((table_name, col.name)),
            check_enums=check_enums,
        )
    header = (
        f"_TABLE = {table_name!r}\n"
        f"_PK = {pk_name!r}\n"
        f"_PK_IS_INT = {_is_int_type(pk.type)!r}\n"
        f"_COLUMNS = {col_names!r}\n"
        f"_DEFAULTS = {defaults!r}\n"
        f"_FK_LOOKUP = {fk_lookup!r}\n\n"
    )
    return header + _CREATE_HANDLER_BODY


def _verify_world_schema_clean(
    world: GeneratedWorld, expected_tables: set[str]
) -> None:
    """Verify untrusted schema_sql created ONLY expected empty tables."""
    allowed_tables = expected_tables | {POLICY_TABLE, "sqlite_sequence"}
    master_rows = world.store.query(
        "SELECT type, name FROM sqlite_master ORDER BY type, name"
    )
    found_tables: set[str] = set()
    for entry in master_rows:
        obj_type = str(entry["type"])
        obj_name = str(entry["name"])
        if obj_type == "table" and obj_name in allowed_tables:
            found_tables.add(obj_name)
            continue
        if obj_type == "index" and obj_name.startswith("sqlite_autoindex_"):
            continue
        raise ContainerImageError(
            "image_schema_invalid",
            f"disallowed SQLite object created by schema_sql: {obj_type} {obj_name!r}",
        )
    temp_rows = world.store.query(
        "SELECT type, name FROM sqlite_temp_master ORDER BY type, name"
    )
    for entry in temp_rows:
        obj_type = str(entry["type"])
        obj_name = str(entry["name"])
        raise ContainerImageError(
            "image_schema_invalid",
            f"disallowed temporary SQLite object created by schema_sql: {obj_type} {obj_name!r}",
        )
    tables_to_verify_empty = (
        expected_tables | {POLICY_TABLE} | (found_tables & {"sqlite_sequence"})
    )
    for table_name in sorted(tables_to_verify_empty):
        quoted_check = quote_sql_identifier(_safe_ident(table_name, label="table name"))
        count_row = world.store.query(f"SELECT COUNT(*) AS cnt FROM {quoted_check}")
        existing_count = int(count_row[0]["cnt"]) if count_row else 0
        if existing_count != 0:
            raise ContainerImageError(
                "image_schema_invalid",
                f"schema_sql must not pre-populate table {table_name!r} (found {existing_count} rows)",
            )


def effective_tables_and_schema(
    inspection: ContainerImageInspection,
) -> tuple[list[TableInfo], str]:
    """Apply ``drop_column`` PII choices, refusing to drop structural PK/FK columns."""
    dropped: set[tuple[str, str]] = {
        (item.table, item.column)
        for item in inspection.personal_data
        if item.action == "drop_column"
    }
    if not dropped:
        return list(inspection.tables), inspection.schema_sql

    tables_by_name = {table.name: table for table in inspection.tables}
    fk_columns: set[tuple[str, str]] = set()
    for rel in inspection.relationships:
        fk_columns.add((rel.from_table, rel.from_column))
        fk_columns.add((rel.to_table, rel.to_column))

    for table_name, col_name in sorted(dropped):
        if (table_name, col_name) in fk_columns:
            raise ContainerImageError(
                "image_schema_invalid",
                f"cannot drop foreign key column {table_name}.{col_name}",
            )
        table = tables_by_name.get(table_name)
        if table is None or not table.columns:
            continue
        col_obj = next((c for c in table.columns if c.name == col_name), None)
        if col_obj is None:
            continue
        pk_col = primary_key_column(table)
        if col_obj.primary_key or col_obj.name == pk_col.name or len(table.columns) <= 1:
            raise ContainerImageError(
                "image_schema_invalid",
                f"cannot drop primary key column {table_name}.{col_name}",
            )

    effective_tables = [
        TableInfo(
            name=table.name,
            columns=[
                col
                for col in table.columns
                if (table.name, col.name) not in dropped
            ],
            row_count=table.row_count,
        )
        for table in inspection.tables
    ]

    parsed_enums = _parse_check_enums(inspection.schema_sql)
    check_enums_by_col: dict[tuple[str, str], list[str]] = {}
    for table in effective_tables:
        for col in table.columns:
            if col.name.lower() in parsed_enums:
                check_enums_by_col[(table.name, col.name)] = parsed_enums[
                    col.name.lower()
                ]

    rebuilt_sql = render_sqlite_schema_sql(
        [table.model_dump() for table in effective_tables],
        [rel.model_dump() for rel in inspection.relationships],
        check_enums_by_col,
    )
    return effective_tables, rebuilt_sql


def materialize_synthetic_world(
    inspection: ContainerImageInspection,
    *,
    world_name: str,
    seed_rows_per_table: int = 2,
) -> GeneratedWorld:
    """Build a fresh in-memory ``GeneratedWorld`` with synthetic non-PII rows & handlers."""
    effective_tables, effective_schema_sql = effective_tables_and_schema(inspection)
    has_dropped_columns = effective_schema_sql != inspection.schema_sql
    expected_tables = {table.name for table in effective_tables}

    # Always validate raw inspection.schema_sql first even when drop_column rebuilds DDL.
    if has_dropped_columns and inspection.schema_sql.strip():
        check_world = GeneratedWorld(":memory:", kind="sqlite")
        try:
            check_world.store.apply(
                inspection.schema_sql.strip()
                + "\n\n"
                + f'CREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" '
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL);"
            )
            _verify_world_schema_clean(check_world, expected_tables)
        except sqlite3.Error as exc:
            raise ContainerImageError(
                "container_world_unmaterializable",
                f"failed to materialize SQLite synthetic world: {exc}",
            ) from exc
        finally:
            check_world.close()

    world = GeneratedWorld(":memory:", kind="sqlite")
    world.name = world_name
    try:
        schema_parts: list[str] = []
        if effective_schema_sql.strip():
            schema_parts.append(effective_schema_sql.strip())
        schema_parts.append(
            f'CREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" '
            "(name TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )
        world.store.apply("\n\n".join(schema_parts))
        _verify_world_schema_clean(world, expected_tables)

        pii_map = {
            (item.table, item.column): item.kind
            for item in inspection.personal_data
            if item.action == "replace_with_generated_data"
        }
        check_enums = _parse_check_enums(effective_schema_sql)
        fk_parents: dict[tuple[str, str], tuple[str, str]] = {
            (rel.from_table, rel.from_column): (rel.to_table, rel.to_column)
            for rel in inspection.relationships
        }
        tables_by_name = {table.name: table for table in effective_tables}
        ordered_tables = topological_table_order(
            list(tables_by_name.keys()),
            [
                {"from_table": rel.from_table, "to_table": rel.to_table}
                for rel in inspection.relationships
            ],
        )

        seeded_values: dict[tuple[str, str], list[Any]] = defaultdict(list)

        for table_name in ordered_tables:
            table = tables_by_name[table_name]
            if not table.columns:
                continue
            quoted_table = quote_sql_identifier(
                _safe_ident(table_name, label="table name")
            )
            cols_sql = ", ".join(
                quote_sql_identifier(_safe_ident(col.name, label="column name"))
                for col in table.columns
            )
            marks = ", ".join("?" for _ in table.columns)
            for idx in range(1, seed_rows_per_table + 1):
                row_vals: list[Any] = []
                for col in table.columns:
                    fk = fk_parents.get((table_name, col.name))
                    if fk is not None:
                        ref_table, ref_col = fk
                        if ref_table == table_name:
                            val = (
                                None
                                if col.nullable
                                else seeded_values.get((ref_table, ref_col), [idx])[0]
                            )
                        else:
                            parent_vals = seeded_values.get((ref_table, ref_col))
                            if parent_vals:
                                val = parent_vals[(idx - 1) % len(parent_vals)]
                            else:
                                val = _synthetic_column_value(
                                    table,
                                    col,
                                    idx,
                                    pii_kind=pii_map.get((table_name, col.name)),
                                    check_enums=check_enums,
                                )
                    else:
                        val = _synthetic_column_value(
                            table,
                            col,
                            idx,
                            pii_kind=pii_map.get((table_name, col.name)),
                            check_enums=check_enums,
                        )
                    row_vals.append(val)
                world.store.execute(
                    f"INSERT INTO {quoted_table} ({cols_sql}) VALUES ({marks})",
                    row_vals,
                )
                for col, val in zip(table.columns, row_vals, strict=True):
                    seeded_values[(table_name, col.name)].append(val)

        world.tools = [
            tool.to_tool_definition().model_dump(mode="json", exclude_none=True)
            for tool in inspection.tools
        ]
        world.handlers = {
            tool.name: build_handler_source(
                tool,
                match_tool_table(tool, effective_tables),
                fk_parents=fk_parents,
                pii_map=pii_map,
                check_enums=check_enums,
            )
            for tool in inspection.tools
        }
        return world
    except ContainerImageError:
        world.close()
        raise
    except sqlite3.Error as exc:
        world.close()
        raise ContainerImageError(
            "container_world_unmaterializable",
            f"failed to materialize SQLite synthetic world: {exc}",
        ) from exc
