"""Runtime hook for ``langgraph-checkpoint-postgres`` ``setup()`` in hosted worlds.

Hosted worlds revoke ``CREATE ON SCHEMA public FROM PUBLIC`` so agent processes cannot
issue DDL.  When ALK pre-seeds the LangGraph checkpoint tables at bundle seal time,
``PostgresSaver.setup()`` and ``AsyncPostgresSaver.setup()`` still execute
``CREATE TABLE IF NOT EXISTS checkpoint_migrations (...)`` first, which PostgreSQL rejects
for non-owner roles even when the table already exists.

This module is copied beside ``sitecustomize.py`` into the agent's world directory and
must stay stdlib-only.  Before delegating to ``setup()``, it performs a read-only check on
``checkpoint_migrations`` using the connection's active ``search_path``.  If all migrations
are already applied it returns cleanly (syncing any active pipeline); otherwise it falls
through to the original ``setup()`` so mismatches still fail loudly.
"""

from __future__ import annotations

import functools
import sys
from typing import Any

_EXISTS_SQL = "SELECT to_regclass('checkpoint_migrations') IS NOT NULL"
_LATEST_SQL = "SELECT v FROM checkpoint_migrations ORDER BY v DESC LIMIT 1"


def _row_value(row: Any, key: str) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        if key in row:
            return row[key]
        return next(iter(row.values()), None)
    try:
        return row[0]
    except (IndexError, KeyError, TypeError):
        return None


def _is_up_to_date(version: Any, migrations: Any) -> bool:
    if not isinstance(version, int) or isinstance(version, bool):
        return False
    expected = len(migrations) - 1
    if version >= expected:
        return True
    sys.stderr.write(
        "alk: langgraph-checkpoint-postgres expects migration "
        f"{expected} but checkpoint_migrations is at version {version}; "
        "falling through to setup()\n"
    )
    return False


def patch_sync(module: Any) -> None:
    """Wrap ``PostgresSaver.setup`` on ``module`` idempotently."""
    saver_cls = getattr(module, "PostgresSaver", None)
    if saver_cls is None:
        return
    original = getattr(saver_cls, "setup", None)
    if original is None or getattr(original, "_alk_langgraph_pg_patched", False):
        return

    @functools.wraps(original)
    def _alk_setup(self: Any, *args: Any, **kwargs: Any) -> Any:
        cursor_fn = getattr(self, "_cursor", None)
        migrations = getattr(self, "MIGRATIONS", None)
        if not callable(cursor_fn) or not isinstance(migrations, (list, tuple)) or not migrations:
            return original(self, *args, **kwargs)
        with cursor_fn() as cur:
            cur.execute(_EXISTS_SQL)
            exists = bool(_row_value(cur.fetchone(), "to_regclass"))
            if exists:
                cur.execute(_LATEST_SQL)
                version = _row_value(cur.fetchone(), "v")
                if _is_up_to_date(version, migrations):
                    pipe = getattr(self, "pipe", None)
                    if pipe is not None:
                        pipe.sync()
                    return None
        return original(self, *args, **kwargs)

    _alk_setup._alk_langgraph_pg_patched = True  # type: ignore[attr-defined]
    saver_cls.setup = _alk_setup


def patch_async(module: Any) -> None:
    """Wrap ``AsyncPostgresSaver.setup`` on ``module`` idempotently."""
    saver_cls = getattr(module, "AsyncPostgresSaver", None)
    if saver_cls is None:
        return
    original = getattr(saver_cls, "setup", None)
    if original is None or getattr(original, "_alk_langgraph_pg_patched", False):
        return

    @functools.wraps(original)
    async def _alk_async_setup(self: Any, *args: Any, **kwargs: Any) -> Any:
        cursor_fn = getattr(self, "_cursor", None)
        migrations = getattr(self, "MIGRATIONS", None)
        if not callable(cursor_fn) or not isinstance(migrations, (list, tuple)) or not migrations:
            return await original(self, *args, **kwargs)
        async with cursor_fn() as cur:
            await cur.execute(_EXISTS_SQL)
            exists = bool(_row_value(await cur.fetchone(), "to_regclass"))
            if exists:
                await cur.execute(_LATEST_SQL)
                version = _row_value(await cur.fetchone(), "v")
                if _is_up_to_date(version, migrations):
                    pipe = getattr(self, "pipe", None)
                    if pipe is not None:
                        await pipe.sync()
                    return None
        return await original(self, *args, **kwargs)

    _alk_async_setup._alk_langgraph_pg_patched = True  # type: ignore[attr-defined]
    saver_cls.setup = _alk_async_setup
