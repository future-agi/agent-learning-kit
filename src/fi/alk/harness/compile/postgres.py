"""Pure World IR to parameterized PostgreSQL insert compilation."""

from __future__ import annotations

import base64
import heapq
import json
from collections import defaultdict
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..source_model import LogicalType, SourceColumn, SourceModel, SourceTable
from ..world_ir import ValueState, WorldIR, WorldRow, WorldValue, validate_world_ir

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
            # A key to the table itself orders its rows, not the table.
            if target not in included or target == table.name:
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


def _key_values(row: WorldRow, columns: tuple[str, ...]) -> str | None:
    values = [row.values.get(column, WorldValue.absent()) for column in columns]
    if not all(value.state is ValueState.PRESENT for value in values):
        return None
    return json.dumps(
        [value.value for value in values], sort_keys=True, separators=(",", ":")
    )


def parent_first_rows(
    table: SourceTable, rows: tuple[WorldRow, ...]
) -> tuple[tuple[WorldRow, ...], tuple[str, ...]]:
    """Order rows so each row comes after the rows it references in its own table.

    Returns the ordered rows and the identities of the rows whose references form a cycle,
    which stop them being placed. Authored order is kept wherever no reference decides it.
    """

    keys = [key for key in table.foreign_keys if key.referenced_table == table.name]
    if not keys:
        return rows, ()
    parents: list[set[int]] = [set() for _ in rows]
    for key in keys:
        targets: dict[str, list[int]] = defaultdict(list)
        for index, row in enumerate(rows):
            encoded = _key_values(row, key.referenced_columns)
            if encoded is not None:
                targets[encoded].append(index)
        for index, row in enumerate(rows):
            encoded = _key_values(row, key.columns)
            if encoded is None:
                continue
            # A row may reference itself: both engines check the key after the insert.
            parents[index].update(
                target for target in targets.get(encoded, ()) if target != index
            )
    children: list[list[int]] = [[] for _ in rows]
    for index, required in enumerate(parents):
        for parent in required:
            children[parent].append(index)
    ready = [index for index, required in enumerate(parents) if not required]
    heapq.heapify(ready)
    ordered: list[int] = []
    while ready:
        index = heapq.heappop(ready)
        ordered.append(index)
        for child in children[index]:
            parents[child].discard(index)
            if not parents[child]:
                heapq.heappush(ready, child)
    placed = set(ordered)
    remaining = [index for index in range(len(rows)) if index not in placed]
    # Every left-over row still has a left-over parent, so some of them form a cycle and
    # the list is never empty while a row is left over.
    return (
        tuple(rows[index] for index in ordered),
        tuple(
            sorted(
                rows[index].identity
                for index in _rows_in_cycles(parents, children, remaining)
            )
        ),
    )


def _rows_in_cycles(
    parents: list[set[int]], children: list[list[int]], remaining: list[int]
) -> set[int]:
    """Return the left-over rows that lie on a cycle, not rows that only descend from one.

    Groups rows that reach each other (strongly connected components) without recursion.
    """

    finished: list[int] = []
    seen: set[int] = set()
    for start in remaining:
        if start in seen:
            continue
        seen.add(start)
        stack = [(start, iter(children[start]))]
        while stack:
            index, pending = stack[-1]
            for child in pending:
                if child not in seen:
                    seen.add(child)
                    stack.append((child, iter(children[child])))
                    break
            else:
                stack.pop()
                finished.append(index)
    in_cycles: set[int] = set()
    grouped: set[int] = set()
    for start in reversed(finished):
        if start in grouped:
            continue
        grouped.add(start)
        group = [start]
        frontier = [start]
        while frontier:
            index = frontier.pop()
            for parent in parents[index]:
                if parent not in grouped:
                    grouped.add(parent)
                    group.append(parent)
                    frontier.append(parent)
        if len(group) > 1:
            in_cycles.update(group)
    return in_cycles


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
        rows, cycle = parent_first_rows(source_table, world_table.rows)
        if cycle:
            raise PostgresCompileError(
                "seed_order_invalid",
                f"rows of {table_name} reference each other in a cycle: "
                + ", ".join(cycle),
            )
        for row in rows:
            columns: list[str] = []
            params: list[Any] = []
            # NULL world cells an insert stores as NULL: a reconciled row gets NULL too.
            cleared: list[str] = []
            for column in source_table.columns:
                authored = row.values.get(column.name)
                if authored is None or authored.state is ValueState.ABSENT:
                    if (
                        authored is not None
                        and column.nullable
                        and not (
                            column.has_default or column.generated or column.identity
                        )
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
    "PostgresApplyError",
    "PostgresCompileError",
    "PostgresCompileResult",
    "PostgresInsert",
    "PostgresSequenceReset",
    "apply_postgres",
    "compile_postgres",
]
