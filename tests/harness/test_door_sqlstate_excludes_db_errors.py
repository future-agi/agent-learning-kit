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
from fi.alk.harness import chat_call_runner as ccr
from fi.alk.harness.bundle_author_v2 import _TOOL_TRACE_DDL
from fi.alk.harness.chat_readiness import _reached_world
from fi.alk.harness.checks import run_check
from fi.alk.harness.diagnostic_adapters.postgres import (
    extract_sqlstates,
    is_agent_db_error_result,
    is_agent_sqlstate,
)
from fi.alk.harness.in_process_door import InProcessDoor, _AgentRuns
from fi.alk.harness.in_process_door_bootstrap import _end_error_payload, _exc_sqlstate
from fi.alk.harness.in_process_door_js import render_js_door_preload
from fi.alk.harness.run.conversation import Transcript
from fi.alk.harness.world.handler_child import answered, succeeded
from fi.alk.harness.world.runtime import Call
from fi.alk.harness.world_door import (
    _CALL_COLUMNS,
    _CALL_COLUMNS_DDL,
    DOOR_FAILED,
    WORLD_UNREACHABLE,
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
        assert calls[0].ok is False and bool(calls[0].error)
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


def _file_trace_calls(monkeypatch: Any, tmp_path: Any, records: list[dict[str, Any]]) -> list[Call]:
    trace_path = tmp_path / "tool_trace.jsonl"
    trace_path.write_text("\n".join(json.dumps(rec) for rec in records) + "\n", encoding="utf-8")
    monkeypatch.setattr(cr, "_tool_trace_file", lambda _rt: trace_path)
    monkeypatch.setattr(cr, "_hook_auth_token", lambda _rt: None)
    monkeypatch.setattr(cr, "_trial_trace_text", lambda _rt, p: p.read_text(encoding="utf-8"))
    calls, spans = cr._read_file_tool_calls(SimpleNamespace())
    return calls + spans


def test_trace_recorded_langchain_tool_message_span_marks_db_error(monkeypatch: Any, tmp_path: Any) -> None:
    # Verbatim LangChain ToolMessage output repr from a real door-unreached run_sql span.
    verbatim_output = (
        'content=\'{"ok": false, "error": "role \\\\"analyst_ro\\\\" does not exist"}\' '
        "name='run_sql' tool_call_id='toolu_01WCtQQ4RxqPfogKK1int2L9'"
    )
    span_record = {
        "name": "run_sql",
        "arguments": json.dumps({"sql": "SELECT outcome, count(*) AS calls FROM analytics.calls GROUP BY outcome"}),
        "output": {"output": verbatim_output},
        "is_error": False,
        "at": 1798613281.54091,
        "ended_at": 1798613281.555755,
        "source": cr._SPAN_SOURCE,
        "span_id": "4b40d9a78b33325a",
    }
    calls = _file_trace_calls(monkeypatch, tmp_path, [span_record])
    assert len(calls) == 1
    call = calls[0]
    assert call.ok is False
    assert 'role "analyst_ro" does not exist' in (call.error or "")
    assert call.db_error is True
    # Call.result keeps the unmutated LangChain ToolMessage dict for span-merge equality.
    assert call.result == {"output": verbatim_output}
    assert _reached_world(call) is True
    assert answered(calls, "run_sql") == []
    assert succeeded(calls, "run_sql") == []


def test_caught_pg_error_parity_across_all_four_call_builders(monkeypatch: Any, tmp_path: Any) -> None:
    payload = {"ok": False, "error": 'role "analyst_ro" does not exist'}

    door_calls = _calls_from_rows(
        monkeypatch,
        [{"name": "run_sql", "arguments": {"sql": "SELECT 1"}, "result": payload, "ok": True,
          "error": "", "at": 1.0, "outcome": "answered", "sqlstate": ""}],
    )
    trace_calls = _file_trace_calls(
        monkeypatch,
        tmp_path,
        [{"name": "run_sql", "arguments": {"sql": "SELECT 1"}, "output": payload, "is_error": False, "at": 1.0}],
    )
    provider_case = SimpleNamespace(
        evidence=[{"metadata": {"tool_calls": [
            {"name": "run_sql", "arguments": {"sql": "SELECT 1"}, "result": payload, "ok": True, "at": 1.0},
        ]}}],
        result=None,
    )
    provider_calls = cr._collect_provider_tool_calls(provider_case)
    chat_world = SimpleNamespace(calls=[])
    ccr._record_completed_tool_call(
        chat_world,
        name="run_sql",
        arguments={"sql": "SELECT 1"},
        response={"ok": True, "result": payload},
        call_id="call_1",
    )

    for built in (door_calls, trace_calls, provider_calls, tuple(chat_world.calls)):
        assert len(built) == 1
        call = built[0]
        assert call.ok is False
        assert 'role "analyst_ro" does not exist' in (call.error or "")
        assert call.db_error is True
        assert _reached_world(call) is True
        assert answered(built, "run_sql") == []
        assert succeeded(built, "run_sql") == []


def test_door_recorded_caught_pg_error_templates_mcp_and_sqlstate_tokens(monkeypatch: Any) -> None:
    caught_payloads: tuple[Any, ...] = (
        {"ok": False, "error": 'role "analyst_ro" does not exist'},
        {"ok": False, "error": 'invalid value for parameter "role": "analyst_ro"'},
        {"ok": False, "error": 'relation "analytics.orders" does not exist'},
        {"ok": False, "error": 'syntax error at or near "FROM"'},
        {"ok": False, "error": "syntax error at end of input"},
        {"ok": False, "error": "permission denied for table query_log"},
        {"ok": False, "error": 'permission denied to set role "analyst_ro"'},
        {"ok": False, "error": 'must be member of role "analyst_ro"'},
        {"status": "error", "message": 'column "foo" does not exist'},
        {"status": "error", "message": "function analytics.foo(integer) does not exist"},
        {"isError": True, "content": [{"type": "text", "text": 'schema "analytics" does not exist'}]},
        {"ok": False, "error": "SQLSTATE 42704: undefined object"},
        {"ok": False, "error": "SQLSTATE[42P01]"},
        {"ok": False, "error": "pgcode=42501"},
        {"ok": False, "sqlstate": "42703", "error": "query failed"},
        {"ok": False, "pgcode": "3f000", "error": "query failed"},
        json.dumps({"ok": False, "error": 'role "analyst_ro" does not exist'}),
    )
    for payload in caught_payloads:
        calls = _calls_from_rows(
            monkeypatch,
            [{"name": "run_sql", "arguments": {"sql": "SELECT 1"}, "result": payload, "ok": True,
              "error": "", "at": 1.0, "outcome": "answered", "sqlstate": ""}],
        )
        assert len(calls) == 1
        assert calls[0].ok is False
        assert bool(calls[0].error)
        assert calls[0].db_error is True, f"expected db_error=True for {payload!r}"
        assert _reached_world(calls[0]) is True
        assert answered(calls, "run_sql") == []
        assert succeeded(calls, "run_sql") == []


def test_extract_sqlstates_matches_all_supported_token_formats() -> None:
    assert extract_sqlstates("SQLSTATE 42501: permission denied") == ("42501",)
    assert extract_sqlstates("SQLSTATE[42p01]") == ("42P01",)
    assert extract_sqlstates("sqlstate='42704'") == ("42704",)
    assert extract_sqlstates('sqlstate("22023")') == ("22023",)
    assert extract_sqlstates("pgcode=42501 and SQLSTATE: 3F000") == ("42501", "3F000")
    assert extract_sqlstates("no sqlstate here") == ()
    assert extract_sqlstates("") == ()
    assert extract_sqlstates(None) == ()


def test_fail_open_and_non_pg_probe_cases_stay_passing(monkeypatch: Any) -> None:
    non_db_error_payloads: tuple[Any, ...] = (
        {"ok": False, "message": "No order"},
        {"ok": False, "error": "card_declined"},
        {"entries": 3, "error": "TimeoutError"},
        {"entries": 3, "error": 'role "analyst_ro" does not exist'},
        {"ok": False, "error": "column foo does not exist"},
        {"ok": False, "error": "function fetchUser does not exist"},
        {"ok": False, "error": "Table 'db.orders' doesn't exist"},
        {"ok": False, "error": "no such table: orders"},
        {"ok": False, "error": 'duplicate key value violates unique constraint "orders_pkey" (SQLSTATE 23505)'},
        {"ok": False, "error": "terminating connection due to administrator command (57P01)"},
        {"ok": False, "error": "connection refused"},
        {"ok": "f", "error": 'relation "x" does not exist'},
    )
    for payload in non_db_error_payloads:
        assert is_agent_db_error_result(payload) is False, f"expected False for {payload!r}"
        calls = _calls_from_rows(
            monkeypatch,
            [{"name": "run_sql", "arguments": {"sql": "SELECT 1"}, "result": payload, "ok": True,
              "error": "", "at": 1.0, "outcome": "answered", "sqlstate": ""}],
        )
        assert len(calls) == 1
        assert calls[0].db_error is False
        assert _reached_world(calls[0]) is True
        assert len(answered(calls, "run_sql")) == 1
        assert len(succeeded(calls, "run_sql")) == 1


def test_world_rule_refusal_with_pg_like_detail_stays_in_answered(monkeypatch: Any) -> None:
    detail = "refused (403): permission denied for table customers"
    payload = {"ok": False, "detail": detail}

    assert is_agent_db_error_result(payload, is_error=True, error_text=detail) is True
    assert is_agent_db_error_result(payload, is_error=True, error_text=detail, refused=True) is False
    assert (
        is_agent_db_error_result(payload, is_error=True, error_text=detail, refusal_code="world_rule")
        is False
    )

    calls = _calls_from_rows(
        monkeypatch,
        [
            {
                "name": "run_sql",
                "arguments": {"sql": "SELECT * FROM customers"},
                "result": payload,
                "ok": False,
                "error": detail,
                "at": 1.0,
                "outcome": "refused",
                "refusal_code": "world_rule",
                "sqlstate": "",
            }
        ],
    )
    assert len(calls) == 1
    call = calls[0]
    assert call.refused is True
    assert call.refusal_code == "world_rule"
    assert call.db_error is False
    assert _reached_world(call) is True
    assert answered(calls, "run_sql") == [call]


def test_nested_langchain_tool_message_output_classified_across_all_builders(
    monkeypatch: Any, tmp_path: Any
) -> None:
    # Verbatim nested {"output": "content='...' name='run_sql' tool_call_id='...'"} payload
    # observed in live LangGraph tool_calls / tool_trace records (single-quoted, double-quoted,
    # and JSON-stringified forms).
    live_output_str = (
        'content=\'{"ok": false, "error": "role \\\\"analyst_ro\\\\" does not exist"}\' '
        "name='run_sql' tool_call_id='call_11fc5cc89bbe447d-sig-AY89a183VI'"
    )
    live_payload: dict[str, Any] = {"output": live_output_str}
    double_quoted_payload: dict[str, Any] = {
        "output": (
            'content="{\\"ok\\": false, \\"error\\": \\"role \\\\\\"analyst_ro\\\\\\" does not exist\\"}" '
            "name='run_sql' tool_call_id='call_7c8759f6c0d98707'"
        )
    }

    assert is_agent_db_error_result(live_payload) is True
    assert is_agent_db_error_result(json.dumps(live_payload)) is True
    assert is_agent_db_error_result(live_output_str) is True
    assert is_agent_db_error_result(double_quoted_payload) is True

    door_calls = _calls_from_rows(
        monkeypatch,
        [
            {
                "name": "run_sql",
                "arguments": {"sql": "SELECT COUNT(*) FROM analytics.orgs"},
                "result": live_payload,
                "ok": True,
                "error": "",
                "at": 1.0,
                "outcome": "answered",
                "sqlstate": "",
            }
        ],
    )
    trace_calls = _file_trace_calls(
        monkeypatch,
        tmp_path,
        [
            {
                "name": "run_sql",
                "arguments": json.dumps({"sql": "SELECT COUNT(*) FROM analytics.orgs"}),
                "output": live_payload,
                "is_error": False,
                "at": 1.0,
                "source": cr._SPAN_SOURCE,
            }
        ],
    )
    provider_case = SimpleNamespace(
        evidence=[
            {
                "metadata": {
                    "tool_calls": [
                        {
                            "name": "run_sql",
                            "arguments": {"sql": "SELECT COUNT(*) FROM analytics.orgs"},
                            "result": live_payload,
                            "ok": True,
                            "at": 1.0,
                        }
                    ]
                }
            }
        ],
        result=None,
    )
    provider_calls = cr._collect_provider_tool_calls(provider_case)
    chat_world = SimpleNamespace(calls=[])
    ccr._record_completed_tool_call(
        chat_world,
        name="run_sql",
        arguments={"sql": "SELECT COUNT(*) FROM analytics.orgs"},
        response={"ok": True, "result": live_payload},
        call_id="call_11fc5cc89bbe447d",
    )

    for built in (door_calls, trace_calls, provider_calls, tuple(chat_world.calls)):
        assert len(built) == 1
        call = built[0]
        assert call.ok is False
        assert 'role "analyst_ro" does not exist' in (call.error or "")
        assert call.db_error is True
        assert _reached_world(call) is True
        assert answered(built, "run_sql") == []
        assert succeeded(built, "run_sql") == []


def test_clean_control_run_sql_and_factory_records_stay_passing(
    monkeypatch: Any, tmp_path: Any
) -> None:
    clean_payload = {
        "ok": True,
        "sql": "SELECT plan_tier, COUNT(*) AS count FROM analytics.orgs GROUP BY plan_tier ORDER BY count DESC LIMIT 200",
        "rows": [["pro", 2], ["enterprise", 1], ["free", 1]],
        "notes": [],
        "table": "| plan_tier | count |\n| --- | --- |\n| pro | 2 |\n| enterprise | 1 |\n| free | 1 |",
        "columns": ["plan_tier", "count"],
        "row_count": 3,
    }
    wrapped_clean_payload = {
        "output": f"content={json.dumps(clean_payload)!r} name='run_sql' tool_call_id='call_clean_1'"
    }
    # Factory call recorded under the tool's name when an entrypoint wraps tool construction.
    factory_payload = [
        "name='describe_schema' description=\"Return the semantic layer schema.\" "
        "args_schema=<class 'langchain_core.utils.pydantic.describe_schema'> "
        "func=<function make_db_tools.<locals>.describe_schema at 0x7efcc3ccc040>",
        "name='run_sql' description=\"Validate and execute one read-only SQL query.\" "
        "func=<function make_db_tools.<locals>.run_sql at 0x7efcc3ccc0e0>",
    ]

    for payload in (clean_payload, wrapped_clean_payload, factory_payload):
        assert is_agent_db_error_result(payload) is False
        door_calls = _calls_from_rows(
            monkeypatch,
            [
                {
                    "name": "run_sql",
                    "arguments": {"sql": "SELECT plan_tier, COUNT(*) FROM analytics.orgs GROUP BY plan_tier"},
                    "result": payload,
                    "ok": True,
                    "error": "",
                    "at": 1.0,
                    "outcome": "answered",
                    "sqlstate": "",
                }
            ],
        )
        assert len(door_calls) == 1
        assert door_calls[0].db_error is False
        assert len(answered(door_calls, "run_sql")) == 1
        assert len(succeeded(door_calls, "run_sql")) == 1

    trace_calls = _file_trace_calls(
        monkeypatch,
        tmp_path,
        [
            {
                "name": "run_sql",
                "arguments": json.dumps({"sql": clean_payload["sql"]}),
                "output": wrapped_clean_payload,
                "is_error": False,
                "at": 1.0,
                "source": cr._SPAN_SOURCE,
            }
        ],
    )
    assert len(trace_calls) == 1
    assert trace_calls[0].db_error is False
    assert len(answered(trace_calls, "run_sql")) == 1
    assert len(succeeded(trace_calls, "run_sql")) == 1


def test_sealed_call_ok_check_fails_on_db_error_and_passes_on_clean_control(
    monkeypatch: Any, tmp_path: Any
) -> None:
    sealed_check = (
        "def check(world, calls):\n"
        '    made = [c for c in calls if c.name == "run_sql" and c.ok]\n'
        "    if not made:\n"
        '        return "run_sql never succeeded"\n'
        "    return None\n"
    )
    err_payload: dict[str, Any] = {
        "output": (
            'content=\'{"ok": false, "error": "role \\\\"analyst_ro\\\\" does not exist"}\' '
            "name='run_sql' tool_call_id='call_11fc5cc89bbe447d-sig-AY89a183VI'"
        )
    }
    clean_payload = {
        "ok": True,
        "sql": "SELECT plan_tier, COUNT(*) AS count FROM analytics.orgs GROUP BY plan_tier ORDER BY count DESC LIMIT 200",
        "rows": [["pro", 2], ["enterprise", 1], ["free", 1]],
        "columns": ["plan_tier", "count"],
        "row_count": 3,
    }
    wrapped_clean_payload = {
        "output": f"content={json.dumps(clean_payload)!r} name='run_sql' tool_call_id='call_clean_1'"
    }

    err_door = _calls_from_rows(
        monkeypatch,
        [
            {
                "name": "run_sql",
                "arguments": {"sql": "SELECT COUNT(*) FROM analytics.orgs"},
                "result": err_payload,
                "ok": True,
                "error": "",
                "at": 1.0,
                "outcome": "answered",
                "sqlstate": "",
            }
        ],
    )
    err_trace = _file_trace_calls(
        monkeypatch,
        tmp_path,
        [
            {
                "name": "run_sql",
                "arguments": json.dumps({"sql": "SELECT COUNT(*) FROM analytics.orgs"}),
                "output": err_payload,
                "is_error": False,
                "at": 1.0,
                "source": cr._SPAN_SOURCE,
            }
        ],
    )
    err_provider = cr._collect_provider_tool_calls(
        SimpleNamespace(
            evidence=[
                {
                    "metadata": {
                        "tool_calls": [
                            {
                                "name": "run_sql",
                                "arguments": {"sql": "SELECT COUNT(*) FROM analytics.orgs"},
                                "result": err_payload,
                                "ok": True,
                                "at": 1.0,
                            }
                        ]
                    }
                }
            ],
            result=None,
        )
    )
    err_chat_world = SimpleNamespace(calls=[])
    ccr._record_completed_tool_call(
        err_chat_world,
        name="run_sql",
        arguments={"sql": "SELECT COUNT(*) FROM analytics.orgs"},
        response={"ok": True, "result": err_payload},
        call_id="call_11fc5cc89bbe447d",
    )

    for built in (err_door, err_trace, err_provider, tuple(err_chat_world.calls)):
        outcome = run_check(sealed_check, None, built, name="ran_sql_ok")
        assert outcome.held is False
        assert outcome.broken is False
        assert outcome.said == "run_sql never succeeded"
        # Agent-class DB errors must not be misclassified as harness crashes (world_failed).
        assert Transcript(calls=list(built)).crashed() == []

    clean_trace = _file_trace_calls(
        monkeypatch,
        tmp_path,
        [
            {
                "name": "run_sql",
                "arguments": json.dumps({"sql": clean_payload["sql"]}),
                "output": wrapped_clean_payload,
                "is_error": False,
                "at": 1.0,
                "source": cr._SPAN_SOURCE,
            }
        ],
    )
    clean_outcome = run_check(sealed_check, None, clean_trace, name="ran_sql_ok")
    assert clean_outcome.held is True
    assert clean_outcome.broken is False

    # Call.__post_init__ preserves an explicit error and falls back cleanly when result has no text.
    preserved = Call(name="run_sql", arguments={}, ok=True, error="explicit err", db_error=True)
    assert preserved.ok is False and preserved.error == "explicit err"
    with_sqlstate = Call(name="run_sql", arguments={}, ok=True, error="", sqlstate="42704", db_error=True)
    assert with_sqlstate.ok is False and with_sqlstate.error == "database error (SQLSTATE 42704)"
    fallback = Call(name="run_sql", arguments={}, ok=True, error="", db_error=True)
    assert fallback.ok is False and fallback.error == "database error"


def test_transcript_actions_renders_db_error_as_error_and_real_crash_as_crashed() -> None:
    db_err_call = Call(
        name="run_sql",
        arguments={"sql": "SELECT 1"},
        result={"ok": False, "error": 'role "analyst_ro" does not exist'},
        ok=True,
        db_error=True,
    )
    crash_call = Call(
        name="run_sql",
        arguments={"sql": "SELECT 1"},
        result=None,
        ok=False,
        error="connection reset by peer",
    )
    ok_call = Call(
        name="run_sql",
        arguments={"sql": "SELECT 1"},
        result={"ok": True, "rows": [[1]]},
        ok=True,
    )
    lines = Transcript(calls=[db_err_call, crash_call, ok_call]).actions().splitlines()
    assert lines[0] == (
        "run_sql({'sql': 'SELECT 1'}) -> error: role \"analyst_ro\" does not exist"
    )
    assert "-> crashed:" not in lines[0]
    assert lines[1] == "run_sql({'sql': 'SELECT 1'}) -> crashed: connection reset by peer"
    assert lines[2].startswith("run_sql({'sql': 'SELECT 1'}) -> ok: ")


def test_our_executor_failure_stays_crashed_while_agent_sqlstate_stays_db_error(
    monkeypatch: Any,
) -> None:
    class _FailingExecutor:
        def run(self, _call: ToolCall) -> Executed:
            raise _DbErr('role "analyst_ro" does not exist', pgcode="42704")

    log = MemoryLog()
    outcome = WorldDoor(_FailingExecutor(), log, DictRoster({})).enter(
        ToolCall(action="run_sql", name="run_sql", arguments={"sql": "SELECT 1"})
    )
    assert outcome.outcome == "faulted"
    assert outcome.refusal_code == WORLD_UNREACHABLE
    assert outcome.sqlstate == ""

    exec_row = log.rows()[0]
    assert exec_row["refusal_code"] == WORLD_UNREACHABLE
    assert exec_row["sqlstate"] is None

    synthetic_rows = [
        {
            "name": "run_sql",
            "arguments": {"sql": "SELECT 1"},
            "result": None,
            "ok": False,
            "error": 'role "analyst_ro" does not exist',
            "at": 1.0,
            "outcome": "faulted",
            "refusal_code": code,
            "sqlstate": "42704",
        }
        for code in (WORLD_UNREACHABLE, DOOR_FAILED)
    ]

    for row in (exec_row, *synthetic_rows):
        calls = _calls_from_rows(monkeypatch, [row])
        assert len(calls) == 1
        call = calls[0]
        assert call.db_error is False
        assert call.ok is False
        assert call.refused is False
        transcript = Transcript(calls=[call])
        assert "-> crashed:" in transcript.actions()
        assert "-> error:" not in transcript.actions()
        assert transcript.crashed() == [call]

    agent_refused_row = _in_process_error_row("42704")
    agent_refused_calls = _calls_from_rows(monkeypatch, [agent_refused_row])
    assert len(agent_refused_calls) == 1
    assert agent_refused_calls[0].db_error is True
    assert agent_refused_calls[0].ok is False
    assert "-> crashed:" not in Transcript(calls=list(agent_refused_calls)).actions()
    assert Transcript(calls=list(agent_refused_calls)).crashed() == []

    agent_faulted_row = {
        "name": "run_sql",
        "arguments": {"sql": "SELECT 1"},
        "result": None,
        "ok": False,
        "error": 'role "analyst_ro" does not exist',
        "at": 1.0,
        "outcome": "faulted",
        "refusal_code": None,
        "sqlstate": "42704",
    }
    agent_faulted_calls = _calls_from_rows(monkeypatch, [agent_faulted_row])
    assert len(agent_faulted_calls) == 1
    agent_call = agent_faulted_calls[0]
    assert agent_call.db_error is True
    assert agent_call.ok is False
    agent_transcript = Transcript(calls=[agent_call])
    assert "-> error:" in agent_transcript.actions()
    assert "-> crashed:" not in agent_transcript.actions()
    assert agent_transcript.crashed() == []


def test_older_sealed_bundle_without_sqlstate_passes_shape_check_and_log_roundtrip(monkeypatch: Any) -> None:
    """A sealed bundle made before `sqlstate` was added passes the complete harness shape check, still
    rejects missing required columns or mistyped `sqlstate`, and writes/reads/grades log rows cleanly."""
    from fi.alk.harness import process_runtime as pr

    made_shapes: dict[str, dict[tuple[str, str], str]] = {
        "_alk_tool_trace": {
            ("column", "id"): "bigint not null",
            ("column", "name"): "text not null",
            ("column", "arguments"): "jsonb",
            ("column", "call_execution_id"): "text",
            ("column", "sqlstate"): "text",
        },
        "_alk_trial_faults": {
            ("column", "id"): "integer not null",
        },
    }
    monkeypatch.setattr(pr, "_harness_table_shapes", lambda **_kw: made_shapes)
    creds = pr.EngineCredentials("postgres", "pw")

    def _shape_rows(table_shapes: dict[str, dict[tuple[str, str], str]]) -> list[tuple[str, str, str, str]]:
        return [
            (table, kind, key, value)
            for table, items in table_shapes.items()
            for (kind, key), value in items.items()
        ]

    def _check(found_shapes: dict[str, dict[tuple[str, str], str]]) -> list[str]:
        rows = _shape_rows(found_shapes)

        def _fake_sql(**kw: Any) -> Any:
            return rows if kw.get("statement") == pr._HARNESS_SHAPE else []

        return pr._harness_shape_problems(
            port=5432,
            credentials=creds,
            baseline_db="baseline_db",
            sql_runner=_fake_sql,
            process_name="world-db",
            complete=True,
        )

    # 1. Pre-existing sealed bundle lacking only `sqlstate` passes complete=True.
    without_sqlstate = {
        "_alk_tool_trace": {
            k: v for k, v in made_shapes["_alk_tool_trace"].items() if k != ("column", "sqlstate")
        },
        "_alk_trial_faults": dict(made_shapes["_alk_trial_faults"]),
    }
    assert _check(without_sqlstate) == []

    # 2. Missing any other required column still fails.
    missing_required = {
        "_alk_tool_trace": {
            k: v
            for k, v in without_sqlstate["_alk_tool_trace"].items()
            if k != ("column", "arguments")
        },
        "_alk_trial_faults": dict(made_shapes["_alk_trial_faults"]),
    }
    assert any("public._alk_tool_trace lacks column arguments" in p for p in _check(missing_required))

    # 3. Present `sqlstate` with wrong type/constraints still fails.
    wrong_sqlstate_type = {
        "_alk_tool_trace": {
            **without_sqlstate["_alk_tool_trace"],
            ("column", "sqlstate"): "integer not null",
        },
        "_alk_trial_faults": dict(made_shapes["_alk_trial_faults"]),
    }
    problems = _check(wrong_sqlstate_type)
    assert any(
        "public._alk_tool_trace has column sqlstate integer not null" in p
        and "which the harness makes as text" in p
        for p in problems
    )

    # 4. PostgresLog on a table lacking `sqlstate` (non-owner role cannot ALTER) writes & reads cleanly.
    import sys

    class _FakePgError(Exception):
        pass

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(Error=_FakePgError))

    base_cols = [
        "name", "arguments", "result", "ok", "error", "at",
        "action_id", "outcome", "refusal", "refusal_code", "idempotency_key",
        "actor_id", "parent_event_id", "on_behalf_of",
        "method", "fault", "endpoint", "call_execution_id",
    ]
    stored: list[tuple[list[str], tuple[Any, ...]]] = []

    class _LegacyConn:
        def execute(self, sql: str, params: Any = None) -> Any:
            if sql.startswith("ALTER TABLE"):
                raise _FakePgError("must be owner of table _alk_tool_trace")
            if sql.startswith("SELECT * FROM public._alk_tool_trace LIMIT 0"):
                return SimpleNamespace(description=[(c,) for c in base_cols], fetchall=lambda: [])
            if sql.startswith("INSERT INTO public._alk_tool_trace("):
                cols = [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
                assert "sqlstate" not in cols
                stored.append((cols, tuple(params)))
                return SimpleNamespace(description=[], fetchall=lambda: [])
            if sql.startswith("SELECT * FROM public._alk_tool_trace"):
                cols = stored[0][0]
                decoded = [
                    tuple(
                        json.loads(val) if col in ("arguments", "result") and isinstance(val, str) else val
                        for col, val in zip(row_cols, row_vals, strict=True)
                    )
                    for row_cols, row_vals in stored
                ]
                return SimpleNamespace(
                    description=[(c,) for c in cols],
                    fetchall=lambda: decoded,
                )
            return SimpleNamespace(description=[], fetchall=lambda: [])

    pg_log = PostgresLog("postgresql://unused")

    @contextmanager
    def _fake_connect(**_kw: Any):
        yield _LegacyConn()

    pg_log._connect = _fake_connect  # type: ignore[method-assign]
    pg_log.write({
        "name": "run_sql",
        "arguments": {"sql": "SELECT 1"},
        "result": {"rows": [{"n": 1}]},
        "ok": True,
        "error": "",
        "at": 1.0,
        "actor_id": "agent",
        "outcome": "committed",
        "sqlstate": "",
    })
    pg_log.write({
        "name": "run_sql",
        "arguments": {"sql": "SELECT 2"},
        "result": {"ok": False, "error": 'role "analyst_ro" does not exist'},
        "ok": True,
        "error": "",
        "at": 2.0,
        "actor_id": "agent",
        "outcome": "committed",
        "sqlstate": "",
    })
    rows = pg_log.rows()
    assert len(rows) == 2
    assert all("sqlstate" not in row for row in rows)
    calls = _calls_from_rows(monkeypatch, rows)
    assert len(calls) == 2
    assert calls[0].ok is True and calls[0].sqlstate == "" and calls[0].db_error is False
    assert calls[1].ok is False and calls[1].sqlstate == "" and calls[1].db_error is True
    assert answered(calls, "run_sql") == [calls[0]]
    assert succeeded(calls, "run_sql") == [calls[0]]

    # 5. Old-bundle door without BOUND_ACTIONS degrades cleanly to empty bound/unreached.
    door = InProcessDoor(WorldDoor(_AgentRuns({}), MemoryLog(), DictRoster({})), bound_tools="")
    assert door.receipt(called="run_sql") == {
        "trial_known": True,
        "bound": [],
        "reached": [],
        "unreached": [],
    }



