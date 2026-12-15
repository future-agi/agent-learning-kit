"""Tests for compiling and seeding tables with self-referencing foreign keys."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from fi.alk.harness.compile.postgres import PostgresCompileError, compile_postgres
from fi.alk.harness.compile.sqlite import (
    SQLiteCompileError,
    apply_sqlite,
    compile_sqlite,
)
from fi.alk.harness.source_model import (
    ForeignKey,
    LogicalType,
    SourceColumn,
    SourceModel,
    SourceTable,
)
from fi.alk.harness.world_ir import WorldIR, WorldRow, WorldTable, WorldValue

SOURCE_DIGEST = "sha256:" + "e" * 64


def _column(
    name: str,
    logical_type: LogicalType,
    native_type: str,
    *,
    nullable: bool = False,
) -> SourceColumn:
    return SourceColumn(
        name=name,
        logical_type=logical_type,
        native_type=native_type,
        nullable=nullable,
        has_default=False,
    )


def _employees_source(engine: str) -> SourceModel:
    int_type = "INTEGER" if engine == "sqlite" else "bigint"
    str_type = "TEXT" if engine == "sqlite" else "text"
    return SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine=engine,
        tables=(
            SourceTable(
                name="employees",
                columns=(
                    _column("id", LogicalType.INTEGER, int_type),
                    _column("name", LogicalType.STRING, str_type),
                    _column("manager_id", LogicalType.INTEGER, int_type, nullable=True),
                ),
                primary_key=("id",),
                foreign_keys=(
                    ForeignKey(
                        columns=("manager_id",),
                        referenced_table="employees",
                        referenced_columns=("id",),
                    ),
                ),
            ),
        ),
    )


def _hierarchy_world(source: SourceModel) -> WorldIR:
    # Canonical identity order places child ("a-ic") before parent ("c-ceo").
    return WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="employees",
                rows=(
                    WorldRow(
                        identity="a-ic",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 3),
                            "name": WorldValue.present(LogicalType.STRING, "IC"),
                            "manager_id": WorldValue.present(LogicalType.INTEGER, 2),
                        },
                    ),
                    WorldRow(
                        identity="b-vp",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 2),
                            "name": WorldValue.present(LogicalType.STRING, "VP"),
                            "manager_id": WorldValue.present(LogicalType.INTEGER, 1),
                        },
                    ),
                    WorldRow(
                        identity="c-ceo",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "name": WorldValue.present(LogicalType.STRING, "CEO"),
                            "manager_id": WorldValue.null(LogicalType.INTEGER),
                        },
                    ),
                ),
            ),
        ),
    )


def test_sqlite_compile_and_apply_orders_self_referencing_hierarchy(tmp_path: Path) -> None:
    source = _employees_source("sqlite")
    world = _hierarchy_world(source)

    compiled = compile_sqlite(source, world)
    assert [op.row_identity for op in compiled.operations] == ["c-ceo", "b-vp", "a-ic"]

    db_path = tmp_path / "org.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """
            CREATE TABLE employees (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                manager_id INTEGER REFERENCES employees(id)
            )
            """
        )
        apply_sqlite(conn, compiled)
        rows = conn.execute(
            "SELECT id, name, manager_id FROM employees ORDER BY id"
        ).fetchall()
    assert rows == [(1, "CEO", None), (2, "VP", 1), (3, "IC", 2)]


def test_postgres_compile_orders_self_referencing_hierarchy() -> None:
    source = _employees_source("postgres")
    world = _hierarchy_world(source)

    compiled = compile_postgres(source, world)
    assert [op.row_identity for op in compiled.operations] == ["c-ceo", "b-vp", "a-ic"]


def test_self_referencing_row_cycle_still_raises_seed_order_invalid() -> None:
    for engine, compile_fn, err_cls in (
        ("sqlite", compile_sqlite, SQLiteCompileError),
        ("postgres", compile_postgres, PostgresCompileError),
    ):
        source = _employees_source(engine)
        cyclic = WorldIR.create(
            source_model_fingerprint=source.fingerprint,
            tables=(
                WorldTable(
                    source_name="employees",
                    rows=(
                        WorldRow(
                            identity="emp-a",
                            values={
                                "id": WorldValue.present(LogicalType.INTEGER, 1),
                                "name": WorldValue.present(LogicalType.STRING, "A"),
                                "manager_id": WorldValue.present(LogicalType.INTEGER, 2),
                            },
                        ),
                        WorldRow(
                            identity="emp-b",
                            values={
                                "id": WorldValue.present(LogicalType.INTEGER, 2),
                                "name": WorldValue.present(LogicalType.STRING, "B"),
                                "manager_id": WorldValue.present(LogicalType.INTEGER, 1),
                            },
                        ),
                    ),
                ),
            ),
        )
        with pytest.raises(err_cls, match="seed_order_invalid") as exc:
            compile_fn(source, cyclic)
        assert exc.value.code == "seed_order_invalid"


def test_self_referencing_table_with_parent_and_child_tables_orders_correctly() -> None:
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="orgs",
                columns=(_column("id", LogicalType.INTEGER, "bigint"),),
                primary_key=("id",),
            ),
            SourceTable(
                name="employees",
                columns=(
                    _column("id", LogicalType.INTEGER, "bigint"),
                    _column("org_id", LogicalType.INTEGER, "bigint"),
                    _column("manager_id", LogicalType.INTEGER, "bigint", nullable=True),
                ),
                primary_key=("id",),
                foreign_keys=(
                    ForeignKey(
                        columns=("org_id",),
                        referenced_table="orgs",
                        referenced_columns=("id",),
                    ),
                    ForeignKey(
                        columns=("manager_id",),
                        referenced_table="employees",
                        referenced_columns=("id",),
                    ),
                ),
            ),
            SourceTable(
                name="tasks",
                columns=(
                    _column("id", LogicalType.INTEGER, "bigint"),
                    _column("owner_id", LogicalType.INTEGER, "bigint"),
                ),
                primary_key=("id",),
                foreign_keys=(
                    ForeignKey(
                        columns=("owner_id",),
                        referenced_table="employees",
                        referenced_columns=("id",),
                    ),
                ),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="employees",
                rows=(
                    WorldRow(
                        identity="a-ic",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 2),
                            "org_id": WorldValue.present(LogicalType.INTEGER, 10),
                            "manager_id": WorldValue.present(LogicalType.INTEGER, 1),
                        },
                    ),
                    WorldRow(
                        identity="b-ceo",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "org_id": WorldValue.present(LogicalType.INTEGER, 10),
                            "manager_id": WorldValue.null(LogicalType.INTEGER),
                        },
                    ),
                ),
            ),
            WorldTable(
                source_name="orgs",
                rows=(
                    WorldRow(
                        identity="org-10",
                        values={"id": WorldValue.present(LogicalType.INTEGER, 10)},
                    ),
                ),
            ),
            WorldTable(
                source_name="tasks",
                rows=(
                    WorldRow(
                        identity="task-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 100),
                            "owner_id": WorldValue.present(LogicalType.INTEGER, 2),
                        },
                    ),
                ),
            ),
        ),
    )

    compiled = compile_postgres(source, world)
    assert [(op.table, op.row_identity) for op in compiled.operations] == [
        ("orgs", "org-10"),
        ("employees", "b-ceo"),
        ("employees", "a-ic"),
        ("tasks", "task-1"),
    ]
