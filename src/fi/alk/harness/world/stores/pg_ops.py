"""Shared PostgreSQL row/table helpers used by `PostgresStore` and `world_tools.Db`."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from ...source_model import is_harness_table
from . import StoreError


def _psycopg() -> Any:
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise StoreError(
            "psycopg is not installed, so a Postgres store cannot be read. Install it with "
            "`pip install 'agent-learning-kit[harness-stores]'`."
        ) from exc
    return psycopg


def catalogue_text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def column_types(
    connection: Any, table: str, schema: str = "public"
) -> dict[str, str]:
    """Return declared column types so writes use the source schema's representation.

    New managed clusters are always UTF-8, but an externally attached or older SQL_ASCII
    database can return even information-schema text as ``bytes``. Decode the catalogue
    defensively: silently missing every lookup would disable all type adaptation and turn one
    environment detail into a sequence of misleading per-column database failures.
    """
    rows = connection.execute(
        """
        SELECT column_name, data_type
          FROM information_schema.columns
         WHERE table_schema = %s AND table_name = %s
        """,
        (schema, table),
    ).fetchall()
    return {catalogue_text(row[0]): catalogue_text(row[1]) for row in rows}


def adapt_value(value: Any, data_type: str = "") -> Any:
    """Hand back a value in the form psycopg will write.

    A list in a JSON column must be wrapped, while a list in an ARRAY column must remain a list
    so psycopg emits a native Postgres array. The authored setup crosses JSON boundaries before
    it reaches a store, and some producers consequently leave a structured array as the JSON
    string ``"[]"``. PostgreSQL interprets a bound string as its own array-literal syntax, where
    square brackets mean dimensions rather than values, and rejects it. Decode only an actual
    JSON list for an ARRAY column; arbitrary strings remain arbitrary strings and PostgreSQL can
    enforce the declared element type.

    Scenario setup may likewise represent a boolean as ``0``/``1`` even though PostgreSQL
    deliberately does not implicitly cast a bound smallint to boolean. Normalize only the
    finite, unambiguous boolean vocabulary; using ``bool(value)`` here would silently turn values
    such as ``2`` or ``"disabled"`` into true.
    """
    normalized_type = data_type.strip().lower()
    if normalized_type == "bytea" and isinstance(value, str) and value.startswith("\\x"):
        try:
            return bytes.fromhex(value[2:])
        except ValueError:
            # Let the database diagnose invalid bytea input.
            return value
    if value is not None and normalized_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            normalized_value = value.strip().lower()
            if normalized_value in {"true", "t", "1"}:
                return True
            if normalized_value in {"false", "f", "0"}:
                return False
        raise StoreError(
            "a PostgreSQL boolean column received "
            f"{value!r}; expected true/false or the equivalent 1/0"
        )
    if value is not None and normalized_type == "array":
        if isinstance(value, list):
            return value
        if isinstance(value, tuple):
            return list(value)
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError as exc:
                raise StoreError(
                    "a PostgreSQL array column received malformed JSON array text "
                    f"{value!r}"
                ) from exc
            if not isinstance(decoded, list):  # pragma: no cover - guarded by '['
                raise StoreError(
                    f"a PostgreSQL array column received {value!r}; expected a JSON list"
                )
            return decoded
    if value is not None and normalized_type in ("json", "jsonb"):
        from psycopg.types.json import Jsonb

        return Jsonb(value)
    return value


def advance_sequences(
    connection: Any, collection: str, columns: Sequence[str]
) -> None:
    """Move each sequence behind a column the record gave a value for past the table's highest value, so the
    next record that takes its key from the sequence never draws one already stored. Never moves one back."""
    column_list = list(columns)
    if not column_list:
        return
    sql = _psycopg().sql
    table = sql.Identifier(collection).as_string(connection)
    for column, sequence in connection.execute(
        "SELECT name, pg_get_serial_sequence(%s, name) FROM unnest(%s::text[]) AS name",
        (table, column_list),
    ).fetchall():
        if sequence is None:
            continue
        connection.execute(
            sql.SQL(
                "SELECT setval(%s::regclass, "
                "GREATEST(MAX({}), COALESCE(pg_sequence_last_value(%s::regclass), 1))) FROM {}"
            ).format(sql.Identifier(column), sql.Identifier(collection)),
            (sequence, sequence),
        )


def insert_record(
    connection: Any, collection: str, record: Mapping[str, Any]
) -> dict[str, Any]:
    """Insert one record and hand back exactly what Postgres stored via ``RETURNING *``."""
    columns = list(record)
    sql = _psycopg().sql
    if columns:
        statement = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING *").format(
            sql.Identifier(collection),
            sql.SQL(", ").join(sql.Identifier(column) for column in columns),
            sql.SQL(", ").join(sql.SQL("%s") for _ in columns),
        )
        types = column_types(connection, collection)
        cursor = connection.execute(
            statement,
            tuple(adapt_value(record[column], types.get(column, "")) for column in columns),
        )
    else:
        statement = sql.SQL("INSERT INTO {} DEFAULT VALUES RETURNING *").format(
            sql.Identifier(collection)
        )
        cursor = connection.execute(statement)
    stored = cursor.fetchone()
    if stored is None:
        raise StoreError(
            f"INSERT INTO {collection!r} ... RETURNING * came back with no row; a rule "
            "or a BEFORE INSERT trigger the agent's own migrations declared can turn an "
            "insert into a no-op, and put() cannot report a record that was never "
            "written."
        )
    out = [description[0] for description in cursor.description or []]
    if columns:
        advance_sequences(connection, collection, columns)
    return dict(zip(out, stored, strict=True))


def public_collections(
    connection: Any, *, exclude_harness: bool = True
) -> list[str]:
    """Return sorted ``public`` table names, decoding bytes and optionally excluding harness tables."""
    rows = connection.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
    ).fetchall()
    names = [catalogue_text(row[0]) for row in rows]
    if exclude_harness:
        names = [name for name in names if not is_harness_table(name)]
    return names
