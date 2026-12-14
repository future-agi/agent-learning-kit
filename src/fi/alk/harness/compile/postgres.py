"""Pure World IR to parameterized PostgreSQL insert compilation."""

from __future__ import annotations

import base64
import json
from collections import defaultdict
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..source_model import LogicalType, SourceColumn, SourceModel, SourceTable
from ..world_ir import ValueState, WorldIR, WorldRow, validate_world_ir

POSTGRES_COMPILER_VERSION = "futureagi.postgres-compiler.v1"


class PostgresCompileError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class CompileDecision(BaseModel):
    """Value-free explanation safe to persist in a certificate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    table: str
    row_identity: str
    column: str | None = None


class PostgresInsert(BaseModel):
    """Runtime-only bound operation; params must never enter diagnostics or certificates."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    table: str
    row_identity: str
    columns: tuple[str, ...]
    statement: str
    params: tuple[Any, ...] = Field(repr=False)


class PostgresSequenceReset(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_name: str
    table: str
    column: str


class PostgresCompileResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_schema_hash: str
    world_ir_hash: str
    compiler_version: str = POSTGRES_COMPILER_VERSION
    operations: tuple[PostgresInsert, ...]
    sequence_resets: tuple[PostgresSequenceReset, ...] = ()
    decisions: tuple[CompileDecision, ...]
    warnings: tuple[str, ...] = ()


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _table_order(source: SourceModel, world: WorldIR) -> tuple[str, ...]:
    included = {table.source_name for table in world.tables if table.rows}
    dependencies: dict[str, set[str]] = {table: set() for table in included}
    dependents: dict[str, set[str]] = defaultdict(set)
    for table in source.tables:
        if table.name not in included:
            continue
        for key in table.foreign_keys:
            target = key.referenced_table
            if target == table.name or target not in included:
                continue
            dependencies[table.name].add(target)
            dependents[target].add(table.name)
    ready = sorted(table for table, required in dependencies.items() if not required)
    ordered: list[str] = []
    while ready:
        table = ready.pop(0)
        ordered.append(table)
        for dependent in sorted(dependents.get(table, ())):
            dependencies[dependent].discard(table)
            if (
                not dependencies[dependent]
                and dependent not in ordered
                and dependent not in ready
            ):
                ready.append(dependent)
                ready.sort()
    if len(ordered) != len(included):
        cycle = sorted(included - set(ordered))
        raise PostgresCompileError(
            "seed_order_invalid",
            "foreign-key cycle requires a source-supported deferred strategy: "
            + ", ".join(cycle),
        )
    return tuple(ordered)


def _row_tuple(row: WorldRow, columns: tuple[str, ...]) -> tuple[Any, ...] | None:
    values: list[Any] = []
    for column in columns:
        cell = row.values.get(column)
        if cell is None or cell.state is ValueState.ABSENT or cell.value is None:
            return None
        values.append(cell.value)
    key = tuple(values)
    try:
        hash(key)
    except TypeError:
        return None
    return key


def _ordered_rows(
    source_table: SourceTable,
    rows: tuple[WorldRow, ...],
    *,
    error_cls: type[ValueError] = PostgresCompileError,
) -> tuple[WorldRow, ...]:
    self_fks = [
        key
        for key in source_table.foreign_keys
        if key.referenced_table == source_table.name
    ]
    if not self_fks or len(rows) <= 1:
        return rows

    dependencies: dict[int, set[int]] = {idx: set() for idx in range(len(rows))}
    dependents: dict[int, set[int]] = defaultdict(set)
    for key in self_fks:
        by_target: dict[tuple[Any, ...], int] = {}
        for idx, row in enumerate(rows):
            target_key = _row_tuple(row, key.referenced_columns)
            if target_key is not None and target_key not in by_target:
                by_target[target_key] = idx
        for idx, row in enumerate(rows):
            ref_key = _row_tuple(row, key.columns)
            if ref_key is None:
                continue
            parent_idx = by_target.get(ref_key)
            if parent_idx is not None and parent_idx != idx:
                dependencies[idx].add(parent_idx)
                dependents[parent_idx].add(idx)

    ready = [idx for idx in range(len(rows)) if not dependencies[idx]]
    ordered_indices: list[int] = []
    while ready:
        idx = ready.pop(0)
        ordered_indices.append(idx)
        for child_idx in sorted(dependents.get(idx, ())):
            dependencies[child_idx].discard(idx)
            if (
                not dependencies[child_idx]
                and child_idx not in ordered_indices
                and child_idx not in ready
            ):
                ready.append(child_idx)
                ready.sort()

    if len(ordered_indices) != len(rows):
        cycle_rows = [
            rows[idx].identity for idx in range(len(rows)) if idx not in ordered_indices
        ]
        raise error_cls(
            "seed_order_invalid",
            f"self-referencing foreign-key cycle in table '{source_table.name}' "
            "requires a source-supported deferred strategy: "
            + ", ".join(cycle_rows),
        )
    return tuple(rows[idx] for idx in ordered_indices)


def _parameter(column: SourceColumn, value: Any) -> Any:
    if column.logical_type is LogicalType.JSON:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    if value is None:
        return None
    if column.logical_type is LogicalType.BINARY:
        assert isinstance(value, str)
        return base64.b64decode(value, validate=True)
    return value


def compile_postgres(
    source: SourceModel,
    world: WorldIR,
    *,
    schema: str = "public",
    reconcile_existing: bool = False,
) -> PostgresCompileResult:
    """Compile validated semantic rows into deterministic parameterized inserts.

    ``reconcile_existing`` is used when applying a complete authored world on top of a
    source-owned schema/seed.  Compose database images commonly install representative rows
    from ``docker-entrypoint-initdb.d`` before ALK applies the generated world.  Replaying a
    world must therefore update an already-present primary-key row instead of failing with a
    duplicate-key error.  The default remains strict insert semantics for ordinary callers.
    """

    if source.engine != "postgres":
        raise PostgresCompileError(
            "schema_type_mismatch",
            f"expected postgres source model, got {source.engine}",
        )
    validate_world_ir(world, source)
    source_tables = {table.name: table for table in source.tables}
    world_tables = {table.source_name: table for table in world.tables}
    operations: list[PostgresInsert] = []
    sequence_resets: set[tuple[str, str, str]] = set()
    decisions: list[CompileDecision] = []
    for table_name in _table_order(source, world):
        source_table = source_tables[table_name]
        world_table = world_tables[table_name]
        for row in _ordered_rows(
            source_table, world_table.rows, error_cls=PostgresCompileError
        ):
            columns: list[str] = []
            params: list[Any] = []
            # NULL world cells an insert stores as NULL: a reconciled row gets NULL too.
            cleared: list[str] = []
            for column in source_table.columns:
                authored = row.values.get(column.name)
                if authored is None or authored.state is ValueState.ABSENT:
                    if authored is not None and column.nullable and not (
                        column.has_default or column.generated or column.identity
                    ):
                        cleared.append(column.name)
                    if column.has_default:
                        decisions.append(
                            CompileDecision(
                                code="source_default_applied",
                                table=table_name,
                                row_identity=row.identity,
                                column=column.name,
                            )
                        )
                    elif column.generated:
                        decisions.append(
                            CompileDecision(
                                code="generated_column_omitted",
                                table=table_name,
                                row_identity=row.identity,
                                column=column.name,
                            )
                        )
                    continue
                columns.append(column.name)
                params.append(
                    None
                    if authored.state is ValueState.NULL
                    else _parameter(column, authored.value)
                )
            qualified = f"{_identifier(schema)}.{_identifier(table_name)}"
            if columns:
                names = ", ".join(_identifier(column) for column in columns)
                placeholders = ", ".join("%s" for _ in columns)
                statement = f"INSERT INTO {qualified} ({names}) VALUES ({placeholders})"
            else:
                statement = f"INSERT INTO {qualified} DEFAULT VALUES"
            if (
                reconcile_existing
                and source_table.primary_key
                and set(source_table.primary_key).issubset(columns)
            ):
                conflict_columns = ", ".join(
                    _identifier(column) for column in source_table.primary_key
                )
                mutable_columns = [
                    column
                    for column in columns
                    if column not in source_table.primary_key
                ]
                if mutable_columns or cleared:
                    assignments = ", ".join(
                        [
                            f"{_identifier(column)} = EXCLUDED.{_identifier(column)}"
                            for column in mutable_columns
                        ]
                        + [f"{_identifier(column)} = NULL" for column in cleared]
                    )
                    statement += (
                        f" ON CONFLICT ({conflict_columns}) DO UPDATE SET {assignments}"
                    )
                else:
                    statement += f" ON CONFLICT ({conflict_columns}) DO NOTHING"
                decisions.append(
                    CompileDecision(
                        code="existing_primary_key_reconciled",
                        table=table_name,
                        row_identity=row.identity,
                    )
                )
            operations.append(
                PostgresInsert(
                    table=table_name,
                    row_identity=row.identity,
                    columns=tuple(columns),
                    statement=statement,
                    params=tuple(params),
                )
            )
            for column in source_table.columns:
                authored = row.values.get(column.name)
                if (
                    authored is not None
                    and authored.state is ValueState.PRESENT
                    and (
                        column.identity
                        or (
                            column.default_expression is not None
                            and column.default_expression.lstrip()
                            .lower()
                            .startswith("nextval(")
                        )
                    )
                ):
                    sequence_resets.add((schema, table_name, column.name))
    return PostgresCompileResult(
        source_schema_hash=source.fingerprint,
        world_ir_hash=world.fingerprint,
        operations=tuple(operations),
        sequence_resets=tuple(
            PostgresSequenceReset(schema_name=schema, table=table, column=column)
            for schema, table, column in sorted(sequence_resets)
        ),
        decisions=tuple(decisions),
    )


class PostgresApplyError(Exception):
    """A compiled statement PostgreSQL refused, with the table it was writing and the driver's own error."""

    def __init__(
        self, table: str | None, error: BaseException, row_identity: str | None = None
    ) -> None:
        super().__init__(str(error))
        self.table = table
        self.error = error
        self.row_identity = row_identity


def apply_postgres(connection: Any, compiled: PostgresCompileResult) -> None:
    """Apply a compiled program atomically using driver-bound parameters."""

    with connection.transaction():
        for operation in compiled.operations:
            try:
                connection.execute(operation.statement, operation.params or None)
            except Exception as error:
                # PostgreSQL names no table for a value it cannot parse (22P02): carry the
                # table being written so the diagnosis can point the repair at it.
                raise PostgresApplyError(
                    operation.table, error, operation.row_identity
                ) from error
        for reset in compiled.sequence_resets:
            qualified = f"{_identifier(reset.schema_name)}.{_identifier(reset.table)}"
            column = _identifier(reset.column)
            connection.execute(
                "SELECT setval(pg_get_serial_sequence(%s, %s), "
                f"COALESCE(MAX({column}), 1), MAX({column}) IS NOT NULL) FROM {qualified}",
                (qualified, reset.column),
            )


__all__ = [
    "POSTGRES_COMPILER_VERSION",
    "CompileDecision",
    "PostgresCompileError",
    "PostgresApplyError",
    "PostgresCompileResult",
    "PostgresInsert",
    "PostgresSequenceReset",
    "apply_postgres",
    "compile_postgres",
]
