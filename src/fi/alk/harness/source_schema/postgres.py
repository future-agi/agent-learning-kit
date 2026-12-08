"""PostgreSQL catalogue inspection for the canonical source model."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from ..source_model import (
    CheckConstraint,
    ForeignKey,
    LogicalType,
    SourceColumn,
    SourceModel,
    SourceTable,
    UnsupportedSourceConstruct,
)

_CHECKS_SQL = """
SELECT cls.relname AS table_name,
       con.conname AS constraint_name,
       pg_catalog.pg_get_constraintdef(con.oid, true) AS expression
  FROM pg_catalog.pg_constraint con
  JOIN pg_catalog.pg_class cls ON cls.oid OPERATOR(pg_catalog.=) con.conrelid
  JOIN pg_catalog.pg_namespace namespace
    ON namespace.oid OPERATOR(pg_catalog.=) cls.relnamespace
 WHERE namespace.nspname OPERATOR(pg_catalog.=) %s::pg_catalog.name
   AND con.contype OPERATOR(pg_catalog.=) 'c'::pg_catalog."char"
 ORDER BY cls.relname, con.conname
"""

_COLUMNS_SQL = """
SELECT cls.relname AS table_name,
       attr.attname AS column_name,
       attr.attnum AS ordinal_position,
       pg_catalog.format_type(attr.atttypid, attr.atttypmod) AS native_type,
       NOT attr.attnotnull AS nullable,
       defaults.adbin IS NOT NULL AS has_default,
       pg_catalog.pg_get_expr(defaults.adbin, defaults.adrelid) AS default_expression,
       attr.attgenerated OPERATOR(pg_catalog.<>) ''::pg_catalog."char" AS generated,
       attr.attidentity OPERATOR(pg_catalog.<>) ''::pg_catalog."char" AS identity,
       typ.typtype AS type_kind,
       typ.typname AS udt_name,
       element.typname AS element_udt_name
  FROM pg_catalog.pg_attribute attr
  JOIN pg_catalog.pg_class cls ON cls.oid OPERATOR(pg_catalog.=) attr.attrelid
  JOIN pg_catalog.pg_namespace namespace
    ON namespace.oid OPERATOR(pg_catalog.=) cls.relnamespace
  JOIN pg_catalog.pg_type typ ON typ.oid OPERATOR(pg_catalog.=) attr.atttypid
  LEFT JOIN pg_catalog.pg_type element ON element.oid OPERATOR(pg_catalog.=) typ.typelem
  LEFT JOIN pg_catalog.pg_attrdef defaults
    ON defaults.adrelid OPERATOR(pg_catalog.=) attr.attrelid
   AND defaults.adnum OPERATOR(pg_catalog.=) attr.attnum
 WHERE namespace.nspname OPERATOR(pg_catalog.=) %s::pg_catalog.name
   AND (
         cls.relkind OPERATOR(pg_catalog.=) 'r'::pg_catalog."char"
      OR cls.relkind OPERATOR(pg_catalog.=) 'p'::pg_catalog."char"
   )
   AND attr.attnum OPERATOR(pg_catalog.>) 0::pg_catalog.int2
   AND NOT attr.attisdropped
 ORDER BY cls.relname, attr.attnum
"""

_ENUMS_SQL = """
SELECT typ.typname AS enum_name, enum.enumlabel AS enum_value
  FROM pg_catalog.pg_type typ
  JOIN pg_catalog.pg_namespace namespace
    ON namespace.oid OPERATOR(pg_catalog.=) typ.typnamespace
  JOIN pg_catalog.pg_enum enum ON enum.enumtypid OPERATOR(pg_catalog.=) typ.oid
 WHERE namespace.nspname OPERATOR(pg_catalog.=) %s::pg_catalog.name
 ORDER BY typ.typname, enum.enumsortorder
"""

_INDEXES_SQL = """
SELECT cls.relname AS table_name,
       index_cls.relname AS index_name,
       index.indisprimary AS is_primary,
       index.indisunique AS is_unique,
       index.indexprs IS NOT NULL AS has_expressions,
       index.indpred IS NOT NULL AS is_partial,
       key.ordinality AS key_position,
       attr.attname AS column_name
  FROM pg_catalog.pg_index index
  JOIN pg_catalog.pg_class cls ON cls.oid OPERATOR(pg_catalog.=) index.indrelid
  JOIN pg_catalog.pg_namespace namespace
    ON namespace.oid OPERATOR(pg_catalog.=) cls.relnamespace
  JOIN pg_catalog.pg_class index_cls
    ON index_cls.oid OPERATOR(pg_catalog.=) index.indexrelid
  LEFT JOIN LATERAL pg_catalog.unnest(index.indkey::pg_catalog.int2[])
       WITH ORDINALITY AS key(attnum, ordinality)
    ON key.ordinality OPERATOR(pg_catalog.<=) index.indnkeyatts::pg_catalog.int8
  LEFT JOIN pg_catalog.pg_attribute attr
    ON attr.attrelid OPERATOR(pg_catalog.=) cls.oid
   AND attr.attnum OPERATOR(pg_catalog.=) key.attnum
 WHERE namespace.nspname OPERATOR(pg_catalog.=) %s::pg_catalog.name
   AND index.indisunique
 ORDER BY cls.relname, index_cls.relname, key.ordinality
"""

_FOREIGN_KEYS_SQL = """
SELECT source.relname AS table_name,
       con.oid AS constraint_id,
       con.conname AS constraint_name,
       key.ordinality AS key_position,
       source_attr.attname AS column_name,
       target.relname AS referenced_table,
       target_attr.attname AS referenced_column,
       con.confupdtype AS on_update_code,
       con.confdeltype AS on_delete_code,
       con.condeferrable AS deferrable
  FROM pg_catalog.pg_constraint con
  JOIN pg_catalog.pg_class source ON source.oid OPERATOR(pg_catalog.=) con.conrelid
  JOIN pg_catalog.pg_namespace namespace
    ON namespace.oid OPERATOR(pg_catalog.=) source.relnamespace
  JOIN pg_catalog.pg_class target ON target.oid OPERATOR(pg_catalog.=) con.confrelid
  JOIN LATERAL ROWS FROM (
       pg_catalog.unnest(con.conkey),
       pg_catalog.unnest(con.confkey)
  ) WITH ORDINALITY AS key(source_attnum, target_attnum, ordinality) ON TRUE
  JOIN pg_catalog.pg_attribute source_attr
    ON source_attr.attrelid OPERATOR(pg_catalog.=) source.oid
   AND source_attr.attnum OPERATOR(pg_catalog.=) key.source_attnum
  JOIN pg_catalog.pg_attribute target_attr
    ON target_attr.attrelid OPERATOR(pg_catalog.=) target.oid
   AND target_attr.attnum OPERATOR(pg_catalog.=) key.target_attnum
 WHERE namespace.nspname OPERATOR(pg_catalog.=) %s::pg_catalog.name
   AND con.contype OPERATOR(pg_catalog.=) 'f'::pg_catalog."char"
 ORDER BY source.relname, con.oid, key.ordinality
"""

_ACTION = {
    "a": "NO ACTION",
    "r": "RESTRICT",
    "c": "CASCADE",
    "n": "SET NULL",
    "d": "SET DEFAULT",
}

_STRING_TYPES = {
    "bpchar",
    "char",
    "citext",
    "name",
    "text",
    "varchar",
}
_INTEGER_TYPES = {"int2", "int4", "int8", "oid"}
_NUMBER_TYPES = {"decimal", "float4", "float8", "money", "numeric"}
# World IR deliberately models an absolute timestamp, not a time-of-day.  PostgreSQL's
# ``time``/``timetz`` types therefore remain explicit unsupported constructs until a portable
# time-only logical type exists.  Likewise, BINARY is byte-oriented and must not claim bit strings.
_TIMESTAMP_TYPES = {"timestamp", "timestamptz"}


def _execute_rows(
    connection: Any, statement: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    cursor = connection.execute(statement, tuple(params))
    columns = [
        str(item.name if hasattr(item, "name") else item[0])
        for item in (cursor.description or ())
    ]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _logical_scalar(udt_name: str) -> LogicalType | None:
    normalized = udt_name.lower()
    if normalized == "bool":
        return LogicalType.BOOLEAN
    if normalized in _INTEGER_TYPES:
        return LogicalType.INTEGER
    if normalized in _NUMBER_TYPES:
        return LogicalType.NUMBER
    if normalized in _STRING_TYPES:
        return LogicalType.STRING
    if normalized == "uuid":
        return LogicalType.UUID
    if normalized in _TIMESTAMP_TYPES:
        return LogicalType.TIMESTAMP
    if normalized == "date":
        return LogicalType.DATE
    if normalized in {"json", "jsonb"}:
        return LogicalType.JSON
    if normalized == "bytea":
        return LogicalType.BINARY
    return None


def _enum_values(connection: Any, schema: str) -> dict[str, tuple[str, ...]]:
    values: dict[str, list[str]] = defaultdict(list)
    for row in _execute_rows(connection, _ENUMS_SQL, (schema,)):
        values[str(row["enum_name"])].append(str(row["enum_value"]))
    return {name: tuple(items) for name, items in values.items()}


def _columns(
    connection: Any,
    schema: str,
    enums: dict[str, tuple[str, ...]],
    unsupported: list[UnsupportedSourceConstruct],
) -> dict[str, tuple[SourceColumn, ...]]:
    tables: dict[str, list[SourceColumn]] = defaultdict(list)
    for row in _execute_rows(connection, _COLUMNS_SQL, (schema,)):
        table = str(row["table_name"])
        column = str(row["column_name"])
        udt_name = str(row["udt_name"])
        type_kind = str(row["type_kind"])
        element_name = str(row["element_udt_name"] or "")
        enum_values: tuple[str, ...] = ()
        element_type: LogicalType | None = None
        if element_name:
            logical_type = LogicalType.ARRAY
            element_type = _logical_scalar(element_name)
            if element_type is None:
                if element_name in enums:
                    element_type = LogicalType.ENUM
                else:
                    element_type = LogicalType.STRING
                    unsupported.append(
                        UnsupportedSourceConstruct(
                            code="postgres_array_element_type_unsupported",
                            component="schema",
                            location=f"{table}.{column}",
                        )
                    )
        elif type_kind == "e":
            logical_type = LogicalType.ENUM
            enum_values = enums.get(udt_name, ())
        else:
            scalar = _logical_scalar(udt_name)
            if scalar is None:
                logical_type = LogicalType.STRING
                unsupported.append(
                    UnsupportedSourceConstruct(
                        code="postgres_native_type_unsupported",
                        component="schema",
                        location=f"{table}.{column}",
                    )
                )
            else:
                logical_type = scalar
        generated = bool(row["generated"])
        default = None if generated else row["default_expression"]
        tables[table].append(
            SourceColumn(
                name=column,
                logical_type=logical_type,
                native_type=str(row["native_type"]),
                nullable=bool(row["nullable"]),
                has_default=default is not None,
                default_expression=str(default) if default is not None else None,
                generated=generated,
                identity=bool(row.get("identity", False)),
                enum_values=enum_values,
                element_type=element_type,
            )
        )
    return {name: tuple(columns) for name, columns in tables.items()}


def _indexes(
    connection: Any,
    schema: str,
    unsupported: list[UnsupportedSourceConstruct],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[tuple[str, ...], ...]]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in _execute_rows(connection, _INDEXES_SQL, (schema,)):
        grouped[(str(row["table_name"]), str(row["index_name"]))].append(row)
    primary: dict[str, tuple[str, ...]] = {}
    unique: dict[str, set[tuple[str, ...]]] = defaultdict(set)
    for (table, name), rows in sorted(grouped.items()):
        first = rows[0]
        ordered = sorted(rows, key=lambda item: int(item["key_position"] or 0))
        if (
            bool(first["has_expressions"])
            or bool(first["is_partial"])
            or any(row["column_name"] is None for row in ordered)
        ):
            unsupported.append(
                UnsupportedSourceConstruct(
                    code="postgres_unique_index_not_column_only",
                    component="schema",
                    location=f"{table}.{name}",
                )
            )
            continue
        key = tuple(str(row["column_name"]) for row in ordered)
        if bool(first["is_primary"]):
            primary[table] = key
        elif key:
            unique[table].add(key)
    return primary, {table: tuple(sorted(keys)) for table, keys in unique.items()}


def _foreign_keys(connection: Any, schema: str) -> dict[str, tuple[ForeignKey, ...]]:
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for row in _execute_rows(connection, _FOREIGN_KEYS_SQL, (schema,)):
        grouped[(str(row["table_name"]), int(row["constraint_id"]))].append(row)
    tables: dict[str, list[ForeignKey]] = defaultdict(list)
    for (table, _identifier), rows in sorted(grouped.items()):
        ordered = sorted(rows, key=lambda item: int(item["key_position"]))
        first = ordered[0]
        tables[table].append(
            ForeignKey(
                columns=tuple(str(row["column_name"]) for row in ordered),
                referenced_table=str(first["referenced_table"]),
                referenced_columns=tuple(
                    str(row["referenced_column"]) for row in ordered
                ),
                on_update=_ACTION.get(str(first["on_update_code"])),
                on_delete=_ACTION.get(str(first["on_delete_code"])),
                deferrable=bool(first["deferrable"]),
            )
        )
    return {table: tuple(keys) for table, keys in tables.items()}


def _check_constraints(
    connection: Any, schema: str
) -> dict[str, tuple[CheckConstraint, ...]]:
    checks: dict[str, list[CheckConstraint]] = defaultdict(list)
    for row in _execute_rows(connection, _CHECKS_SQL, (schema,)):
        checks[str(row["table_name"])].append(
            CheckConstraint(
                name=str(row["constraint_name"]),
                expression=str(row["expression"]),
            )
        )
    return {
        table: tuple(sorted(items, key=lambda item: item.name))
        for table, items in checks.items()
    }


def _quote_schema_identifier(schema: str) -> str:
    if not schema or "\x00" in schema or schema.lower().startswith("pg_"):
        raise ValueError("postgres_schema_invalid")
    return '"' + schema.replace('"', '""') + '"'


@contextmanager
def _schema_visible_search_path(connection: Any, schema: str) -> Iterator[None]:
    """Expose ``schema`` only for catalog deparsing, then roll back ``SET LOCAL``.

    PostgreSQL's ``format_type``, ``pg_get_expr``, and ``pg_get_constraintdef`` omit the
    ``schema.`` prefix when ``schema`` is on ``search_path``. Every query executed inside
    this block qualifies its catalog tables, functions, and operators with ``pg_catalog``
    and casts bound operands so nothing in ``schema`` can shadow a catalog call.
    """
    quoted = _quote_schema_identifier(schema)
    info = getattr(connection, "info", None)
    was_idle = getattr(info, "transaction_status", None) == 0
    with connection.transaction(force_rollback=True):
        if was_idle:
            connection.execute("SET LOCAL TRANSACTION READ ONLY")
        connection.execute(f"SET LOCAL search_path = pg_catalog, {quoted}, pg_temp")
        yield


def _inspect_catalogue_tables(
    connection: Any,
    schema: str,
) -> tuple[tuple[SourceTable, ...], tuple[UnsupportedSourceConstruct, ...]]:
    unsupported: list[UnsupportedSourceConstruct] = []
    enums = _enum_values(connection, schema)
    columns = _columns(connection, schema, enums, unsupported)
    primary, unique = _indexes(connection, schema, unsupported)
    foreign = _foreign_keys(connection, schema)
    checks = _check_constraints(connection, schema)
    tables = tuple(
        SourceTable(
            name=table,
            columns=table_columns,
            primary_key=primary.get(table, ()),
            unique_keys=unique.get(table, ()),
            foreign_keys=foreign.get(table, ()),
            check_constraints=checks.get(table, ()),
        )
        for table, table_columns in sorted(columns.items())
    )
    return tables, tuple(unsupported)


def inspect_postgres(
    connection: Any,
    *,
    source_digest: str,
    schema: str = "public",
    configuration_names: tuple[str, ...] = (),
    engine_version: str | None = None,
    include_schema_in_search_path: bool = False,
) -> SourceModel:
    """Inspect live PostgreSQL catalogues with bound schema parameters.

    When ``include_schema_in_search_path`` is true, the catalog queries run inside a
    rolled-back transaction whose ``SET LOCAL search_path`` includes ``schema`` so
    PostgreSQL deparses schema-local types, sequences, and check constraints without a
    ``schema.`` prefix (matching models recorded before ``search_path`` pinning).
    """

    if include_schema_in_search_path:
        with _schema_visible_search_path(connection, schema):
            tables, unsupported = _inspect_catalogue_tables(connection, schema)
    else:
        tables, unsupported = _inspect_catalogue_tables(connection, schema)
    return SourceModel.create(
        source_digest=source_digest,
        engine="postgres",
        engine_version=engine_version,
        tables=tables,
        configuration_names=configuration_names,
        unsupported=unsupported,
    )


__all__ = ["inspect_postgres"]
