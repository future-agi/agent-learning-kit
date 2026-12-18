"""Import a legacy SQLite authored world into the typed World IR.

The importer is deliberately source-model driven.  SQLite affinity is not allowed to decide
PostgreSQL semantics: a JSON string becomes an array only when the discovered source column is
an array, and a JSON string becomes JSON only when the source column is JSON.
"""

from __future__ import annotations

import ast
import base64
import calendar
import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict

from ..source_model import LogicalType, SourceColumn, SourceModel, SourceTable
from ..world_ir import (
    ValueState,
    WorldIR,
    WorldRow,
    WorldTable,
    WorldValue,
    validate_world_ir,
)


class SQLiteNullPolicy(str, Enum):
    """How to interpret NULL from an artifact that cannot represent omission."""

    LEGACY_ABSENT = "legacy_absent"
    PRESERVE_NULL = "preserve_null"


class SQLiteImportDecision(BaseModel):
    """Value-free compatibility decision safe to persist."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    table: str
    row_identity: str
    column: str | None = None


class SQLiteWorldImportResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    world: WorldIR
    decisions: tuple[SQLiteImportDecision, ...] = ()


class SQLiteWorldImportError(ValueError):
    """A value-free import failure; authored values never appear in the exception."""

    def __init__(
        self,
        code: str,
        *,
        table: str,
        column: str | None = None,
        row_identity: str | None = None,
        logical_type: LogicalType | None = None,
        sqlite_type: str | None = None,
    ) -> None:
        self.code = code
        self.table = table
        self.column = column
        self.row_identity = row_identity
        self.logical_type = logical_type
        self.sqlite_type = sqlite_type
        location = ".".join(
            item for item in (table, row_identity, column) if item is not None
        )
        super().__init__(f"{code}: {location}")


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sqlite_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    )


def _sqlite_columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(
        str(row[1])
        for row in connection.execute(f"PRAGMA table_xinfo({_identifier(table)})")
        if not bool(row[6])
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _identities(table: SourceTable, rows: list[dict[str, Any]]) -> list[str]:
    """Each row's identity; equal rows are told apart by a suffix, in order."""
    seen: dict[str, int] = {}
    identities = []
    for row in rows:
        base = _row_identity(table, row)
        collision = seen.get(base, 0)
        seen[base] = collision + 1
        identities.append(base if collision == 0 else f"{base}-{collision + 1}")
    return identities


def _row_identity(table: SourceTable, row: dict[str, Any]) -> str:
    if table.primary_key and all(
        row.get(column) is not None for column in table.primary_key
    ):
        material = [row[column] for column in table.primary_key]
    else:
        material = {column: row[column] for column in sorted(row)}
    digest = hashlib.sha256(_canonical_json(material).encode("utf-8")).hexdigest()[:24]
    return f"row-{digest}"


def _json_value(value: Any) -> Any:
    # Round-tripping is a compact way to reject tuples, custom objects, NaN and infinity while
    # returning only Pydantic's JSON-compatible value family.
    return json.loads(_canonical_json(value))


def _parse_structured(
    value: Any, *, expected: type | tuple[type, ...], code: str
) -> Any:
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            # Older/generated SQLite worlds sometimes persist Python's repr for
            # a JSON-compatible list or mapping (single-quoted keys/values),
            # while the authoritative source is PostgreSQL JSON/ARRAY. Parse
            # literals only--never evaluate code--at this legacy boundary.
            try:
                parsed = ast.literal_eval(value)
            except (SyntaxError, TypeError, ValueError) as exc:
                raise ValueError(code) from exc
    if not isinstance(parsed, expected):
        raise ValueError(code)
    return parsed


def json_value(value: Any) -> Any:
    """A JSON column's SQLite value as the seed import reads it: JSON text (or a legacy Python
    literal) parsed, or a native number or null as it is. Raises ``ValueError`` with
    ``json_value_invalid`` for anything else, such as bare text a JSON column cannot hold."""
    parsed = _parse_structured(
        value,
        expected=(dict, list, str, int, float, bool, type(None)),
        code="json_value_invalid",
    )
    try:
        return _json_value(parsed)
    except TypeError as exc:
        # A legacy literal can parse to a value JSON has no form for, such as a set.
        raise ValueError("json_value_invalid") from exc


def unreadable_json_values(
    connection: sqlite3.Connection, columns: Iterable[tuple[str, str]]
) -> dict[str, Counter[Any]]:
    """Each of ``columns`` (JSON-typed, named without regard to case) holding values the
    seed import would refuse, as ``table.column``, with how many cells hold each such value.
    Values are grouped byte for byte, not by the column's collation, so a refused value is
    never hidden behind a readable one it only compares equal to (``NULL`` and ``null``)."""
    tables = {name.lower(): name for name in _sqlite_tables(connection)}
    problems: dict[str, Counter[Any]] = {}
    for table_name, column_name in sorted(set(columns)):
        table = tables.get(table_name.lower())
        if table is None:
            continue
        present = {name.lower(): name for name in _sqlite_columns(connection, table)}
        column = present.get(column_name.lower())
        if column is None:
            continue
        found = connection.execute(
            f"SELECT {_identifier(column)}, COUNT(*) FROM {_identifier(table)} "
            f"WHERE {_identifier(column)} IS NOT NULL "
            f"GROUP BY {_identifier(column)} COLLATE BINARY"
        )
        refused: Counter[Any] = Counter()
        for value, cells in found:
            try:
                json_value(value)
            except ValueError:
                refused[value] += cells
        if refused:
            problems[f"{table}.{column}"] = refused
    return problems


def unreadable_json_columns(
    connection: sqlite3.Connection, columns: Iterable[tuple[str, str]]
) -> list[str]:
    """The ``table.column`` of each of ``columns`` whose stored values the seed import would
    refuse, so a writer can refuse them where they are written rather than when the world
    is imported much later."""
    return list(unreadable_json_values(connection, columns))


def _postgres_array(text: str) -> list[str | None]:
    """A one-dimensional Postgres array literal such as ``{}`` or ``{a,"b c",NULL}``."""
    if not (text.startswith("{") and text.endswith("}")):
        raise ValueError("array_value_invalid")
    body, at = text[1:-1], 0
    items: list[str | None] = []
    if not body.strip():
        return []
    while True:
        while at < len(body) and body[at].isspace():
            at += 1
        if at < len(body) and body[at] == '"':
            at += 1
            chars: list[str] = []
            while at < len(body) and body[at] != '"':
                at += body[at] == "\\"
                if at >= len(body):
                    break
                chars.append(body[at])
                at += 1
            if at >= len(body):
                raise ValueError("array_value_invalid")
            at += 1
            items.append("".join(chars))
        else:
            end = at
            while end < len(body) and body[end] not in ',"{}\\':
                end += 1
            word = body[at:end].strip()
            if not word:
                raise ValueError("array_value_invalid")
            items.append(None if word.upper() == "NULL" else word)
            at = end
        while at < len(body) and body[at].isspace():
            at += 1
        if at == len(body):
            return items
        if body[at] != ",":
            raise ValueError("array_value_invalid")
        at += 1


_TEXT_ELEMENTS = {None, LogicalType.STRING, LogicalType.UUID, LogicalType.ENUM}


def array_value(value: Any, element_type: LogicalType | None = None) -> list[Any]:
    """An array cell as a list: JSON, a legacy Python repr, or a Postgres array literal.

    The literal is what SQLite stores when a column declared ``TEXT[] DEFAULT '{}'`` is left
    out of an insert. A JSON array never starts with ``{``, so reading it here is unambiguous.
    """
    try:
        return _json_value(
            _parse_structured(value, expected=list, code="array_value_invalid")
        )
    except ValueError:
        if not (isinstance(value, str) and value.startswith("{")):
            raise
    items = _postgres_array(value)
    if items and element_type not in _TEXT_ELEMENTS:
        raise ValueError("array_value_invalid")
    return items


_RELATIVE_ANCHOR_RE = re.compile(
    r"^(?:now\s*\(\s*\)|current_timestamp(?:\s*\(\s*\))?|current_date"
    r"|clock_timestamp\s*\(\s*\)|statement_timestamp\s*\(\s*\)"
    r"|transaction_timestamp\s*\(\s*\))",
    re.IGNORECASE,
)
_RELATIVE_STEP_RE = re.compile(
    r"^\s*(?P<op>[+-])\s*(?:"
    r"interval\s*'(?P<interval_body>[^']+)'"
    r"|'(?P<cast_body>[^']+)'\s*::\s*interval"
    r"|(?P<days_int>\d+)"
    r")",
    re.IGNORECASE,
)
_INTERVAL_TERM_RE = re.compile(
    r"(?P<sign>[+-]?)\s*(?P<amount>\d+(?:\.\d+)?)\s*(?P<unit>[a-z]+)",
    re.IGNORECASE,
)
_SQLITE_FUNC_RE = re.compile(
    r"^(?P<func>datetime|date)\s*\(\s*'now'(?P<mods>(?:\s*,\s*'[^']+')*)\s*\)$",
    re.IGNORECASE,
)
_SQLITE_MOD_RE = re.compile(r"'([^']+)'")

_INTERVAL_UNITS: dict[str, str] = {
    "us": "microseconds",
    "usec": "microseconds",
    "usecs": "microseconds",
    "microsecond": "microseconds",
    "microseconds": "microseconds",
    "ms": "milliseconds",
    "msec": "milliseconds",
    "msecs": "milliseconds",
    "millisecond": "milliseconds",
    "milliseconds": "milliseconds",
    "s": "seconds",
    "sec": "seconds",
    "secs": "seconds",
    "second": "seconds",
    "seconds": "seconds",
    "m": "minutes",
    "min": "minutes",
    "mins": "minutes",
    "minute": "minutes",
    "minutes": "minutes",
    "h": "hours",
    "hr": "hours",
    "hrs": "hours",
    "hour": "hours",
    "hours": "hours",
    "d": "days",
    "day": "days",
    "days": "days",
    "w": "weeks",
    "wk": "weeks",
    "wks": "weeks",
    "week": "weeks",
    "weeks": "weeks",
    "mon": "months",
    "mons": "months",
    "month": "months",
    "months": "months",
    "y": "years",
    "yr": "years",
    "yrs": "years",
    "year": "years",
    "years": "years",
}


def _add_months(dt: datetime, months: int) -> datetime:
    total = (dt.year * 12 + (dt.month - 1)) + months
    year, month_zero = divmod(total, 12)
    month = month_zero + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _apply_interval_spec(dt: datetime, spec: str, sign: int) -> datetime | None:
    pos = 0
    matched_any = False
    text = spec.strip()
    if not text:
        return None
    while pos < len(text):
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            break
        match = _INTERVAL_TERM_RE.match(text, pos)
        if match is None:
            return None
        matched_any = True
        pos = match.end()
        term_sign = -1 if match.group("sign") == "-" else 1
        effective_sign = sign * term_sign
        amount = float(match.group("amount"))
        if not math.isfinite(amount):
            return None
        unit = _INTERVAL_UNITS.get(match.group("unit").lower())
        if unit is None:
            return None
        try:
            if unit == "months":
                if not amount.is_integer():
                    return None
                dt = _add_months(dt, effective_sign * int(amount))
            elif unit == "years":
                if not amount.is_integer():
                    return None
                dt = _add_months(dt, effective_sign * int(amount) * 12)
            else:
                dt = dt + timedelta(**{unit: effective_sign * amount})
        except (OverflowError, ValueError):
            return None
    return dt if matched_any else None


def _evaluate_relative_sql_datetime(
    raw: str, *, reference_now: datetime, allow_bare_day_int: bool
) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    while text.startswith("(") and text.endswith(")"):
        inner = text[1:-1].strip()
        if not inner:
            return None
        text = inner

    sqlite_match = _SQLITE_FUNC_RE.match(text)
    if sqlite_match is not None:
        current = reference_now
        for mod in _SQLITE_MOD_RE.findall(sqlite_match.group("mods")):
            mod_text = mod.strip()
            if mod_text.lower() == "utc":
                continue
            current = _apply_interval_spec(current, mod_text, 1)
            if current is None:
                return None
        return current

    anchor_match = _RELATIVE_ANCHOR_RE.match(text)
    if anchor_match is None:
        return None
    anchor_text = anchor_match.group(0).strip().lower()
    if anchor_text == "current_date":
        current = reference_now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        current = reference_now

    rest = text[anchor_match.end() :]
    while rest.strip():
        step = _RELATIVE_STEP_RE.match(rest)
        if step is None:
            return None
        step_sign = -1 if step.group("op") == "-" else 1
        body = step.group("interval_body") or step.group("cast_body")
        days_int = step.group("days_int")
        if body is not None:
            current = _apply_interval_spec(current, body, step_sign)
        elif days_int is not None and (
            allow_bare_day_int or anchor_text == "current_date"
        ):
            try:
                current = current + timedelta(days=step_sign * int(days_int))
            except (OverflowError, ValueError):
                return None
        else:
            return None
        if current is None:
            return None
        rest = rest[step.end() :]
    return current


def _convert(
    column: SourceColumn, value: Any, *, reference_now: datetime | None = None
) -> Any:
    resolved = (
        datetime.now(timezone.utc).replace(microsecond=0)
        if reference_now is None
        else reference_now
    )
    converted, _ = _convert_with_decision(column, value, reference_now=resolved)
    return converted


def _convert_with_decision(
    column: SourceColumn, value: Any, *, reference_now: datetime
) -> tuple[Any, str | None]:
    logical = column.logical_type
    if logical is LogicalType.BOOLEAN:
        if isinstance(value, bool):
            return value, None
        if isinstance(value, int) and value in (0, 1):
            return bool(value), None
        if isinstance(value, str) and value.strip().lower() in {
            "true",
            "false",
            "0",
            "1",
        }:
            return value.strip().lower() in {"true", "1"}, None
        raise ValueError("boolean_value_invalid")
    if logical is LogicalType.INTEGER:
        if isinstance(value, int) and not isinstance(value, bool):
            return value, None
        raise ValueError("integer_value_invalid")
    if logical is LogicalType.NUMBER:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("number_value_invalid")
            return value, None
        raise ValueError("number_value_invalid")
    if logical is LogicalType.TIMESTAMP:
        if not isinstance(value, str):
            raise ValueError("timestamp_value_invalid")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            evaluated = _evaluate_relative_sql_datetime(
                value, reference_now=reference_now, allow_bare_day_int=False
            )
            if evaluated is None:
                raise ValueError("timestamp_value_invalid") from exc
            return evaluated.isoformat(), "legacy_relative_timestamp_evaluated"
        # SQLite has no native timestamp-with-time-zone representation. Legacy
        # authoring databases commonly contain ISO wall-clock values even when
        # the source model was discovered from PostgreSQL. The World IR requires
        # an offset for deterministic replay, so use UTC at this compatibility
        # boundary instead of rejecting otherwise valid authored rows.
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        normalized = parsed.isoformat()
        decision = (
            "legacy_naive_timestamp_normalized_to_utc" if normalized != value else None
        )
        return normalized, decision
    if logical is LogicalType.DATE:
        if not isinstance(value, str):
            raise ValueError("date_value_invalid")
        try:
            datetime.fromisoformat(value).date()
        except ValueError as exc:
            evaluated = _evaluate_relative_sql_datetime(
                value, reference_now=reference_now, allow_bare_day_int=True
            )
            if evaluated is None:
                raise ValueError("date_value_invalid") from exc
            return evaluated.date().isoformat(), "legacy_relative_date_evaluated"
        return value, None
    if logical in {
        LogicalType.STRING,
        LogicalType.UUID,
        LogicalType.ENUM,
    }:
        if not isinstance(value, str):
            raise ValueError(f"{logical.value}_value_invalid")
        return value, None
    if logical is LogicalType.ARRAY:
        return array_value(value, column.element_type), None
    if logical is LogicalType.JSON:
        return json_value(value), None
    if logical is LogicalType.BINARY:
        if isinstance(value, bytes):
            return base64.b64encode(value).decode("ascii"), None
        if isinstance(value, str):
            base64.b64decode(value, validate=True)
            return value, None
        raise ValueError("binary_value_invalid")
    raise ValueError("logical_type_unsupported")


def import_sqlite_world(
    connection: sqlite3.Connection,
    source: SourceModel,
    *,
    null_policy: SQLiteNullPolicy = SQLiteNullPolicy.LEGACY_ABSENT,
    validate: bool = True,
    reference_now: datetime | None = None,
) -> SQLiteWorldImportResult:
    """Import rows against authoritative source facts and validate the resulting World IR."""

    if reference_now is None:
        resolved_now = datetime.now(timezone.utc).replace(microsecond=0)
    elif reference_now.tzinfo is None:
        resolved_now = reference_now.replace(tzinfo=timezone.utc)
    else:
        resolved_now = reference_now.astimezone(timezone.utc)

    source_tables = {table.name: table for table in source.tables}
    sqlite_tables = _sqlite_tables(connection)
    unknown_tables = sorted(set(sqlite_tables) - set(source_tables))
    if unknown_tables:
        raise SQLiteWorldImportError("unknown_table", table=unknown_tables[0])

    decisions: list[SQLiteImportDecision] = []
    world_tables: list[WorldTable] = []
    for table_name in sqlite_tables:
        source_table = source_tables[table_name]
        source_columns = {column.name: column for column in source_table.columns}
        authored_columns = _sqlite_columns(connection, table_name)
        unknown_columns = sorted(set(authored_columns) - set(source_columns))
        if unknown_columns:
            raise SQLiteWorldImportError(
                "unknown_column", table=table_name, column=unknown_columns[0]
            )
        selected = ", ".join(_identifier(column) for column in authored_columns)
        ordering = selected
        query = f"SELECT {selected} FROM {_identifier(table_name)}"
        if ordering:
            query += f" ORDER BY {ordering}"
        raw_rows = [
            dict(zip(authored_columns, row, strict=True))
            for row in connection.execute(query).fetchall()
        ]
        rows: list[WorldRow] = []
        for identity, raw_row in zip(
            _identities(source_table, raw_rows), raw_rows, strict=True
        ):
            values: dict[str, WorldValue] = {}
            for column in source_table.columns:
                if column.name not in raw_row:
                    values[column.name] = WorldValue.absent()
                    continue
                raw_value = raw_row[column.name]
                if raw_value is None:
                    if null_policy is SQLiteNullPolicy.LEGACY_ABSENT:
                        values[column.name] = WorldValue.absent()
                        decisions.append(
                            SQLiteImportDecision(
                                code="legacy_null_interpreted_as_absent",
                                table=table_name,
                                row_identity=identity,
                                column=column.name,
                            )
                        )
                    else:
                        values[column.name] = WorldValue.null(column.logical_type)
                    continue
                try:
                    converted, decision_code = _convert_with_decision(
                        column, raw_value, reference_now=resolved_now
                    )
                except (TypeError, ValueError) as exc:
                    code = str(exc) or "value_conversion_failed"
                    raise SQLiteWorldImportError(
                        code,
                        table=table_name,
                        row_identity=identity,
                        column=column.name,
                        logical_type=column.logical_type,
                        sqlite_type=type(raw_value).__name__,
                    ) from None
                values[column.name] = WorldValue.present(column.logical_type, converted)
                if column.logical_type in {
                    LogicalType.ARRAY,
                    LogicalType.JSON,
                } and isinstance(raw_value, str):
                    decisions.append(
                        SQLiteImportDecision(
                            code=f"legacy_string_normalized_to_{column.logical_type.value}",
                            table=table_name,
                            row_identity=identity,
                            column=column.name,
                        )
                    )
                if decision_code is not None:
                    decisions.append(
                        SQLiteImportDecision(
                            code=decision_code,
                            table=table_name,
                            row_identity=identity,
                            column=column.name,
                        )
                    )
            rows.append(WorldRow(identity=identity, values=values))
        world_tables.append(
            WorldTable(
                source_name=table_name,
                rows=tuple(sorted(rows, key=lambda row: row.identity)),
            )
        )

    world = WorldIR.create(
        source_model_fingerprint=source.fingerprint,
        tables=tuple(world_tables),
    )
    if validate:
        validate_world_ir(world, source)
    return SQLiteWorldImportResult(world=world, decisions=tuple(decisions))


def _stored(value: WorldValue | None) -> Any:
    if value is None or value.state is not ValueState.PRESENT:
        return None
    if value.logical_type in {LogicalType.ARRAY, LogicalType.JSON}:
        return _canonical_json(value.value)
    if value.logical_type is LogicalType.BOOLEAN:
        return int(bool(value.value))
    return value.value


def _rowids(
    connection: sqlite3.Connection, table: SourceTable, name: str
) -> dict[str, int]:
    """Each row's identity, as the import gives it, mapped to its SQLite rowid."""
    columns = _sqlite_columns(connection, name)
    selected = ", ".join(_identifier(column) for column in columns)
    fetched = connection.execute(
        f"SELECT rowid, {selected} FROM {_identifier(name)} ORDER BY {selected}"
    ).fetchall()
    rows = [dict(zip(columns, row[1:], strict=True)) for row in fetched]
    return {
        identity: row[0]
        for identity, row in zip(_identities(table, rows), fetched, strict=True)
    }


def write_sqlite_world(
    connection: sqlite3.Connection, world: WorldIR, source: SourceModel
) -> bool:
    """Write the rows where a World IR differs from what a SQLite world imports to.

    Changed values are updated in place and new rows inserted with absent values as
    NULL, which reads back absent (a rowid key takes the next number), so the source's
    defaults apply rather than SQLite's. Untouched rows stay as stored and rows the IR
    lacks are kept. Returns whether anything was written; commits nothing.
    """
    tables = {table.name: table for table in source.tables}
    held = {
        table.source_name: {row.identity: row for row in table.rows}
        for table in import_sqlite_world(
            connection, source, validate=False
        ).world.tables
    }
    wrote = False
    for table in world.tables:
        name = table.source_name
        current = held.get(name, {})
        changes = [row for row in table.rows if current.get(row.identity) != row]
        if not changes:
            continue
        wrote = True
        if name not in held:
            connection.execute(
                f"CREATE TABLE {_identifier(name)} ("
                + ", ".join(_identifier(column.name) for column in tables[name].columns)
                + ")"
            )
        # Identities as the import gives them, before any column is added.
        rowids = _rowids(connection, tables[name], name)
        columns = set(_sqlite_columns(connection, name))
        for row in changes:
            for column, value in row.values.items():
                if column not in columns and _stored(value) is not None:
                    connection.execute(
                        f"ALTER TABLE {_identifier(name)} "
                        f"ADD COLUMN {_identifier(column)}"
                    )
                    columns.add(column)
        for row in changes:
            old = current.get(row.identity)
            if old is None:
                values = {
                    column.name: _stored(row.values.get(column.name))
                    for column in tables[name].columns
                    if column.name in columns
                }
                connection.execute(
                    f"INSERT INTO {_identifier(name)} "
                    f"({', '.join(_identifier(column) for column in values)}) "
                    f"VALUES ({', '.join('?' for _ in values)})",
                    tuple(values.values()),
                )
                continue
            changed = {
                column: _stored(value)
                for column, value in row.values.items()
                if old.values.get(column) != value and column in columns
            }
            connection.execute(
                f"UPDATE {_identifier(name)} SET "
                + ", ".join(f"{_identifier(column)} = ?" for column in changed)
                + " WHERE rowid = ?",
                (*changed.values(), rowids.get(row.identity)),
            )
    return wrote


def _numbered(column: SourceColumn) -> bool:
    """Whether the source numbers the column from a sequence (a serial), as a rowid would."""
    return (
        column.logical_type is LogicalType.INTEGER
        and "nextval(" in (column.default_expression or "").lower()
    )


def world_holds(stored: WorldIR, world: WorldIR, source: SourceModel) -> bool:
    """Whether a stored world seeds what a World IR does: its rows, with every value
    it sets. A value left absent must read back absent, except an integer the source
    numbers from a sequence, which a rowid key numbers too; an explicit null where the
    source has a default cannot be stored, since SQLite's NULL reads back as absent.
    """
    columns = {
        table.name: {column.name: column for column in table.columns}
        for table in source.tables
    }
    rows = {table.source_name: list(table.rows) for table in stored.tables}
    if {name for name, held in rows.items() if held} != {
        table.source_name for table in world.tables if table.rows
    }:
        return False
    for table in world.tables:
        held = rows.get(table.source_name, [])
        if len(held) != len(table.rows):
            return False
        for row in table.rows:
            wanted: dict[str, Any] = {}
            for name, column in columns[table.source_name].items():
                value = row.values.get(name, WorldValue.absent())
                if value.state is ValueState.PRESENT:
                    try:
                        wanted[name] = _convert(column, _stored(value))
                    except (TypeError, ValueError):
                        return False
                elif value.state is ValueState.NULL and column.has_default:
                    return False
                elif not _numbered(column):
                    wanted[name] = None

            def holds(one: WorldRow) -> bool:
                return all(
                    one.values[name].state is not ValueState.PRESENT
                    if value is None
                    else one.values[name].state is ValueState.PRESENT
                    and one.values[name].value == value
                    for name, value in wanted.items()
                )

            # The same row first, so a looser added row cannot take another's place.
            match = next(
                (one for one in held if one.identity == row.identity and holds(one)),
                next((one for one in held if holds(one)), None),
            )
            if match is None:
                return False
            held.remove(match)
    return True


__all__ = [
    "SQLiteImportDecision",
    "SQLiteNullPolicy",
    "SQLiteWorldImportError",
    "SQLiteWorldImportResult",
    "array_value",
    "import_sqlite_world",
    "world_holds",
    "write_sqlite_world",
]
