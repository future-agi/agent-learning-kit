"""Driver SQLSTATE capture, agent-class classification, readiness parity, and check filtering."""

from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness.bundle_author_v2 import _TOOL_TRACE_DDL
from fi.alk.harness.chat_readiness import _reached_world
from fi.alk.harness.diagnostic_adapters.postgres import is_agent_sqlstate
from fi.alk.harness.in_process_door import InProcessDoor, _AgentRuns
from fi.alk.harness.in_process_door_bootstrap import _end_error_payload, _exc_sqlstate
from fi.alk.harness.in_process_door_js import render_js_door_preload
from fi.alk.harness.world.handler_child import answered, succeeded
from fi.alk.harness.world.runtime import Call
from fi.alk.harness.world_door import (
    _CALL_COLUMNS,
    _CALL_COLUMNS_DDL,
    DictRoster,
    Executed,
    MemoryLog,
    PostgresLog,
    ToolCall,
    WorldDoor,
    exc_sqlstate,
    logged_outcome,
)


class _DbErr(Exception):
    def __init__(self, msg: str, *, sqlstate: str = "", pgcode: str = "", diag_code: str = "") -> None:
        super().__init__(msg)
        if sqlstate:
            self.sqlstate = sqlstate
        if pgcode:
            self.pgcode = pgcode
        if diag_code:
            self.diag = SimpleNamespace(sqlstate=diag_code)


def _calls_from_rows(monkeypatch: Any, rows: list[dict[str, Any]]) -> tuple[Call, ...]:
    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda _rt: SimpleNamespace(address="postgresql://u"))
    monkeypatch.setattr(cr, "read_tool_trace", lambda _dsn, **_kw: list(rows))
    monkeypatch.setattr(cr, "_trace_failures", lambda _dsn, **_kw: 0)
    return cr.collect_tool_trace_calls(SimpleNamespace())


def _in_process_error_row(code: str) -> dict[str, Any]:
    log = MemoryLog()
    door = InProcessDoor(WorldDoor(_AgentRuns({}), log, DictRoster({})))
    door.door.executor = _AgentRuns(door.pending)
    s = door.begin("run_sql", {"sql": "SELECT 1"})
    payload = _end_error_payload(s["id"], _DbErr("db err", sqlstate=code))
    door.end(s["id"], False, None, error=payload["error"], sqlstate=payload.get("sqlstate", ""))
    return log.rows()[0]


def test_agent_sqlstate_excluded_from_checks_while_readiness_still_reaches_world(monkeypatch: Any) -> None:
    for code in ("42704", "22023"):
        row = _in_process_error_row(code)
        assert row["sqlstate"] == code and logged_outcome(row) == "refused"
        calls = _calls_from_rows(monkeypatch, [row])
        assert calls[0].refused is True and calls[0].refusal_code == "world_rule"
        assert calls[0].sqlstate == code and calls[0].db_error is True
        assert _reached_world(calls[0]) is True
        assert answered(calls, "run_sql") == [] and succeeded(calls, "run_sql") == []

    # Infra (57P01), data-constraint (23505), and no-SQLSTATE connect errors match dev behavior.
    for code in ("57P01", "23505", ""):
        kept = _calls_from_rows(monkeypatch, [_in_process_error_row(code)])
        assert kept[0].sqlstate == code and kept[0].db_error is False
        assert len(answered(kept, "run_sql")) == 1 and _reached_world(kept[0]) is True


def test_is_agent_sqlstate_separates_agent_and_infra_classes() -> None:
    for code in ("42704", "42P01", "42501", "3F000", "22023"):
        assert is_agent_sqlstate(code) is True
    for code in (
        "08006", "22P02", "22001", "23505", "28000", "3D000", "40001",
        "53300", "54000", "55P03", "57P01", "58000", "XX000", "", "EPERM",
    ):
        assert is_agent_sqlstate(code) is False


def test_dev_behavior_unchanged_for_select_not_found_declined_and_write_only(monkeypatch: Any) -> None:
    def _wd(outcome: Executed, effect: str = "read", name: str = "run_sql") -> list[dict[str, Any]]:
        class _Exec:
            def run(self, _c: ToolCall) -> Executed:
                return outcome
        log = MemoryLog()
        WorldDoor(_Exec(), log, DictRoster({})).enter(ToolCall(action=name, name=name, arguments={}, effect=effect))
        return log.rows()

    ok_calls = _calls_from_rows(monkeypatch, _wd(Executed(200, {"rows": [{"n": 1}]})))
    assert ok_calls[0].ok is True and len(succeeded(ok_calls, "run_sql")) == 1
    nf_calls = _calls_from_rows(monkeypatch, _wd(Executed(404, None, error="not found")))
    assert len(answered(nf_calls, "run_sql")) == 1 and succeeded(nf_calls, "run_sql") == []
    dec_calls = _calls_from_rows(monkeypatch, _wd(Executed(403, None, error="card_declined")))
    assert len(answered(dec_calls, "run_sql")) == 1
    write_calls = _calls_from_rows(monkeypatch, _wd(Executed(200, {"updated": 1}), effect="write", name="update_row"))
    assert answered(write_calls, "run_sql") == [] and succeeded(write_calls, "run_sql") == []

    for call in (
        Call(name="lookup", arguments={}, result={"ok": False, "message": "No order"}, ok=True),
        Call(name="charge", arguments={}, result={"ok": False, "error": "card_declined"}, ok=True),
    ):
        assert answered([call], call.name) == [call] and succeeded([call], call.name) == [call]


def test_js_preload_node_behavior_extractor_parity_and_postgres_log() -> None:
    for exc, expected in (
        (_DbErr("a", sqlstate="42704"), "42704"),
        (_DbErr("b", pgcode="42p01"), "42P01"),
        (_DbErr("c", diag_code="28000"), "28000"),
        (Exception({"C": "42501"}), "42501"),
        (RuntimeError("role does not exist"), ""),
    ):
        assert exc_sqlstate(exc) == _exc_sqlstate(exc) == expected

    node = shutil.which("node")
    if node:
        js_src = render_js_door_preload()
        snip = js_src[js_src.index("function errorSqlstate") : js_src.index("function runAsyncThroughDoor")]
        script = (
            "function formatError(e){return String(e.message||e);}\n" + snip + "\n"
            "const pg=Object.assign(new Error('missing'),{code:'42P01',severity:'ERROR',routine:'parserOpenTable'});\n"
            "const ep=Object.assign(new Error('eperm'),{code:'EPERM'});\n"
            "const pi=Object.assign(new Error('epipe'),{code:'EPIPE'});\n"
            "console.log(JSON.stringify([endErrorBody('c1',pg).sqlstate||'',"
            "endErrorBody('c2',ep).sqlstate||'',endErrorBody('c3',pi).sqlstate||'']));"
        )
        assert json.loads(subprocess.check_output([node, "-e", script], text=True)) == ["42P01", "", ""]
    else:
        pytest.skip("node binary required for JS preload behavioral check")

    assert "sqlstate" in _CALL_COLUMNS and "sqlstate text" in _CALL_COLUMNS_DDL
    for col in _CALL_COLUMNS:
        assert f"ADD COLUMN IF NOT EXISTS {col} " in _TOOL_TRACE_DDL
    stored: list[tuple[list[str], tuple[Any, ...]]] = []

    class _Conn:
        def execute(self, sql: str, params: Any = None) -> Any:
            if sql.startswith("INSERT INTO public._alk_tool_trace("):
                cols = [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
                stored.append((cols, tuple(params)))
            elif sql.startswith("SELECT * FROM public._alk_tool_trace"):
                return SimpleNamespace(description=[(c,) for c in stored[0][0]], fetchall=lambda: [stored[0][1]])
            return SimpleNamespace(description=[], fetchall=lambda: [])

    pg_log = PostgresLog("postgresql://unused")
    pg_log._columns = set(_CALL_COLUMNS) | {
        "name", "arguments", "result", "ok", "error", "at", "outcome", "effect", "attribution",
    }

    @contextmanager
    def _fake_connect(**_kw: Any):
        yield _Conn()

    pg_log._connect = _fake_connect  # type: ignore[method-assign]
    pg_log.write({"name": "run_sql", "arguments": {}, "ok": False, "error": "err", "at": 1.0,
                  "actor_id": "agent", "outcome": "faulted", "sqlstate": "42704"})
    assert pg_log.rows()[0]["sqlstate"] == "42704"
