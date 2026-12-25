"""A read-only SQL MCP server over one world's database.

It connects as the world's reader role, which can SELECT only the tables the release lists, and
runs each query as one server-side cursor in a read-only transaction with a statement timeout and
caps on the rows and bytes read from it. The role is the boundary; the rest keeps one query small
and harmless.

    WORLD_READER_URL=postgresql://... python -m fi.alk.harness.mcp_servers.sql
"""

from __future__ import annotations

import json
import os
from time import monotonic
from typing import Any

import psycopg
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

ROW_CAP = 200
BYTE_CAP = 256 * 1024
STATEMENT_TIMEOUT_MS = 5_000

# Per-request INFO lines would land in every world's diagnostics.
server = FastMCP("sql", log_level="WARNING")


@server.tool(
    description=(
        "Run one read-only SQL query (PostgreSQL) and get the rows back, at most "
        f"{ROW_CAP}. Only SELECT on the tables you are allowed to read works."
    ),
    annotations=ToolAnnotations(readOnlyHint=True),
)
def query(sql: str) -> dict[str, Any]:
    with psycopg.connect(
        os.environ["WORLD_READER_URL"],
        options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
    ) as connection:
        connection.read_only = True
        return run_query(connection, sql)


def run_query(connection: psycopg.Connection[Any], sql: str) -> dict[str, Any]:
    """Execute one read-only SQL statement through a bounded server-side cursor."""
    rows: list[dict[str, Any]] = []
    size = 0
    truncated = False
    # One cursor holds one statement: a second one after a `;` is refused instead of run. Rows
    # past the caps are never sent.
    with connection.cursor(name="query") as cursor:
        deadline = monotonic() + STATEMENT_TIMEOUT_MS / 1000
        connection.execute(
            "SELECT pg_catalog.set_config('statement_timeout', %s, true)",
            (str(STATEMENT_TIMEOUT_MS),),
        )
        cursor.execute(sql)
        columns = _distinct([column.name for column in cursor.description or []])
        while True:
            # Each FETCH gets only the time left for this query, including the first FETCH
            # after the cursor is declared. A zero statement_timeout would mean unlimited.
            remaining_ms = int((deadline - monotonic()) * 1000)
            if remaining_ms <= 0:
                raise psycopg.errors.QueryCanceled("query deadline exceeded")
            connection.execute(
                "SELECT pg_catalog.set_config('statement_timeout', %s, true)",
                (str(remaining_ms),),
            )
            row = cursor.fetchone()
            if row is None:
                break
            record = dict(zip(columns, row, strict=True))
            size += len(json.dumps(record, default=str))
            if len(rows) == ROW_CAP or size > BYTE_CAP:
                truncated = True
                break
            rows.append(record)
    return {"columns": columns, "rows": rows, "truncated": truncated}


_READER_EVAL_SQL = """
CREATE OR REPLACE FUNCTION pg_temp._alk_reader_eval(
    q text, row_cap int, byte_cap int, timeout_ms int
) RETURNS json
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $alk_reader_eval$
DECLARE
    cur refcursor;
    rec record;
    row_json json;
    rows_out json[] := ARRAY[]::json[];
    total_bytes int := 0;
    row_count int := 0;
    truncated boolean := false;
    deadline timestamptz := clock_timestamp() + (timeout_ms || ' milliseconds')::interval;
    rem_ms int;
BEGIN
    PERFORM pg_catalog.set_config('statement_timeout', timeout_ms::text, true);
    OPEN cur NO SCROLL FOR EXECUTE q;
    LOOP
        IF clock_timestamp() >= deadline THEN
            RAISE EXCEPTION 'query deadline exceeded' USING ERRCODE = '57014';
        END IF;
        rem_ms := GREATEST(1, FLOOR(EXTRACT(EPOCH FROM (deadline - clock_timestamp())) * 1000)::int);
        PERFORM pg_catalog.set_config('statement_timeout', rem_ms::text, true);
        FETCH cur INTO rec;
        EXIT WHEN NOT FOUND;
        row_json := to_json(rec);
        total_bytes := total_bytes + octet_length(row_json::text);
        IF row_count = row_cap OR total_bytes > byte_cap THEN
            truncated := true;
            EXIT;
        END IF;
        rows_out := array_append(rows_out, row_json);
        row_count := row_count + 1;
    END LOOP;
    CLOSE cur;
    RETURN json_build_object(
        'rows', COALESCE(array_to_json(rows_out), '[]'::json),
        'truncated', truncated
    );
END;
$alk_reader_eval$;
"""


def query_on_connection(
    connection: psycopg.Connection[Any],
    sql: str,
    *,
    reader_role: str = "world_reader",
) -> dict[str, Any]:
    """Run one read-only SQL query on an existing connection under ``reader_role``.

    Executes inside a ``pg_temp`` ``SECURITY DEFINER`` function owned by
    ``reader_role`` so PostgreSQL enforces ``cannot set parameter "role" within
    security-definer function`` (preventing ``set_config('role', 'none', true)``
    sandbox escapes) while still observing uncommitted writes from earlier steps
    in the caller's active transaction.
    """
    from psycopg import pq
    from psycopg import sql as psql

    previous_user_row = connection.execute("SELECT current_user").fetchone()
    previous_user = str(previous_user_row[0]) if previous_user_row else None
    previous_timeout = connection.execute("SHOW statement_timeout").fetchone()
    result: dict[str, Any]
    try:
        with connection.transaction() as tx:
            connection.execute(
                psql.SQL("SET LOCAL ROLE {}").format(psql.Identifier(reader_role))
            )
            connection.execute(_READER_EVAL_SQL)
            if previous_user is not None:
                connection.execute(
                    psql.SQL("SET LOCAL ROLE {}").format(psql.Identifier(previous_user))
                )
            else:
                connection.execute("RESET ROLE")
            payload = connection.execute(
                "SELECT pg_temp._alk_reader_eval(%s, %s, %s, %s)",
                (sql, ROW_CAP, BYTE_CAP, STATEMENT_TIMEOUT_MS),
            ).fetchone()
            data = payload[0] if payload else {"rows": [], "truncated": False}
            rows = list(data.get("rows") or [])
            columns = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
            result = {
                "columns": columns,
                "rows": rows,
                "truncated": bool(data.get("truncated", False)),
            }
            # Always roll back the nested savepoint so pg_temp._alk_reader_eval
            # and any pg_temp objects created during query evaluation are wiped
            # atomically while preserving earlier writes in the outer transaction.
            tx.force_rollback = True
        return result
    finally:
        if connection.info.transaction_status != pq.TransactionStatus.INERROR:
            if previous_user is not None:
                connection.execute(
                    psql.SQL("SET LOCAL ROLE {}").format(psql.Identifier(previous_user))
                )
            else:
                connection.execute("RESET ROLE")
            if previous_timeout is not None:
                connection.execute(
                    "SELECT pg_catalog.set_config('statement_timeout', %s, true)",
                    (str(previous_timeout[0]),),
                )


def _distinct(names: list[str]) -> list[str]:
    """Each column under a name of its own: a join can return two called `id`."""
    taken: list[str] = []
    for name in names:
        unique, number = name, 2
        while unique in taken or (unique != name and unique in names):
            unique, number = f"{name}_{number}", number + 1
        taken.append(unique)
    return taken


if __name__ == "__main__":
    server.run("stdio")
