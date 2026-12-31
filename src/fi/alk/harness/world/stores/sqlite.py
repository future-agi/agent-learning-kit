"""Records in a SQLite file, or in memory.

The default, because it needs nothing installed and nothing standing up. Saving to disk is a
copy of the database rather than a dump, so loading it back is exact and fast, which matters
because every scenario and every probe starts from that copy.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import Records, Snapshot, StoreError

# What SQLite hands out that is not itself a record. Only present once a table is declared
# AUTOINCREMENT, which is why its absence is normal rather than a gap.
COUNTERS = "sqlite_sequence"

_ALLOWED_PRAGMAS = frozenset(
    {
        "foreign_key_list",
        "foreign_keys",
        "index_info",
        "index_list",
        "query_only",
        "table_info",
        "table_xinfo",
    }
)


def _authorize_world_sql(
    action: int,
    first: str | None,
    second: str | None,
    _database: str | None,
    _trigger: str | None,
) -> int:
    if action in {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}:
        return sqlite3.SQLITE_DENY
    if (
        action == sqlite3.SQLITE_FUNCTION
        and (second or "").casefold() == "load_extension"
    ):
        return sqlite3.SQLITE_DENY
    if (
        action == sqlite3.SQLITE_PRAGMA
        and (first or "").casefold() not in _ALLOWED_PRAGMAS
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _connection(database: str) -> sqlite3.Connection:
    connection = sqlite3.connect(database, check_same_thread=False)
    connection.set_authorizer(_authorize_world_sql)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _sqlite_value(value: Any, *, json_column: bool = False) -> Any:
    """Encode structured seed values deterministically for SQLite TEXT columns."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    if json_column and isinstance(value, bool):
        return "true" if value else "false"
    return value


def _normalize_json_columns(
    columns: Mapping[str, Iterable[str]] | Iterable[tuple[str, str]] | None,
) -> dict[str, set[str]]:
    normalized: dict[str, set[str]] = {}
    if not columns:
        return normalized
    if isinstance(columns, Mapping):
        for table, cols in columns.items():
            target = normalized.setdefault(str(table).lower(), set())
            for col in cols:
                target.add(str(col).lower())
        return normalized
    for table, col in columns:
        normalized.setdefault(str(table).lower(), set()).add(str(col).lower())
    return normalized


class SqliteStore(Records):
    engine = "sqlite"
    key = "sqlite"
    FILE = "world.sqlite"

    def __init__(
        self,
        database: str | Path = ":memory:",
        *,
        json_columns: Mapping[str, Iterable[str]] | Iterable[tuple[str, str]] | None = None,
        **_ignored: Any,
    ) -> None:
        self.database = str(database)
        self.connection = _connection(self.database)
        self._declared_json_columns = _normalize_json_columns(json_columns)

    def set_json_columns(
        self,
        columns: Mapping[str, Iterable[str]] | Iterable[tuple[str, str]] | None,
    ) -> None:
        self._declared_json_columns = _normalize_json_columns(columns)

    def _json_columns_for(self, collection: str) -> set[str]:
        cols = set(self._declared_json_columns.get(collection.lower(), ()))
        quoted = collection.replace('"', '""')
        try:
            for row in self.query(f'PRAGMA table_info("{quoted}")'):
                declared_type = str(row.get("type") or "").lower()
                if "json" in declared_type:
                    cols.add(str(row["name"]).lower())
        except StoreError:
            pass
        return cols

    # -- lifecycle -------------------------------------------------------------------

    def start(self) -> None:
        """Already up. Connecting is what ``__init__`` did, and there is no server to wait for."""

    def stop(self) -> None:
        self.close()

    def dsn(self) -> str:
        return f"sqlite:///{self.database}"

    # -- statements ------------------------------------------------------------------

    def execute(self, statement: str, params: Sequence[Any] = ()) -> int:
        cursor = self.connection.execute(
            statement, tuple(_sqlite_value(value) for value in params)
        )
        if not getattr(self, "_held", False):
            self.connection.commit()
        return cursor.rowcount

    def hold(self) -> None:
        """Keep every write from here on in one transaction, until ``release``: one tool call's
        writes land together or not at all, and undoing them needs no writes of its own."""
        self.connection.commit()
        self._held = True

    def release(self, keep: bool) -> None:
        """Commit or roll back the held call. A commit that fails is rolled back before the error
        goes up, so nothing it wrote stays pending for the next call to commit."""
        self._held = False
        if not keep:
            self.connection.rollback()
            return
        try:
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def apply(self, script: str) -> None:
        """Several statements at once, which is how a schema or a seed arrives."""
        if not script.strip():
            return
        self.connection.executescript(script)
        self.connection.commit()

    # The name this had before a store was asked to speak more than SQL.
    script = apply

    def query(self, statement: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cursor = self.connection.execute(statement, tuple(params))
        columns = [column[0] for column in (cursor.description or [])]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    # -- records ---------------------------------------------------------------------

    def collections(self) -> list[str]:
        found = self.query(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        return [row["name"] for row in found]

    def holds(self, collection: str) -> bool:
        return bool(
            self.query(
                "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
                [collection],
            )
        )

    def records(self, collection: str) -> list[dict[str, Any]]:
        return self.query(f'SELECT * FROM "{collection}"')

    def add(self, collection: str, record: Mapping[str, Any]) -> int:
        json_cols = self._json_columns_for(collection)
        columns = ", ".join(f'"{name}"' for name in record)
        marks = ", ".join("?" for _ in record)
        values = [
            _sqlite_value(value, json_column=(str(name).lower() in json_cols))
            for name, value in record.items()
        ]
        return self.execute(
            f'INSERT INTO "{collection}" ({columns}) VALUES ({marks})',
            values,
        )

    def amend(
        self, collection: str, key: str, changes: Mapping[str, Any], *, by: str = ""
    ) -> int:
        if not by:
            raise KeyError(
                f"{collection} is a table, so changing a record needs the column it is keyed on"
            )
        json_cols = self._json_columns_for(collection)
        sets = ", ".join(f'"{name}" = ?' for name in changes)
        values = [
            _sqlite_value(value, json_column=(str(name).lower() in json_cols))
            for name, value in changes.items()
        ]
        return self.execute(
            f'UPDATE "{collection}" SET {sets} WHERE "{by}" = ?',
            [*values, key],
        )

    def remove(self, collection: str, key: str = "", *, by: str = "") -> int:
        if key and not by:
            raise KeyError(
                f"{collection} is a table, so removing one record needs the column it is keyed on"
            )
        sql = f'DELETE FROM "{collection}"' + (f' WHERE "{by}" = ?' if key else "")
        return self.execute(sql, [key] if key else [])

    # -- going back, in memory -------------------------------------------------------

    def freeze(self) -> Snapshot:
        return Snapshot(rows=self.state(), counters=self._counters())

    def restore(self, snapshot: Snapshot) -> None:
        """Put the rows back, and the counters behind them.

        Foreign keys are dropped for the duration rather than the tables being sorted into
        dependency order: any order is wrong for some schema, and a restore that fails on a
        schema the agent really has is worse than one that trusts the snapshot it took itself.

        The world's own triggers are dropped for the duration too, and put back in
        the same transaction. SQLite has no switch that stops them firing, and one
        that writes an audit row for every insert would add rows the snapshot never
        held, or collide with the ones it did. One transaction throughout, so a
        restore that fails leaves the world as it was.
        """
        # Settled first: foreign keys cannot be switched off in an open transaction.
        self.connection.commit()
        self.connection.execute("PRAGMA foreign_keys = OFF")
        try:
            self.connection.execute("BEGIN")
            triggers = self.query(
                "SELECT name, sql FROM sqlite_master"
                " WHERE type = 'trigger' AND sql IS NOT NULL"
            )
            for trigger in triggers:
                quoted = trigger["name"].replace('"', '""')
                self.connection.execute(f'DROP TRIGGER "{quoted}"')
            for name in self.collections():
                self.connection.execute(f'DELETE FROM "{name}"')
            for name, rows in snapshot.rows.items():
                json_cols = self._json_columns_for(name)
                for row in rows:
                    if not row:
                        continue
                    columns = ", ".join(f'"{column}"' for column in row)
                    marks = ", ".join("?" for _ in row)
                    self.connection.execute(
                        f'INSERT INTO "{name}" ({columns}) VALUES ({marks})',
                        [
                            _sqlite_value(
                                value, json_column=(str(col).lower() in json_cols)
                            )
                            for col, value in row.items()
                        ],
                    )
            self._reinstate(snapshot.counters)
            for trigger in triggers:
                self.connection.execute(trigger["sql"])
            self.connection.commit()
        except BaseException:
            # Nothing half done stays pending for the next commit to make permanent,
            # and ending the transaction lets foreign keys be switched back on.
            self.connection.rollback()
            raise
        finally:
            self.connection.execute("PRAGMA foreign_keys = ON")

    def _counters(self) -> dict[str, int]:
        if not self.holds(COUNTERS):
            return {}
        return {
            row["name"]: row["seq"]
            for row in self.query(f"SELECT name, seq FROM {COUNTERS}")
        }

    def _reinstate(self, counters: Mapping[str, int]) -> None:
        if not self.holds(COUNTERS):
            return
        self.connection.execute(f"DELETE FROM {COUNTERS}")
        for name, seq in counters.items():
            self.connection.execute(
                f"INSERT INTO {COUNTERS} (name, seq) VALUES (?, ?)", (name, seq)
            )

    def clear(self) -> None:
        """Empty every table, whatever references what.

        Foreign keys are suspended for the duration rather than the tables being sorted into
        dependency order. Deleting them one at a time in the wrong order fails on the referenced
        ones, and a caller that swallows those failures is left believing it emptied a store that
        still holds most of its data.
        """
        self.connection.execute("PRAGMA foreign_keys = OFF")
        try:
            for name in self.collections():
                self.connection.execute(f'DELETE FROM "{name}"')
            self.connection.commit()
        finally:
            self.connection.execute("PRAGMA foreign_keys = ON")

    def take(self, held: str | Path) -> None:
        """Become a copy of another SQLite database: the agent's own.

        The whole file, schema and data together, rather than rows read out and written back. An
        agent's real store carries things a reconstruction loses: its exact types, its indexes,
        its keys, and every oddity in the data that its queries were actually written against.
        """
        origin = sqlite3.connect(f"file:{Path(held)}?mode=ro", uri=True)
        try:
            with self.connection:
                origin.backup(self.connection)
        finally:
            origin.close()

    # -- going back, on disk ---------------------------------------------------------

    def save_to(self, path: str | Path) -> None:
        root = Path(path)
        root.mkdir(parents=True, exist_ok=True)
        # Settled first: an open read transaction makes the copy fail, and a handler that only
        # read leaves one behind.
        self.connection.commit()
        held = root / self.FILE
        # A world whose live database already is the saved file has nothing to copy, and copying
        # it would be a backup onto its own file. SQLite retries a locked destination rather than
        # refusing, so that does not fail: it hangs, with no error and no timeout, and the build
        # stops dead somewhere nobody is looking.
        if self._same_file(held):
            return
        copy = sqlite3.connect(held)
        with copy:
            self.connection.backup(copy)
        copy.close()

    def _same_file(self, held: Path) -> bool:
        if self.database == ":memory:":
            return False
        live = Path(self.database)
        if not live.exists() or not held.exists():
            return str(live) == str(held)
        return live.samefile(held)

    def load_from(self, path: str | Path) -> None:
        held = Path(path) / self.FILE
        if not held.exists():
            raise StoreError(f"no saved store at {held}")
        if self.database == ":memory:":
            origin = sqlite3.connect(held)
            with self.connection:
                origin.backup(self.connection)
            origin.close()
            return
        self.connection.close()
        shutil.copyfile(held, self.database)
        self.connection = _connection(self.database)

    def close(self) -> None:
        self.connection.close()
