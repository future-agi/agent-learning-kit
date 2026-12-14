"""Attached MCP server errors are recorded as faults, not world-rule refusals."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness.releases import AttachedServer, ToolDefinition
from fi.alk.harness.world.handler_child import answered
from fi.alk.harness.world.runtime import WORLD_RULE, ToolError

pytest.importorskip("psycopg")

from fi.alk.harness.world_tools import AttachedServers, WorldTools


class _FakeTraceConnection:
    """Minimal in-memory stand-in for psycopg.Connection recording `_alk_tool_trace` rows."""

    _COLUMNS = (
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "agent_tool",
        "provider_call_id",
        "tool_call_id",
        "status",
        "call_execution_id",
        "outcome",
        "effect",
        "refusal_code",
    )

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> None:
        return None

    @contextmanager
    def transaction(self):
        try:
            yield object()
        except Exception as exc:
            if type(exc).__name__ == "Rollback":
                return
            raise

    def execute(self, query: str, params: Any = None) -> Any:
        if "SELECT * FROM _alk_tool_trace LIMIT 0" in query:
            return SimpleNamespace(
                description=[SimpleNamespace(name=col) for col in self._COLUMNS]
            )
        if query.startswith("INSERT INTO _alk_tool_trace ("):
            cols_part = query.split("(", 1)[1].split(")", 1)[0]
            cols = [c.strip() for c in cols_part.split(",")]
            record = dict(zip(cols, params, strict=True))
            record.setdefault("refusal_code", None)
            self.rows.append(record)
            return SimpleNamespace(fetchone=lambda: None)
        return SimpleNamespace(fetchone=lambda: None)


class _FakeSession:
    def __init__(self, result: Any) -> None:
        self._result = result

    async def call_tool(self, tool: str, arguments: dict[str, Any], **_kwargs: Any) -> Any:
        return self._result


def _attached_with_result(result: Any) -> AttachedServers:
    server = AttachedServer.model_validate(
        {
            "id": "sql",
            "server": "sql",
            "tools": ["query"],
            "attach": {"database_reader": {"tables": ["bookings"]}},
        }
    )
    attached = AttachedServers(
        [server], reader_url="postgresql://alk_r0:pw@127.0.0.1:5432/w0", cwd=None
    )
    loop = asyncio.new_event_loop()
    attached._loop = loop
    attached._sessions = {"sql__query": (_FakeSession(result), "query")}
    attached.definitions = [
        ToolDefinition(
            name="sql__query",
            description="Run a read-only SQL query",
            parameters={
                "type": "object",
                "properties": {"sql": {"type": "string"}},
                "required": ["sql"],
            },
            mutates_state=False,
        )
    ]
    return attached


def _run_and_read_trace(
    monkeypatch: pytest.MonkeyPatch,
    *,
    world: WorldTools,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[Any, list[dict[str, Any]], tuple[Any, ...]]:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "fi.alk.harness.world_tools.psycopg.connect",
        lambda *_a, **_kw: _FakeTraceConnection(rows),
    )

    outcome = world.call(tool_name, arguments)

    parsed_rows = [
        {
            **row,
            "arguments": json.loads(row["arguments"])
            if isinstance(row["arguments"], str)
            else row["arguments"],
            "result": json.loads(row["result"])
            if isinstance(row["result"], str)
            else row["result"],
        }
        for row in rows
    ]
    monkeypatch.setattr(cr, "read_tool_trace", lambda *_a, **_kw: parsed_rows)
    monkeypatch.setattr(cr, "_trace_failures", lambda *_a, **_kw: 0)
    runtime = SimpleNamespace(
        endpoints={"database": SimpleNamespace(protocol="postgres", address="postgresql://test")}
    )
    calls = cr.collect_tool_trace_calls(runtime, strict=True)
    return outcome, rows, calls


def _patch_loop(monkeypatch: pytest.MonkeyPatch, attached: AttachedServers) -> None:
    monkeypatch.setattr(attached, "start", lambda: None)

    def _run_coro(coro: Any, loop: asyncio.AbstractEventLoop) -> Any:
        val = loop.run_until_complete(coro)
        return SimpleNamespace(result=lambda _timeout=None: val)

    monkeypatch.setattr(
        "fi.alk.harness.world_tools.asyncio.run_coroutine_threadsafe", _run_coro
    )


@pytest.mark.parametrize(
    "error_text",
    [
        "Error executing tool query: syntax error at or near 'SELEC'",
        "Error executing tool query: connection to server at 127.0.0.1 failed: connection refused",
    ],
)
def test_attached_sql_error_recorded_as_fault_and_not_counted_as_answered(
    monkeypatch: pytest.MonkeyPatch, error_text: str
) -> None:
    mcp_result = SimpleNamespace(
        isError=True,
        content=[SimpleNamespace(type="text", text=error_text)],
        structuredContent=None,
    )
    attached = _attached_with_result(mcp_result)
    _patch_loop(monkeypatch, attached)
    try:
        world = WorldTools({}, [], "postgresql://test", attached=attached)
        outcome, rows, calls = _run_and_read_trace(
            monkeypatch,
            world=world,
            tool_name="sql__query",
            arguments={"sql": "SELEC * FROM bookings"},
        )
    finally:
        assert attached._loop is not None
        attached._loop.close()

    assert outcome.status == "fault"
    assert len(rows) == 1
    assert rows[0]["status"] == "fault"
    assert rows[0]["outcome"] == "faulted"
    assert rows[0]["refusal_code"] is None
    assert len(calls) == 1
    assert calls[0].ok is False
    assert calls[0].refused is False
    assert calls[0].refusal_code == ""
    assert answered(calls, "sql__query") == []


def test_attached_server_missing_reader_role_raises_runtime_error_not_tool_error() -> None:
    server = AttachedServer.model_validate(
        {
            "id": "sql",
            "server": "sql",
            "tools": ["query"],
            "attach": {"database_reader": {"tables": ["bookings"]}},
        }
    )
    attached = AttachedServers([server], reader_url=None, cwd=None)
    with pytest.raises(RuntimeError, match="needs the world's reader role") as exc_info:
        attached._parameters(server)
    assert not isinstance(exc_info.value, ToolError)


def test_attached_sql_success_still_recorded_as_committed_and_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_result = SimpleNamespace(
        isError=False,
        content=[],
        structuredContent={"columns": ["id"], "rows": [{"id": 1}], "truncated": False},
    )
    attached = _attached_with_result(mcp_result)
    _patch_loop(monkeypatch, attached)
    try:
        world = WorldTools({}, [], "postgresql://test", attached=attached)
        outcome, rows, calls = _run_and_read_trace(
            monkeypatch,
            world=world,
            tool_name="sql__query",
            arguments={"sql": "SELECT 1 AS id"},
        )
    finally:
        assert attached._loop is not None
        attached._loop.close()

    assert outcome.status == "ok"
    assert rows[0]["outcome"] == "committed"
    assert len(answered(calls, "sql__query")) == 1


def test_native_handler_tool_error_still_recorded_as_world_rule_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = "def handle(args, db):\n    raise ToolError('booking locked')\n"
    tool_def = ToolDefinition(
        name="change_booking",
        description="Change a booking",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
        mutates_state=True,
    )
    world = WorldTools(
        {"change_booking": (src, compile(src, "change_booking", "exec"))},
        [tool_def],
        "postgresql://test",
    )
    outcome, rows, calls = _run_and_read_trace(
        monkeypatch,
        world=world,
        tool_name="change_booking",
        arguments={"id": "B-1"},
    )

    assert outcome.status == "refused"
    assert rows[0]["outcome"] == "refused"
    assert rows[0]["refusal_code"] == WORLD_RULE
    assert calls[0].refused is True
    assert calls[0].refusal_code == WORLD_RULE
    assert len(answered(calls, "change_booking")) == 1
