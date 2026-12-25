from __future__ import annotations

import base64
import sqlite3

import pytest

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


def _column(
    name: str,
    logical_type: LogicalType,
    native_type: str,
    *,
    nullable: bool = False,
    default: str | None = None,
) -> SourceColumn:
    return SourceColumn(
        name=name,
        logical_type=logical_type,
        native_type=native_type,
        nullable=nullable,
        has_default=default is not None,
        default_expression=default,
    )


def _fixture() -> tuple[SourceModel, WorldIR]:
    parent = SourceTable(
        name="parent",
        columns=(
            _column("id", LogicalType.INTEGER, "INTEGER"),
            _column("enabled", LogicalType.BOOLEAN, "BOOLEAN"),
            _column("payload", LogicalType.JSON, "JSON"),
            _column("created", LogicalType.STRING, "TEXT", default="'source-default'"),
        ),
        primary_key=("id",),
    )
    child = SourceTable(
        name="child",
        columns=(
            _column("id", LogicalType.INTEGER, "INTEGER"),
            _column("parent_id", LogicalType.INTEGER, "INTEGER"),
        ),
        primary_key=("id",),
        foreign_keys=(
            ForeignKey(
                columns=("parent_id",),
                referenced_table="parent",
                referenced_columns=("id",),
            ),
        ),
    )
    source = SourceModel.create(
        source_digest="sha256:" + "a" * 64, engine="sqlite", tables=(child, parent)
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="child",
                rows=(
                    WorldRow(
                        identity="child-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 2),
                            "parent_id": WorldValue.present(LogicalType.INTEGER, 1),
                        },
                    ),
                ),
            ),
            WorldTable(
                source_name="parent",
                rows=(
                    WorldRow(
                        identity="parent-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "enabled": WorldValue.present(LogicalType.BOOLEAN, True),
                            "payload": WorldValue.present(
                                LogicalType.JSON, {"b": 2, "a": 1}
                            ),
                            "created": WorldValue.absent(),
                        },
                    ),
                ),
            ),
        ),
    )
    return source, world


def test_sqlite_compiler_is_deterministic_and_applies_bound_values() -> None:
    source, world = _fixture()
    first = compile_sqlite(source, world)
    assert first == compile_sqlite(source, world)
    assert [item.table for item in first.operations] == ["parent", "child"]
    assert first.operations[0].params == (1, 1, '{"a":1,"b":2}')
    assert first.decisions[0].code == "source_default_applied"

    database = sqlite3.connect(":memory:")
    database.executescript(
        "PRAGMA foreign_keys=ON; CREATE TABLE parent (id INTEGER PRIMARY KEY, enabled BOOLEAN NOT NULL, payload JSON NOT NULL, created TEXT NOT NULL DEFAULT 'source-default'); CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL REFERENCES parent(id));"
    )
    apply_sqlite(database, first)
    assert database.execute(
        "SELECT id, enabled, payload, created FROM parent"
    ).fetchone() == (1, 1, '{"a":1,"b":2}', "source-default")
    assert database.execute("SELECT id, parent_id FROM child").fetchone() == (2, 1)


def test_generic_pipeline_selects_sqlite_compiler(tmp_path) -> None:
    from fi.alk.harness.generic_pipeline import GenericHarnessPipeline
    from fi.alk.harness.repair_controller import RepairAction

    source, world = _fixture()
    result = GenericHarnessPipeline(tmp_path).evaluate(source, world)
    assert result.decision.action is RepairAction.CERTIFY
    assert result.compiled.compiler_version == "futureagi.sqlite-compiler.v1"


@pytest.mark.parametrize(
    ("logical_type", "native_type", "authored", "stored"),
    [
        (LogicalType.BOOLEAN, "BOOLEAN", True, 1),
        (LogicalType.INTEGER, "INTEGER", -(2**63) + 1, -(2**63) + 1),
        (LogicalType.NUMBER, "REAL", 1.25, 1.25),
        (LogicalType.STRING, "TEXT", "snowman ☃", "snowman ☃"),
        (
            LogicalType.UUID,
            "TEXT",
            "12345678-1234-5678-1234-567812345678",
            "12345678-1234-5678-1234-567812345678",
        ),
        (
            LogicalType.TIMESTAMP,
            "TEXT",
            "2026-09-14T12:34:56+05:30",
            "2026-09-14T12:34:56+05:30",
        ),
        (LogicalType.DATE, "TEXT", "2026-09-14", "2026-09-14"),
        (LogicalType.ENUM, "TEXT", "active", "active"),
        (LogicalType.ARRAY, "JSON", [[1, 2], [3, 4]], "[[1,2],[3,4]]"),
        (
            LogicalType.JSON,
            "JSON",
            {"nested": {"b": 2, "a": [True, None]}},
            '{"nested":{"a":[true,null],"b":2}}',
        ),
        (
            LogicalType.BINARY,
            "BLOB",
            base64.b64encode(b"binary\x00value").decode("ascii"),
            b"binary\x00value",
        ),
    ],
)
def test_generated_logical_type_matrix_round_trips_through_real_sqlite(
    logical_type: LogicalType,
    native_type: str,
    authored: object,
    stored: object,
) -> None:
    column = SourceColumn(
        name="value",
        logical_type=logical_type,
        native_type=native_type,
        nullable=False,
        has_default=False,
        enum_values=("active", "disabled") if logical_type is LogicalType.ENUM else (),
        element_type=LogicalType.INTEGER if logical_type is LogicalType.ARRAY else None,
    )
    source = SourceModel.create(
        source_digest="sha256:" + "b" * 64,
        engine="sqlite",
        tables=(
            SourceTable(
                name="generated matrix",
                columns=(
                    _column("id", LogicalType.INTEGER, "INTEGER"),
                    column,
                ),
                primary_key=("id",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="generated matrix",
                rows=(
                    WorldRow(
                        identity="row-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "value": WorldValue.present(logical_type, authored),
                        },
                    ),
                ),
            ),
        ),
    )

    compiled = compile_sqlite(source, world)
    assert compiled == compile_sqlite(source, world)
    database = sqlite3.connect(":memory:")
    database.execute(
        f'CREATE TABLE "generated matrix" (id INTEGER PRIMARY KEY, value {native_type})'
    )
    apply_sqlite(database, compiled)
    assert database.execute(
        'SELECT value FROM "generated matrix" WHERE id = 1'
    ).fetchone() == (stored,)


def test_absent_null_and_present_remain_distinct_in_real_sqlite() -> None:
    source = SourceModel.create(
        source_digest="sha256:" + "c" * 64,
        engine="sqlite",
        tables=(
            SourceTable(
                name="states",
                columns=(
                    _column("id", LogicalType.INTEGER, "INTEGER"),
                    _column(
                        "value",
                        LogicalType.STRING,
                        "TEXT",
                        nullable=True,
                        default="'from-source'",
                    ),
                ),
                primary_key=("id",),
            ),
        ),
    )
    rows = (
        WorldRow(
            identity="absent",
            values={
                "id": WorldValue.present(LogicalType.INTEGER, 1),
                "value": WorldValue.absent(),
            },
        ),
        WorldRow(
            identity="null",
            values={
                "id": WorldValue.present(LogicalType.INTEGER, 2),
                "value": WorldValue.null(LogicalType.STRING),
            },
        ),
        WorldRow(
            identity="present",
            values={
                "id": WorldValue.present(LogicalType.INTEGER, 3),
                "value": WorldValue.present(LogicalType.STRING, "explicit"),
            },
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(WorldTable(source_name="states", rows=rows),),
    )
    database = sqlite3.connect(":memory:")
    database.execute(
        "CREATE TABLE states (id INTEGER PRIMARY KEY, value TEXT DEFAULT 'from-source')"
    )
    apply_sqlite(database, compile_sqlite(source, world))
    assert database.execute("SELECT id, value FROM states ORDER BY id").fetchall() == [
        (1, "from-source"),
        (2, None),
        (3, "explicit"),
    ]


def test_foreign_key_cycles_fail_with_a_stable_diagnostic() -> None:
    def table(name: str, target: str) -> SourceTable:
        return SourceTable(
            name=name,
            columns=(
                _column("id", LogicalType.INTEGER, "INTEGER"),
                _column("other_id", LogicalType.INTEGER, "INTEGER"),
            ),
            primary_key=("id",),
            foreign_keys=(
                ForeignKey(
                    columns=("other_id",),
                    referenced_table=target,
                    referenced_columns=("id",),
                ),
            ),
        )

    source = SourceModel.create(
        source_digest="sha256:" + "d" * 64,
        engine="sqlite",
        tables=(table("a", "b"), table("b", "a")),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=tuple(
            WorldTable(
                source_name=name,
                rows=(
                    WorldRow(
                        identity=f"{name}-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "other_id": WorldValue.present(LogicalType.INTEGER, 1),
                        },
                    ),
                ),
            )
            for name in ("a", "b")
        ),
    )

    with pytest.raises(SQLiteCompileError, match="seed_order_invalid") as error:
        compile_sqlite(source, world)
    assert error.value.code == "seed_order_invalid"


def _integer_row(identity: str, **values: int | None) -> WorldRow:
    return WorldRow(
        identity=identity,
        values={
            name: (
                WorldValue.null(LogicalType.INTEGER)
                if value is None
                else WorldValue.present(LogicalType.INTEGER, value)
            )
            for name, value in values.items()
        },
    )


def _id_key(column: str, table: str) -> ForeignKey:
    return ForeignKey(
        columns=(column,), referenced_table=table, referenced_columns=("id",)
    )


def _tree(*rows: WorldRow) -> tuple[SourceModel, WorldIR]:
    node = SourceTable(
        name="node",
        columns=(
            _column("id", LogicalType.INTEGER, "INTEGER"),
            _column("parent_id", LogicalType.INTEGER, "INTEGER", nullable=True),
        ),
        primary_key=("id",),
        foreign_keys=(_id_key("parent_id", "node"),),
    )
    source = SourceModel.create(
        source_digest="sha256:" + "e" * 64, engine="sqlite", tables=(node,)
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(WorldTable(source_name="node", rows=rows),),
    )
    return source, world


def test_self_referencing_rows_are_inserted_parent_first() -> None:
    # Identities sort each child before its parent.
    source, world = _tree(
        _integer_row("a-leaf", id=3, parent_id=2),
        _integer_row("b-child", id=2, parent_id=1),
        _integer_row("c-root", id=1, parent_id=None),
    )

    compiled = compile_sqlite(source, world)

    assert [operation.params for operation in compiled.operations] == [
        (1, None),
        (2, 1),
        (3, 2),
    ]
    database = sqlite3.connect(":memory:")
    database.execute(
        "CREATE TABLE node (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES node(id))"
    )
    apply_sqlite(database, compiled)
    assert database.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert database.execute("PRAGMA foreign_key_check").fetchall() == []
    assert database.execute(
        "SELECT id, parent_id FROM node ORDER BY id"
    ).fetchall() == [(1, None), (2, 1), (3, 2)]


def test_a_row_that_references_itself_is_not_a_cycle() -> None:
    source, world = _tree(_integer_row("root", id=1, parent_id=1))

    compiled = compile_sqlite(source, world)

    database = sqlite3.connect(":memory:")
    database.execute(
        "CREATE TABLE node (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES node(id))"
    )
    apply_sqlite(database, compiled)
    assert database.execute("SELECT id, parent_id FROM node").fetchall() == [(1, 1)]


def _staff_source() -> SourceModel:
    teams = SourceTable(
        name="teams",
        columns=(_column("id", LogicalType.INTEGER, "INTEGER"),),
        primary_key=("id",),
    )
    employees = SourceTable(
        name="employees",
        columns=(
            _column("id", LogicalType.INTEGER, "INTEGER"),
            _column("team_id", LogicalType.INTEGER, "INTEGER"),
            _column("manager_id", LogicalType.INTEGER, "INTEGER", nullable=True),
            _column("mentor_id", LogicalType.INTEGER, "INTEGER", nullable=True),
        ),
        primary_key=("id",),
        foreign_keys=(
            _id_key("manager_id", "employees"),
            _id_key("mentor_id", "employees"),
            _id_key("team_id", "teams"),
        ),
    )
    return SourceModel.create(
        source_digest="sha256:" + "f" * 64,
        engine="sqlite",
        tables=(employees, teams),
    )


def test_rows_ordered_by_every_self_key_after_their_other_tables() -> None:
    source = _staff_source()
    # Ordering by only one of the two self keys puts a row before a row it references.
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="employees",
                rows=(
                    _integer_row("a", id=3, team_id=1, manager_id=1, mentor_id=2),
                    _integer_row("b", id=2, team_id=1, manager_id=1, mentor_id=None),
                    _integer_row("c", id=1, team_id=1, manager_id=None, mentor_id=None),
                ),
            ),
            WorldTable(source_name="teams", rows=(_integer_row("team", id=1),)),
        ),
    )

    compiled = compile_sqlite(source, world)

    assert [
        (operation.table, operation.params[0]) for operation in compiled.operations
    ] == [("teams", 1), ("employees", 1), ("employees", 2), ("employees", 3)]
    database = sqlite3.connect(":memory:")
    database.executescript(
        "CREATE TABLE teams (id INTEGER PRIMARY KEY); CREATE TABLE employees (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL REFERENCES teams(id), manager_id INTEGER REFERENCES employees(id), mentor_id INTEGER REFERENCES employees(id));"
    )
    apply_sqlite(database, compiled)
    assert database.execute("PRAGMA foreign_key_check").fetchall() == []
    assert database.execute("SELECT count(*) FROM employees").fetchone() == (3,)


def test_self_referencing_row_cycles_fail_with_a_stable_diagnostic() -> None:
    # A row below the cycle cannot be placed either, but it is not in the cycle.
    source, world = _tree(
        _integer_row("below", id=4, parent_id=1),
        _integer_row("first", id=1, parent_id=2),
        _integer_row("root", id=3, parent_id=None),
        _integer_row("second", id=2, parent_id=1),
    )

    with pytest.raises(SQLiteCompileError, match="seed_order_invalid") as error:
        compile_sqlite(source, world)
    assert error.value.code == "seed_order_invalid"
    assert error.value.message == (
        "rows of node reference each other in a cycle: first, second"
    )


def test_a_row_between_two_row_cycles_is_not_named_as_in_a_cycle() -> None:
    source = _staff_source()
    # "bridge" follows one cycle by manager and leads to the other by mentor.
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="employees",
                rows=(
                    _integer_row("a1", id=1, team_id=1, manager_id=2, mentor_id=None),
                    _integer_row("a2", id=2, team_id=1, manager_id=1, mentor_id=None),
                    _integer_row("b1", id=4, team_id=1, manager_id=5, mentor_id=3),
                    _integer_row("b2", id=5, team_id=1, manager_id=4, mentor_id=None),
                    _integer_row(
                        "below", id=6, team_id=1, manager_id=4, mentor_id=None
                    ),
                    _integer_row(
                        "bridge", id=3, team_id=1, manager_id=1, mentor_id=None
                    ),
                    _integer_row(
                        "root", id=7, team_id=1, manager_id=None, mentor_id=None
                    ),
                ),
            ),
            WorldTable(source_name="teams", rows=(_integer_row("team", id=1),)),
        ),
    )

    with pytest.raises(SQLiteCompileError, match="seed_order_invalid") as error:
        compile_sqlite(source, world)
    assert error.value.message == (
        "rows of employees reference each other in a cycle: a1, a2, b1, b2"
    )


def test_sqlite_store_preserves_json_booleans_and_keeps_boolean_columns_native() -> None:
    from fi.alk.harness.world.stores.sqlite import SqliteStore
    from fi.alk.harness.world_import.sqlite import json_value

    store = SqliteStore(
        ":memory:",
        json_columns=[("settings", "extra")],
    )
    try:
        store.execute(
            'CREATE TABLE "settings" (id TEXT PRIMARY KEY, payload JSONB, extra TEXT, enabled BOOLEAN)'
        )
        store.add(
            "settings",
            {"id": "s1", "payload": True, "extra": False, "enabled": True},
        )
        rows = store.records("settings")
        assert len(rows) == 1
        row = rows[0]
        assert row["payload"] == "true"
        assert row["extra"] == "false"
        assert row["enabled"] == 1
        assert json_value(row["payload"]) is True
        assert json_value(row["extra"]) is False

        store.amend(
            "settings",
            "s1",
            {"payload": False, "extra": True, "enabled": False},
            by="id",
        )
        updated = store.records("settings")[0]
        assert json_value(updated["payload"]) is False
        assert json_value(updated["extra"]) is True
        assert updated["enabled"] == 0

        snap = store.freeze()
        store.remove("settings", "s1", by="id")
        store.restore(snap)
        restored = store.records("settings")[0]
        assert json_value(restored["payload"]) is False
        assert json_value(restored["extra"]) is True
        assert restored["enabled"] == 0
    finally:
        store.close()
