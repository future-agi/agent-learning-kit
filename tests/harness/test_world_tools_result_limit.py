"""An answer longer than the tool server can deliver is never kept as a success.

Retell is answered with an error for a result over 15,000 characters, so the call that produced it
must not stand: its writes are undone and its trace rows say it failed, as the agent was told. The
world's PostgreSQL is a fake here that keeps only what a committed transaction executed, so this
runs without a server (`test_world_call_transactions` has the same case on a real one).
"""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

# The world's driver is the harness-stores extra; nothing here connects with it.
psycopg = pytest.importorskip("psycopg")

from fi.alk.harness.release_tool_server import _TOO_LONG, RESULT_LIMIT, make_handler  # noqa: E402
from fi.alk.harness.releases import ToolDefinition  # noqa: E402
from fi.alk.harness.world_tools import WorldTools, too_long  # noqa: E402

NOTE = (
    "def handle(args, db):\n"
    "    db.execute('INSERT INTO notes (body) VALUES (?)', [args['body']])\n"
    "    return args['body'] * args['times']\n"
)
TRACE_COLUMNS = (
    "name", "arguments", "result", "ok", "error", "at", "agent_tool",
    "provider_call_id", "tool_call_id", "status", "outcome",
)


class _Database:
    """The statements of every transaction that committed, in order."""

    def __init__(self) -> None:
        self.committed: list[tuple[str, tuple]] = []

    def connect(self, *_args, **_kwargs) -> _Connection:
        return _Connection(self)

    def notes(self) -> list[tuple]:
        return [params for sql, params in self.committed if sql.startswith("INSERT INTO notes")]

    def trace(self) -> list[dict]:
        rows = []
        for sql, params in self.committed:
            if sql.startswith("INSERT INTO _alk_tool_trace"):
                columns = sql.split("(", 1)[1].split(")", 1)[0].split(", ")
                rows.append(dict(zip(columns, params, strict=True)))
        return rows


class _Connection:
    def __init__(self, database: _Database) -> None:
        self.database, self.pending, self.depth = database, [], 0

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def transaction(self) -> _Transaction:
        return _Transaction(self)

    def execute(self, sql: str, params=()) -> SimpleNamespace:
        self.pending.append((sql, tuple(params)))
        columns = TRACE_COLUMNS if "_alk_tool_trace LIMIT 0" in sql else ()
        return SimpleNamespace(
            description=[SimpleNamespace(name=name) for name in columns],
            rowcount=1,
            fetchone=lambda: None,
            fetchall=lambda: [],
        )


class _Transaction:
    """A transaction, or a savepoint inside one: undone on an error, swallowing `Rollback`."""

    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def __enter__(self) -> _Transaction:
        self.start = len(self.connection.pending)
        self.connection.depth += 1
        return self

    def __exit__(self, kind, error, _traceback) -> bool:
        connection = self.connection
        connection.depth -= 1
        if kind is not None:
            del connection.pending[self.start :]
            return isinstance(error, psycopg.Rollback)
        if connection.depth == 0:
            connection.database.committed += connection.pending
            connection.pending = []
        return False


@pytest.fixture
def world(monkeypatch) -> tuple[WorldTools, _Database]:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    database = _Database()
    monkeypatch.setattr(psycopg, "connect", database.connect)
    parameters = {"type": "object", "properties": {"body": {"type": "string"}, "times": {"type": "integer"}}}
    tool = ToolDefinition(name="note", description="note", parameters=parameters, mutates_state=True)
    handlers = {"note": (NOTE, compile(NOTE, "<handler:note>", "exec"))}
    return WorldTools(handlers, [tool], "postgresql://fake/world"), database


def test_an_answer_over_the_limit_is_a_fault_that_keeps_no_write(world) -> None:
    tools, database = world
    outcome = tools.call("note", {"body": "x", "times": 20_000}, result_limit=RESULT_LIMIT)
    assert (outcome.status, outcome.error) == ("fault", _TOO_LONG) and too_long(RESULT_LIMIT) == _TOO_LONG
    assert database.notes() == []
    (row,) = database.trace()
    assert (row["ok"], row["status"], row["outcome"], row["result"], row["error"]) == (False, "fault", "faulted", "null", _TOO_LONG)
    # Within the limit, or with none (Vapi, canonical calls), the call stands as before.
    assert tools.call("note", {"body": "x", "times": 10}, result_limit=RESULT_LIMIT).status == "ok"
    assert tools.call("note", {"body": "x", "times": 20_000}).status == "ok"
    assert len(database.notes()) == 2
    assert [row["ok"] for row in database.trace()] == [False, True, True]


def test_the_retell_reply_the_trace_and_the_world_agree(world) -> None:
    tools, database = world
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tools, "/provider/tools", "/provider/events"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        body = {"name": "note", "call": {"call_id": "c1"}, "args": {"body": "x", "times": 20_000}}
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/provider/tools",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert json.loads(response.read()) == {"error": _TOO_LONG}
    finally:
        server.shutdown()
        server.server_close()
    assert database.notes() == []
    assert [(row["name"], row["ok"], row["provider_call_id"]) for row in database.trace()] == [("note", False, "c1")]
