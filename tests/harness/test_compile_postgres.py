from __future__ import annotations

import os
from base64 import b64encode

import pytest

from fi.alk.harness.compile.postgres import (
    PostgresCompileError,
    PostgresCompileResult,
    PostgresSequenceReset,
    apply_postgres,
    compile_postgres,
)
from fi.alk.harness.source_model import (
    ForeignKey,
    LogicalType,
    SourceColumn,
    SourceModel,
    SourceTable,
)
from fi.alk.harness.world_ir import WorldIR, WorldRow, WorldTable, WorldValue

SOURCE_DIGEST = "sha256:" + ("e" * 64)


def _column(
    name: str,
    logical_type: LogicalType,
    native_type: str,
    *,
    nullable: bool = False,
    default: str | None = None,
    generated: bool = False,
    identity: bool = False,
    element_type: LogicalType | None = None,
    enum_values: tuple[str, ...] = (),
) -> SourceColumn:
    return SourceColumn(
        name=name,
        logical_type=logical_type,
        native_type=native_type,
        nullable=nullable,
        has_default=default is not None,
        default_expression=default,
        generated=generated,
        identity=identity,
        element_type=element_type,
        enum_values=enum_values,
    )


def _source() -> SourceModel:
    riders = SourceTable(
        name="riders",
        columns=(
            _column("id", LogicalType.INTEGER, "bigint"),
            _column(
                "accessibility_needs",
                LogicalType.ARRAY,
                "text[]",
                element_type=LogicalType.STRING,
            ),
            _column("metadata", LogicalType.JSON, "jsonb", nullable=True),
            _column(
                "created_at", LogicalType.TIMESTAMP, "timestamptz", default="now()"
            ),
            _column("label", LogicalType.STRING, "text", generated=True),
        ),
        primary_key=("id",),
    )
    rides = SourceTable(
        name="rides",
        columns=(
            _column("id", LogicalType.INTEGER, "bigint"),
            _column("rider_id", LogicalType.INTEGER, "bigint"),
        ),
        primary_key=("id",),
        foreign_keys=(
            ForeignKey(
                columns=("rider_id",),
                referenced_table="riders",
                referenced_columns=("id",),
            ),
        ),
    )
    return SourceModel.create(
        source_digest=SOURCE_DIGEST, engine="postgres", tables=(rides, riders)
    )


def _world(source: SourceModel) -> WorldIR:
    return WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="rides",
                rows=(
                    WorldRow(
                        identity="ride-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 5),
                            "rider_id": WorldValue.present(LogicalType.INTEGER, 1),
                        },
                    ),
                ),
            ),
            WorldTable(
                source_name="riders",
                rows=(
                    WorldRow(
                        identity="rider-1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "accessibility_needs": WorldValue.present(
                                LogicalType.ARRAY, ["wheelchair"]
                            ),
                            "metadata": WorldValue.present(
                                LogicalType.JSON, {"tier": "gold"}
                            ),
                            "created_at": WorldValue.absent(),
                            "label": WorldValue.absent(),
                        },
                    ),
                ),
            ),
        ),
    )


def test_compile_uses_bound_native_values_and_source_defaults() -> None:
    source = _source()
    compiled = compile_postgres(source, _world(source))

    assert [operation.table for operation in compiled.operations] == ["riders", "rides"]
    rider = compiled.operations[0]
    assert rider.columns == ("id", "accessibility_needs", "metadata")
    assert rider.params == (1, ["wheelchair"], '{"tier":"gold"}')
    assert "created_at" not in rider.statement
    assert "label" not in rider.statement
    assert "wheelchair" not in rider.statement
    assert rider.statement.count("%s") == 3
    assert [(decision.code, decision.column) for decision in compiled.decisions] == [
        ("source_default_applied", "created_at"),
        ("generated_column_omitted", "label"),
    ]


def test_compile_is_deterministic() -> None:
    source = _source()
    world = _world(source)

    assert compile_postgres(source, world) == compile_postgres(source, world)


def test_compile_quotes_source_identifiers() -> None:
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name='odd"table',
                columns=(_column('odd"column', LogicalType.STRING, "text"),),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name='odd"table',
                rows=(
                    WorldRow(
                        identity="row-1",
                        values={
                            'odd"column': WorldValue.present(LogicalType.STRING, "safe")
                        },
                    ),
                ),
            ),
        ),
    )

    operation = compile_postgres(source, world, schema='custom"schema').operations[0]
    assert operation.statement == (
        'INSERT INTO "custom""schema"."odd""table" ("odd""column") VALUES (%s)'
    )
    assert operation.params == ("safe",)


def test_compile_can_reconcile_rows_installed_by_source_seed() -> None:
    source = _source()

    compiled = compile_postgres(source, _world(source), reconcile_existing=True)

    rider, ride = compiled.operations
    assert rider.statement.endswith(
        'ON CONFLICT ("id") DO UPDATE SET '
        '"accessibility_needs" = EXCLUDED."accessibility_needs", '
        '"metadata" = EXCLUDED."metadata"'
    )
    assert ride.statement.endswith(
        'ON CONFLICT ("id") DO UPDATE SET "rider_id" = EXCLUDED."rider_id"'
    )
    assert [decision.code for decision in compiled.decisions].count(
        "existing_primary_key_reconciled"
    ) == 2


def test_reconcile_is_not_added_when_authored_row_omits_primary_key() -> None:
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="riders",
                columns=(
                    _column(
                        "id",
                        LogicalType.INTEGER,
                        "bigint",
                        default="nextval('riders_id_seq')",
                    ),
                    _column(
                        "accessibility_needs",
                        LogicalType.ARRAY,
                        "text[]",
                        element_type=LogicalType.STRING,
                    ),
                ),
                primary_key=("id",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="riders",
                rows=(
                    WorldRow(
                        identity="generated-rider",
                        values={
                            "accessibility_needs": WorldValue.present(
                                LogicalType.ARRAY, []
                            )
                        },
                    ),
                ),
            ),
        ),
    )

    operation = compile_postgres(source, world, reconcile_existing=True).operations[0]

    assert "ON CONFLICT" not in operation.statement


def test_compile_reconciles_serial_sequence_after_explicit_seed_ids() -> None:
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="tickets",
                columns=(
                    _column(
                        "ticket_id",
                        LogicalType.INTEGER,
                        "integer",
                        default="nextval('tickets_ticket_id_seq'::regclass)",
                    ),
                    _column("title", LogicalType.STRING, "text"),
                ),
                primary_key=("ticket_id",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="tickets",
                rows=(
                    WorldRow(
                        identity="ticket-10",
                        values={
                            "ticket_id": WorldValue.present(LogicalType.INTEGER, 10),
                            "title": WorldValue.present(LogicalType.STRING, "Seeded"),
                        },
                    ),
                ),
            ),
        ),
    )

    compiled = compile_postgres(source, world, reconcile_existing=True)

    assert [reset.model_dump() for reset in compiled.sequence_resets] == [
        {"schema_name": "public", "table": "tickets", "column": "ticket_id"}
    ]


def test_compile_reconciles_identity_sequence_after_explicit_seed_ids() -> None:
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="Tickets",
                columns=(
                    _column(
                        "TicketId",
                        LogicalType.INTEGER,
                        "bigint",
                        identity=True,
                    ),
                ),
                primary_key=("TicketId",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="Tickets",
                rows=(
                    WorldRow(
                        identity="ticket-10",
                        values={
                            "TicketId": WorldValue.present(LogicalType.INTEGER, 10)
                        },
                    ),
                ),
            ),
        ),
    )

    compiled = compile_postgres(source, world, reconcile_existing=True)

    assert [reset.model_dump() for reset in compiled.sequence_resets] == [
        {"schema_name": "public", "table": "Tickets", "column": "TicketId"}
    ]


def test_sequence_reset_preserves_quoted_table_name() -> None:
    compiled = PostgresCompileResult(
        source_schema_hash=SOURCE_DIGEST,
        world_ir_hash=SOURCE_DIGEST,
        operations=(),
        sequence_resets=(
            PostgresSequenceReset(
                schema_name="MixedSchema", table="Tickets", column="TicketId"
            ),
        ),
        decisions=(),
    )
    executed: list[tuple[str, tuple[object, ...] | None]] = []

    class Transaction:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    class Connection:
        def transaction(self):
            return Transaction()

        def execute(self, statement, params=None):
            executed.append((statement, params))

    apply_postgres(Connection(), compiled)

    assert executed[0][1] == ('"MixedSchema"."Tickets"', "TicketId")


def test_serial_sequence_advances_past_seeded_ids_in_real_postgres() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="tickets",
                columns=(
                    _column(
                        "ticket_id",
                        LogicalType.INTEGER,
                        "integer",
                        default="nextval('compiler_sequence.tickets_ticket_id_seq'::regclass)",
                    ),
                    _column("title", LogicalType.STRING, "text"),
                ),
                primary_key=("ticket_id",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="tickets",
                rows=(
                    WorldRow(
                        identity="ticket-10",
                        values={
                            "ticket_id": WorldValue.present(LogicalType.INTEGER, 10),
                            "title": WorldValue.present(LogicalType.STRING, "Seeded"),
                        },
                    ),
                ),
            ),
        ),
    )
    compiled = compile_postgres(source, world, schema="compiler_sequence")

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS compiler_sequence CASCADE")
        connection.execute("CREATE SCHEMA compiler_sequence")
        connection.execute(
            "CREATE TABLE compiler_sequence.tickets ("
            "ticket_id serial PRIMARY KEY, title text NOT NULL)"
        )
        apply_postgres(connection, compiled)
        generated_id = connection.execute(
            "INSERT INTO compiler_sequence.tickets (title) VALUES ('Generated') "
            "RETURNING ticket_id"
        ).fetchone()[0]

    assert generated_id == 11


def test_identity_sequence_advances_for_quoted_names_in_real_postgres() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="Tickets",
                columns=(
                    _column(
                        "TicketId",
                        LogicalType.INTEGER,
                        "bigint",
                        identity=True,
                    ),
                    _column("Title", LogicalType.STRING, "text"),
                ),
                primary_key=("TicketId",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="Tickets",
                rows=(
                    WorldRow(
                        identity="ticket-10",
                        values={
                            "TicketId": WorldValue.present(LogicalType.INTEGER, 10),
                            "Title": WorldValue.present(LogicalType.STRING, "Seeded"),
                        },
                    ),
                ),
            ),
        ),
    )
    compiled = compile_postgres(source, world, schema="MixedSchema")

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute('DROP SCHEMA IF EXISTS "MixedSchema" CASCADE')
        connection.execute('CREATE SCHEMA "MixedSchema"')
        connection.execute(
            'CREATE TABLE "MixedSchema"."Tickets" ('
            '"TicketId" bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, '
            '"Title" text NOT NULL)'
        )
        apply_postgres(connection, compiled)
        generated_id = connection.execute(
            'INSERT INTO "MixedSchema"."Tickets" ("Title") VALUES (\'Generated\') '
            'RETURNING "TicketId"'
        ).fetchone()[0]

    assert generated_id == 11


def test_compiled_operations_apply_to_real_postgres() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    source = _source()
    compiled = compile_postgres(source, _world(source), schema="compiler_test")
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS compiler_test CASCADE")
        connection.execute("CREATE SCHEMA compiler_test")
        connection.execute(
            """
            CREATE TABLE compiler_test.riders (
                id bigint PRIMARY KEY,
                accessibility_needs text[] NOT NULL,
                metadata jsonb,
                created_at timestamptz NOT NULL DEFAULT now(),
                label text GENERATED ALWAYS AS (id::text) STORED
            );
            CREATE TABLE compiler_test.rides (
                id bigint PRIMARY KEY,
                rider_id bigint NOT NULL REFERENCES compiler_test.riders(id)
            );
            """
        )
        apply_postgres(connection, compiled)
        rider = connection.execute(
            "SELECT id, accessibility_needs, metadata, created_at IS NOT NULL, label "
            "FROM compiler_test.riders"
        ).fetchone()
        ride = connection.execute(
            "SELECT id, rider_id FROM compiler_test.rides"
        ).fetchone()

    assert rider == (1, ["wheelchair"], {"tier": "gold"}, True, "1")
    assert ride == (5, 1)


def test_all_logical_types_round_trip_through_real_postgres() -> None:
    """Exercise every portable World IR scalar plus nested arrays on the real backend."""

    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    columns = (
        _column("id", LogicalType.INTEGER, "bigint"),
        _column("flag", LogicalType.BOOLEAN, "boolean"),
        _column("ratio", LogicalType.NUMBER, "double precision"),
        _column("label", LogicalType.STRING, "text"),
        _column("uid", LogicalType.UUID, "uuid"),
        _column("seen_at", LogicalType.TIMESTAMP, "timestamptz"),
        _column("day", LogicalType.DATE, "date"),
        _column(
            "status",
            LogicalType.ENUM,
            "compiler_matrix.status_enum",
            enum_values=("active", "disabled"),
        ),
        _column(
            "matrix",
            LogicalType.ARRAY,
            "integer[]",
            element_type=LogicalType.INTEGER,
        ),
        _column("payload", LogicalType.JSON, "jsonb"),
        _column("payload_null", LogicalType.JSON, "jsonb"),
        _column("raw", LogicalType.BINARY, "bytea"),
        _column("optional", LogicalType.STRING, "text", nullable=True),
        _column(
            "defaulted",
            LogicalType.STRING,
            "text",
            default="'source-default'::text",
        ),
        _column("generated", LogicalType.STRING, "text", generated=True),
    )
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(SourceTable(name="type_matrix", columns=columns, primary_key=("id",)),),
    )
    binary = b"\x00portable-world\xff"
    values = {
        "id": WorldValue.present(LogicalType.INTEGER, 7),
        "flag": WorldValue.present(LogicalType.BOOLEAN, True),
        "ratio": WorldValue.present(LogicalType.NUMBER, 1.25),
        "label": WorldValue.present(LogicalType.STRING, "hello 世界 🌍"),
        "uid": WorldValue.present(
            LogicalType.UUID, "12345678-1234-5678-1234-567812345678"
        ),
        "seen_at": WorldValue.present(
            LogicalType.TIMESTAMP, "2026-09-14T10:30:00+00:00"
        ),
        "day": WorldValue.present(LogicalType.DATE, "2026-09-14"),
        "status": WorldValue.present(LogicalType.ENUM, "active"),
        "matrix": WorldValue.present(LogicalType.ARRAY, [[1, 2], [3, 4]]),
        "payload": WorldValue.present(LogicalType.JSON, {"nested": [True, None, "é"]}),
        "payload_null": WorldValue.present(LogicalType.JSON, None),
        "raw": WorldValue.present(
            LogicalType.BINARY, b64encode(binary).decode("ascii")
        ),
        "optional": WorldValue.null(LogicalType.STRING),
        "defaulted": WorldValue.absent(),
        "generated": WorldValue.absent(),
    }
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="type_matrix",
                rows=(WorldRow(identity="matrix-1", values=values),),
            ),
        ),
    )
    compiled = compile_postgres(source, world, schema="compiler_matrix")
    assert compiled == compile_postgres(source, world, schema="compiler_matrix")

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS compiler_matrix CASCADE")
        connection.execute("CREATE SCHEMA compiler_matrix")
        connection.execute(
            """
            CREATE TYPE compiler_matrix.status_enum AS ENUM ('active', 'disabled');
            CREATE TABLE compiler_matrix.type_matrix (
                id bigint PRIMARY KEY,
                flag boolean NOT NULL,
                ratio double precision NOT NULL,
                label text NOT NULL,
                uid uuid NOT NULL,
                seen_at timestamptz NOT NULL,
                day date NOT NULL,
                status compiler_matrix.status_enum NOT NULL,
                matrix integer[] NOT NULL,
                payload jsonb NOT NULL,
                payload_null jsonb NOT NULL,
                raw bytea NOT NULL,
                optional text,
                defaulted text NOT NULL DEFAULT 'source-default',
                generated text GENERATED ALWAYS AS (id::text) STORED
            )
            """
        )
        apply_postgres(connection, compiled)
        row = connection.execute(
            """
            SELECT id, flag, ratio, label, uid::text, seen_at::text, day::text,
                   status::text, matrix, payload, payload_null IS NULL,
                   jsonb_typeof(payload_null), raw, optional, defaulted, generated
            FROM compiler_matrix.type_matrix
            """
        ).fetchone()
        connection.execute("DROP SCHEMA compiler_matrix CASCADE")

    assert row == (
        7,
        True,
        1.25,
        "hello 世界 🌍",
        "12345678-1234-5678-1234-567812345678",
        "2026-09-14 10:30:00+00",
        "2026-09-14",
        "active",
        [[1, 2], [3, 4]],
        {"nested": [True, None, "é"]},
        False,
        "null",
        binary,
        None,
        "source-default",
        "7",
    )


def _either_or_source() -> SourceModel:
    """A table whose CHECK wants exactly one of two nullable columns set."""
    return SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="results",
                columns=(
                    _column("id", LogicalType.INTEGER, "bigint"),
                    _column("call_id", LogicalType.INTEGER, "bigint", nullable=True),
                    _column("trace_id", LogicalType.STRING, "text", nullable=True),
                    _column("note", LogicalType.STRING, "text", default="'kept'::text"),
                    _column("label", LogicalType.STRING, "text", nullable=True),
                ),
                primary_key=("id",),
            ),
        ),
    )


def _either_or_world(source: SourceModel, rows: dict[int, dict]) -> WorldIR:
    return WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="results",
                rows=tuple(
                    WorldRow(
                        identity=f"result-{key}",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, key),
                            **values,
                        },
                    )
                    for key, values in rows.items()
                ),
            ),
        ),
    )


def test_reconcile_clears_a_nullable_column_the_row_names_with_no_value() -> None:
    source = _either_or_source()
    trace = WorldValue.present(LogicalType.STRING, "t-1")
    # Row 1 names call_id with no value, as a NULL cell of a SQLite world imports; row 2 does not name it.
    world = _either_or_world(
        source,
        {
            1: {"trace_id": trace, "call_id": WorldValue.absent()},
            2: {"trace_id": trace},
        },
    )
    insert = 'INSERT INTO "public"."results" ("id", "trace_id") VALUES (%s, %s)'
    update = ' ON CONFLICT ("id") DO UPDATE SET "trace_id" = EXCLUDED."trace_id"'

    named, unnamed = compile_postgres(source, world, reconcile_existing=True).operations

    # The insert lists what the row gives, as before; the column with a default is left alone.
    assert named.columns == unnamed.columns == ("id", "trace_id")
    assert named.statement == insert + update + ', "call_id" = NULL'
    # A column the row does not name keeps the value of the row already there.
    assert unnamed.statement == insert + update
    assert [
        operation.statement for operation in compile_postgres(source, world).operations
    ] == [insert, insert]


def test_a_null_cell_of_a_sqlite_world_is_cleared_on_reconcile() -> None:
    import sqlite3

    from fi.alk.harness.world_import.sqlite import import_sqlite_world

    source = _either_or_source()
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE results (id, call_id, trace_id, note, label)")
        connection.execute("INSERT INTO results VALUES (1, NULL, 't-1', 'n', 'l')")
        world = import_sqlite_world(connection, source, validate=False).world

    operation = compile_postgres(source, world, reconcile_existing=True).operations[0]

    assert operation.statement.endswith('"call_id" = NULL')


def test_a_column_a_sqlite_world_table_lacks_is_cleared_on_reconcile() -> None:
    """Pins a known limit: the import gives a column the SQLite table lacks the same shape as
    a NULL cell, so reconcile clears it. Telling them apart needs the World IR to record the
    columns a world authored; change this test with that."""
    import sqlite3

    from fi.alk.harness.world_import.sqlite import import_sqlite_world

    source = _either_or_source()
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE results (id, call_id, trace_id, note)")
        connection.execute("INSERT INTO results VALUES (1, 7, NULL, 'n')")
        world = import_sqlite_world(connection, source, validate=False).world

    operation = compile_postgres(source, world, reconcile_existing=True).operations[0]

    assert operation.statement.endswith('"trace_id" = NULL, "label" = NULL')


def test_reconciled_row_satisfies_a_cross_column_check_in_real_postgres() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    from fi.alk.harness.compile.postgres import PostgresApplyError
    from fi.alk.harness.diagnostic_adapters.postgres import diagnose_postgres_error
    from fi.alk.harness.job import HarnessStage

    source = _either_or_source()
    trace = WorldValue.present(LogicalType.STRING, "t-1")
    empty = WorldValue.absent()
    # Row 1 is already there with call_id set; row 2 is new; row 3 is there and stays a call row;
    # no world row names label, which the rows already there hold.
    world = _either_or_world(
        source,
        {
            1: {"trace_id": trace, "call_id": empty},
            2: {"trace_id": trace, "call_id": empty},
            3: {
                "call_id": WorldValue.present(LogicalType.INTEGER, 9),
                "trace_id": empty,
            },
        },
    )
    neither = _either_or_world(source, {4: {}})
    schema = "compiler_either_or"

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        connection.execute(f"CREATE SCHEMA {schema}")
        try:
            connection.execute(
                f"CREATE TABLE {schema}.results (id bigint PRIMARY KEY, call_id bigint, "
                "trace_id text, note text NOT NULL DEFAULT 'kept', label text, "
                "CHECK ((call_id IS NULL) <> (trace_id IS NULL)))"
            )
            connection.execute(
                f"INSERT INTO {schema}.results (id, call_id, note, label) "
                "VALUES (1, 7, 'source', 'agent'), (3, 8, 'source', 'agent')"
            )
            apply_postgres(
                connection,
                compile_postgres(source, world, schema=schema, reconcile_existing=True),
            )
            rows = connection.execute(
                f"SELECT id, call_id, trace_id, note, label FROM {schema}.results ORDER BY id"
            ).fetchall()
            with pytest.raises(PostgresApplyError) as raised:
                apply_postgres(
                    connection,
                    compile_postgres(
                        source, neither, schema=schema, reconcile_existing=True
                    ),
                )
        finally:
            connection.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

    # The row already there ends as the world wrote it; a column with a source default keeps its
    # value, and so does a nullable column the world rows do not name (label).
    assert rows == [
        (1, None, "t-1", "source", "agent"),
        (2, None, "t-1", "kept", None),
        (3, 9, None, "source", "agent"),
    ]
    # A row the CHECK really refuses is named: its table, the constraint and the world row.
    diagnostic = diagnose_postgres_error(
        raised.value, stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    assert diagnostic.code == "constraint_value_invalid"
    assert diagnostic.location.table == "results"
    assert diagnostic.location.constraint == "results_check"
    assert diagnostic.redacted_message.endswith("(world row result-4)")


def test_plain_schema_reconciles_as_before_in_real_postgres() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(
            SourceTable(
                name="tickets",
                columns=(
                    _column("id", LogicalType.INTEGER, "bigint"),
                    _column("title", LogicalType.STRING, "text"),
                    _column(
                        "state", LogicalType.STRING, "text", default="'open'::text"
                    ),
                ),
                primary_key=("id",),
            ),
        ),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(
            WorldTable(
                source_name="tickets",
                rows=tuple(
                    WorldRow(
                        identity=f"ticket-{key}",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, key),
                            "title": WorldValue.present(LogicalType.STRING, title),
                        },
                    )
                    for key, title in ((1, "Renamed"), (2, "New"))
                ),
            ),
        ),
    )
    schema = "compiler_plain"
    compiled = compile_postgres(source, world, schema=schema, reconcile_existing=True)

    assert [operation.statement for operation in compiled.operations] == [
        (
            f'INSERT INTO "{schema}"."tickets" ("id", "title") VALUES (%s, %s) '
            'ON CONFLICT ("id") DO UPDATE SET "title" = EXCLUDED."title"'
        )
    ] * 2
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        connection.execute(f"CREATE SCHEMA {schema}")
        try:
            connection.execute(
                f"CREATE TABLE {schema}.tickets (id bigint PRIMARY KEY, "
                "title text NOT NULL, state text NOT NULL DEFAULT 'open')"
            )
            connection.execute(
                f"INSERT INTO {schema}.tickets VALUES (1, 'Old', 'closed')"
            )
            apply_postgres(connection, compiled)
            rows = connection.execute(
                f"SELECT id, title, state FROM {schema}.tickets ORDER BY id"
            ).fetchall()
        finally:
            connection.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

    assert rows == [(1, "Renamed", "closed"), (2, "New", "open")]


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
            _column("id", LogicalType.INTEGER, "bigint"),
            _column("parent_id", LogicalType.INTEGER, "bigint", nullable=True),
        ),
        primary_key=("id",),
        foreign_keys=(_id_key("parent_id", "node"),),
    )
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST, engine="postgres", tables=(node,)
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=(WorldTable(source_name="node", rows=rows),),
    )
    return source, world


def _staff() -> tuple[SourceModel, WorldIR]:
    teams = SourceTable(
        name="teams",
        columns=(_column("id", LogicalType.INTEGER, "bigint"),),
        primary_key=("id",),
    )
    employees = SourceTable(
        name="employees",
        columns=(
            _column("id", LogicalType.INTEGER, "bigint"),
            _column("team_id", LogicalType.INTEGER, "bigint"),
            _column("manager_id", LogicalType.INTEGER, "bigint", nullable=True),
            _column("mentor_id", LogicalType.INTEGER, "bigint", nullable=True),
        ),
        primary_key=("id",),
        foreign_keys=(
            _id_key("manager_id", "employees"),
            _id_key("mentor_id", "employees"),
            _id_key("team_id", "teams"),
        ),
    )
    source = SourceModel.create(
        source_digest=SOURCE_DIGEST, engine="postgres", tables=(employees, teams)
    )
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
    return source, world


def _leaf_first_tree() -> tuple[SourceModel, WorldIR]:
    # Identities sort each child before its parent.
    return _tree(
        _integer_row("a-leaf", id=3, parent_id=2),
        _integer_row("b-child", id=2, parent_id=1),
        _integer_row("c-root", id=1, parent_id=None),
    )


def test_self_referencing_rows_are_inserted_parent_first() -> None:
    source, world = _leaf_first_tree()

    compiled = compile_postgres(source, world)

    assert [operation.params for operation in compiled.operations] == [
        (1, None),
        (2, 1),
        (3, 2),
    ]


def test_rows_ordered_by_every_self_key_after_their_other_tables() -> None:
    source, world = _staff()

    compiled = compile_postgres(source, world)

    assert [
        (operation.table, operation.params[0]) for operation in compiled.operations
    ] == [("teams", 1), ("employees", 1), ("employees", 2), ("employees", 3)]


def _self_pointing_tree() -> tuple[SourceModel, WorldIR]:
    # The root's parent is itself, and its child is authored first.
    return _tree(
        _integer_row("loop-child", id=5, parent_id=4),
        _integer_row("loop-root", id=4, parent_id=4),
    )


def test_a_row_that_references_itself_is_not_a_cycle() -> None:
    source, world = _self_pointing_tree()

    compiled = compile_postgres(source, world)

    assert [operation.params for operation in compiled.operations] == [
        (4, 4),
        (5, 4),
    ]


def test_self_referencing_row_cycles_fail_with_a_stable_diagnostic() -> None:
    # A row below the cycle cannot be placed either, but it is not in the cycle.
    source, world = _tree(
        _integer_row("below", id=4, parent_id=1),
        _integer_row("first", id=1, parent_id=2),
        _integer_row("root", id=3, parent_id=None),
        _integer_row("second", id=2, parent_id=1),
    )

    with pytest.raises(PostgresCompileError, match="seed_order_invalid") as error:
        compile_postgres(source, world)
    assert error.value.code == "seed_order_invalid"
    assert error.value.message == (
        "rows of node reference each other in a cycle: first, second"
    )


def test_a_row_between_two_row_cycles_is_not_named_as_in_a_cycle() -> None:
    source, _ = _staff()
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

    with pytest.raises(PostgresCompileError, match="seed_order_invalid") as error:
        compile_postgres(source, world)
    assert error.value.message == (
        "rows of employees reference each other in a cycle: a1, a2, b1, b2"
    )


def test_table_cycles_still_fail_with_a_stable_diagnostic() -> None:
    def table(name: str, target: str) -> SourceTable:
        return SourceTable(
            name=name,
            columns=(
                _column("id", LogicalType.INTEGER, "bigint"),
                _column("other_id", LogicalType.INTEGER, "bigint"),
            ),
            primary_key=("id",),
            foreign_keys=(_id_key("other_id", target),),
        )

    source = SourceModel.create(
        source_digest=SOURCE_DIGEST,
        engine="postgres",
        tables=(table("a", "b"), table("b", "a")),
    )
    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=tuple(
            WorldTable(
                source_name=name, rows=(_integer_row(f"{name}-1", id=1, other_id=1),)
            )
            for name in ("a", "b")
        ),
    )

    with pytest.raises(PostgresCompileError, match="seed_order_invalid") as error:
        compile_postgres(source, world)
    assert error.value.code == "seed_order_invalid"


def test_self_referencing_rows_apply_to_real_postgres() -> None:
    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real compiler test")
    psycopg = pytest.importorskip("psycopg")
    tree_source, tree_world = _leaf_first_tree()
    staff_source, staff_world = _staff()
    tree = compile_postgres(tree_source, tree_world, schema="compiler_self_reference")
    loop_source, loop_world = _self_pointing_tree()
    loop = compile_postgres(loop_source, loop_world, schema="compiler_self_reference")
    staff = compile_postgres(
        staff_source, staff_world, schema="compiler_self_reference"
    )

    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS compiler_self_reference CASCADE")
        connection.execute("CREATE SCHEMA compiler_self_reference")
        connection.execute(
            """
            CREATE TABLE compiler_self_reference.node (
                id bigint PRIMARY KEY,
                parent_id bigint REFERENCES compiler_self_reference.node(id)
            );
            CREATE TABLE compiler_self_reference.teams (id bigint PRIMARY KEY);
            CREATE TABLE compiler_self_reference.employees (
                id bigint PRIMARY KEY,
                team_id bigint NOT NULL REFERENCES compiler_self_reference.teams(id),
                manager_id bigint REFERENCES compiler_self_reference.employees(id),
                mentor_id bigint REFERENCES compiler_self_reference.employees(id)
            );
            """
        )
        apply_postgres(connection, tree)
        apply_postgres(connection, loop)
        apply_postgres(connection, staff)
        nodes = connection.execute(
            "SELECT id, parent_id FROM compiler_self_reference.node ORDER BY id"
        ).fetchall()
        employees = connection.execute(
            "SELECT id, manager_id, mentor_id FROM compiler_self_reference.employees "
            "ORDER BY id"
        ).fetchall()
        connection.execute("DROP SCHEMA compiler_self_reference CASCADE")

    assert nodes == [(1, None), (2, 1), (3, 2), (4, 4), (5, 4)]
    assert employees == [(1, None, None), (2, 1, None), (3, 1, 2)]


@pytest.mark.parametrize("seed_format", ["world-ir", "sqlite"])
def test_hierarchy_customer_seed_flow(tmp_path, seed_format) -> None:
    """Discover a customer's schema, seed through the runtime, then replay the seed."""
    import sqlite3
    import subprocess
    from uuid import uuid4

    from fi.alk.harness import process_runtime as runtime
    from fi.alk.harness.source_schema.postgres import inspect_postgres

    dsn = os.environ.get("ALK_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set ALK_TEST_POSTGRES_DSN to run the real seed flow")
    psycopg = pytest.importorskip("psycopg")
    params = psycopg.conninfo.conninfo_to_dict(dsn)
    if params.get("host", "localhost") not in {"localhost", "127.0.0.1"}:
        pytest.skip("the managed runtime connects to a local PostgreSQL daemon")
    database = "alk_hierarchy_" + uuid4().hex
    ddl = (
        "CREATE TABLE employees (id INTEGER PRIMARY KEY, "
        "manager_id INTEGER REFERENCES employees(id))"
    )
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(
            psycopg.sql.SQL("CREATE DATABASE {}").format(
                psycopg.sql.Identifier(database)
            )
        )
        try:
            with psycopg.connect(dsn, dbname=database) as connection:
                connection.execute(ddl)
                source = inspect_postgres(connection, source_digest=SOURCE_DIGEST)
            assert source.tables[0].foreign_keys[0].referenced_table == "employees"
            if seed_format == "world-ir":
                world = WorldIR.create(
                    source_model_fingerprint=source.fingerprint,
                    tables=(
                        WorldTable(
                            source_name="employees",
                            rows=(
                                _integer_row("a-employee", id=2, manager_id=1),
                                _integer_row("z-manager", id=1, manager_id=None),
                            ),
                        ),
                    ),
                )
                seed = tmp_path / "world-ir.json"
                seed.write_text(world.model_dump_json())
            else:
                seed = tmp_path / "world.sqlite"
                with sqlite3.connect(seed) as connection:
                    connection.execute(ddl)
                    # The child has the lower identity, so the import also lists it first.
                    connection.executemany(
                        "INSERT INTO employees VALUES (?, ?)", [(1, 2), (2, None)]
                    )
            for _ in range(2):
                runtime.apply_seed_file(
                    runtime.ManagedEngine.POSTGRES,
                    seed,
                    port=int(params.get("port", 5432)),
                    dbname=database,
                    credentials=runtime.EngineCredentials(
                        username=params.get("user", "postgres"),
                        password=params.get("password", ""),
                    ),
                    process_name="customer-postgres",
                    sync_run=subprocess.run,
                    source_digest=SOURCE_DIGEST,
                )
                with psycopg.connect(dsn, dbname=database) as connection:
                    rows = connection.execute(
                        "SELECT id, manager_id FROM employees ORDER BY id"
                    ).fetchall()
                assert rows == (
                    [(1, None), (2, 1)]
                    if seed_format == "world-ir"
                    else [(1, 2), (2, None)]
                )
        finally:
            admin.execute(
                psycopg.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                    psycopg.sql.Identifier(database)
                )
            )
