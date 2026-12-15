"""Per-call execution id stamping, scoped reads/clears, and backwards compatibility."""

from __future__ import annotations

import asyncio
from collections import namedtuple
import dataclasses
import importlib.util
import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib import request as urllib_request

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness import hosted_agent
from fi.alk.harness import in_process_door
from fi.alk.harness import in_process_door_bootstrap
from fi.alk.harness import mcp_toolbox_adapter
from fi.alk.harness import release_tool_server
from fi.alk.harness import request_binding
from fi.alk.harness import retell_chat_call_runner as retell
from fi.alk.harness import site_server
from fi.alk.harness import tool_evidence
from fi.alk.harness import tool_trace_proxy
from fi.alk.harness.bundle_author_v2 import _TOOL_TRACE_DDL
from fi.alk.harness.bundle_v2 import EvidenceSeam
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.outbound import ArtifactKind
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.conversation import Exchange, FINISHED, Transcript
from fi.alk.harness.world.handle import HostedWorld
from fi.alk.harness.world.runtime import Call, trace_row
from fi.alk.harness.world_door import (
    AGENT,
    CALL_EXECUTION_ID_HEADER,
    DictRoster,
    Executed,
    HttpExecutor,
    MemoryLog,
    PostgresLog,
    Routed,
    ToolCall,
    WorldDoor,
    _CALL_COLUMNS,
    _CALL_COLUMNS_DDL,
)
from fi.alk.harness.world_tools import WorldTools
from fi.simulate.agent.wrapper import AgentResponse
from fi.simulate.artifacts import ArtifactManifest
from fi.simulate.runtime.report import SimulationReport, SimulationTestCaseResult
from fi.simulate.runtime.run import RunStatus, TestCaseStatus as CaseStatus
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements
from fi.simulate.simulation.models import Persona as SimPersona
from fi.simulate.simulation.models import TestCaseResult as SimTestCaseResult


class _UndefinedColumn(Exception):
    sqlstate = "42703"


_Column = namedtuple("_Column", ["name"])


class _InMemoryTraceDB:
    """Thread-safe in-memory stand-in for psycopg against public._alk_tool_trace."""

    def __init__(
        self,
        *,
        has_call_execution_id: bool = True,
        has_trace_failures: bool = False,
        has_trace_failures_call_execution_id: bool | None = None,
    ) -> None:
        self.has_call_execution_id = has_call_execution_id
        self.has_trace_failures = has_trace_failures
        self.has_trace_failures_call_execution_id = (
            has_call_execution_id
            if has_trace_failures_call_execution_id is None
            else has_trace_failures_call_execution_id
        )
        self.columns: list[str] = [
            "id",
            "name",
            "action",
            "arguments",
            "result",
            "ok",
            "error",
            "at",
            "action_id",
            "outcome",
            "refusal",
            "refusal_code",
            "idempotency_key",
            "actor_id",
            "parent_event_id",
            "on_behalf_of",
            "worker_id",
            "agent_tool",
            "provider_call_id",
            "tool_call_id",
            "status",
            "effect",
            "attribution",
            "method",
            "fault",
            "endpoint",
            *(["call_execution_id"] if has_call_execution_id else []),
        ]
        self.failure_columns: list[str] = [
            "id",
            "agent_tool",
            "provider_call_id",
            "tool_call_id",
            "error",
            "at",
            *(["call_execution_id"] if self.has_trace_failures_call_execution_id else []),
        ]
        self.rows: list[dict[str, Any]] = []
        self.trace_failures: list[dict[str, Any]] = []
        self.action_keys: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.next_id = 1
        self.refuse_alter = not has_call_execution_id

    def module(self) -> Any:
        db = self

        class _Errors:
            UndefinedColumn = _UndefinedColumn

        class _Cursor:
            def __init__(self, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
                self.description = [_Column(name) for name in columns]
                self._rows = rows

            def fetchall(self) -> list[tuple[Any, ...]]:
                return list(self._rows)

            def fetchone(self) -> tuple[Any, ...] | None:
                return self._rows[0] if self._rows else None

        class _Connection:
            autocommit = True

            def __enter__(self) -> "_Connection":
                return self

            def __exit__(self, *_exc: Any) -> bool:
                return False

            def execute(self, statement: str, params: Any = None) -> _Cursor:
                sql_text = " ".join(statement.strip().split())
                upper = sql_text.upper()
                with db.lock:
                    if upper.startswith("ALTER TABLE"):
                        if db.refuse_alter:
                            raise _PsycopgError("must be owner of table _alk_tool_trace")
                        if "CALL_EXECUTION_ID" in upper and "call_execution_id" not in db.columns:
                            db.columns.append("call_execution_id")
                            db.has_call_execution_id = True
                        return _Cursor([], [])
                    if upper.startswith("DO $$"):
                        if "DELETE FROM PUBLIC._ALK_ACTION_KEYS" in upper:
                            db.action_keys.clear()
                        if "DELETE FROM PUBLIC._ALK_TRACE_FAILURES" in upper:
                            db.trace_failures.clear()
                        return _Cursor([], [])
                    if "TO_REGCLASS" in upper:
                        if "_ALK_TRACE_FAILURES" in upper:
                            return _Cursor(["present"], [(db.has_trace_failures,)])
                        return _Cursor(["present"], [(False,)])
                    if upper.startswith("SELECT * FROM") and "LIMIT 0" in upper:
                        if "_ALK_TRACE_FAILURES" in upper:
                            return _Cursor(db.failure_columns, [])
                        return _Cursor(db.columns, [])
                    if upper.startswith("SELECT COUNT(*) FROM"):
                        is_failures = "_ALK_TRACE_FAILURES" in upper
                        target_rows = db.trace_failures if is_failures else db.rows
                        has_col = "call_execution_id" in (
                            db.failure_columns if is_failures else db.columns
                        )
                        if "WHERE CALL_EXECUTION_ID = %S OR CALL_EXECUTION_ID IS NULL" in upper:
                            if not has_col:
                                raise _UndefinedColumn('column "call_execution_id" does not exist')
                            target_id = params[0]
                            count = sum(
                                1
                                for row in target_rows
                                if row.get("call_execution_id") in (target_id, None)
                            )
                        elif "WHERE CALL_EXECUTION_ID = %S" in upper:
                            if not has_col:
                                raise _UndefinedColumn('column "call_execution_id" does not exist')
                            target_id = params[0]
                            count = sum(
                                1
                                for row in target_rows
                                if row.get("call_execution_id") == target_id
                            )
                        else:
                            count = len(target_rows)
                        return _Cursor(["count"], [(count,)])
                    if upper.startswith("INSERT INTO"):
                        col_block = sql_text[sql_text.index("(") + 1 : sql_text.index(")")]
                        insert_cols = [part.strip() for part in col_block.split(",")]
                        for col in insert_cols:
                            if col not in db.columns:
                                raise _UndefinedColumn(f'column "{col}" does not exist')
                        record = {col: None for col in db.columns}
                        record["id"] = db.next_id
                        db.next_id += 1
                        for col, value in zip(insert_cols, params or (), strict=True):
                            if col in ("arguments", "result", "fault") and isinstance(value, str):
                                try:
                                    record[col] = json.loads(value)
                                except ValueError:
                                    record[col] = value
                            else:
                                record[col] = value
                        db.rows.append(record)
                        return _Cursor([], [])
                    if upper.startswith("DELETE FROM"):
                        is_failures = "_ALK_TRACE_FAILURES" in upper
                        has_col = "call_execution_id" in (
                            db.failure_columns if is_failures else db.columns
                        )
                        target_rows = db.trace_failures if is_failures else db.rows
                        if "WHERE CALL_EXECUTION_ID = %S OR CALL_EXECUTION_ID IS NULL" in upper:
                            if not has_col:
                                raise _UndefinedColumn('column "call_execution_id" does not exist')
                            target_id = params[0]
                            remaining = [
                                row
                                for row in target_rows
                                if row.get("call_execution_id") not in (target_id, None)
                            ]
                            if is_failures:
                                db.trace_failures = remaining
                            else:
                                db.rows = remaining
                        elif "WHERE CALL_EXECUTION_ID = %S" in upper:
                            if not has_col:
                                raise _UndefinedColumn('column "call_execution_id" does not exist')
                            target_id = params[0]
                            remaining = [
                                row
                                for row in target_rows
                                if row.get("call_execution_id") != target_id
                            ]
                            if is_failures:
                                db.trace_failures = remaining
                            else:
                                db.rows = remaining
                        else:
                            target_rows.clear()
                        return _Cursor([], [])
                    if upper.startswith("SELECT * FROM"):
                        if "WHERE CALL_EXECUTION_ID = %S OR CALL_EXECUTION_ID IS NULL" in upper:
                            if not db.has_call_execution_id:
                                raise _UndefinedColumn('column "call_execution_id" does not exist')
                            target_id = params[0]
                            selected = [
                                row
                                for row in db.rows
                                if row.get("call_execution_id") in (target_id, None)
                            ]
                        elif "WHERE CALL_EXECUTION_ID = %S" in upper:
                            if not db.has_call_execution_id:
                                raise _UndefinedColumn('column "call_execution_id" does not exist')
                            target_id = params[0]
                            selected = [
                                row
                                for row in db.rows
                                if row.get("call_execution_id") == target_id
                            ]
                        else:
                            selected = list(db.rows)
                        selected.sort(key=lambda item: float(item.get("at") or 0.0))
                        tuples = [
                            tuple(row.get(col) for col in db.columns) for row in selected
                        ]
                        return _Cursor(db.columns, tuples)
                    return _Cursor([], [])

        class _PsycopgError(Exception):
            pass

        class _Psycopg:
            Error = _PsycopgError
            errors = _Errors

            @staticmethod
            def connect(_dsn: str, **_kwargs: Any) -> _Connection:
                return _Connection()

        return _Psycopg


def _runtime(
    *,
    dsn: str = "postgresql://harness:pw@localhost:5432/w0",
    metadata: dict[str, Any] | None = None,
    endpoints: dict[str, RuntimeEndpoint] | None = None,
) -> EnvironmentRuntime:
    resolved_endpoints = endpoints if endpoints is not None else {
        "database": RuntimeEndpoint(
            capability="database",
            protocol="postgres",
            address=dsn,
            configuration_name="DATABASE_URL",
        )
    }
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints=resolved_endpoints,
        metadata=metadata or {},
    )


def _voice_report() -> SimulationReport:
    started_at = datetime.now(timezone.utc)
    ended_at = started_at + timedelta(seconds=5)
    persona = SimPersona(persona={"name": "customer"}, situation="s", outcome="o")
    result = SimTestCaseResult(
        persona=persona,
        transcript="User: Hi\nAgent: Done",
        messages=[
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Done"},
        ],
        metadata={},
    )
    return SimulationReport(
        run_id="sim-run-1",
        spec_hash="hash",
        status=RunStatus.COMPLETED,
        started_at=started_at,
        ended_at=ended_at,
        test_cases=[
            SimulationTestCaseResult(
                test_case_id="tc-1",
                status=CaseStatus.COMPLETED,
                persona=persona,
                result=result,
                failure=None,
                started_at=started_at,
                ended_at=ended_at,
            )
        ],
        artifacts=ArtifactManifest(run_id="sim-run-1"),
    )


def test_tool_trace_ddl_adds_call_execution_id_column() -> None:
    assert "ADD COLUMN IF NOT EXISTS call_execution_id text" in _TOOL_TRACE_DDL
    assert "ADD COLUMN IF NOT EXISTS call_execution_id text" in _CALL_COLUMNS_DDL
    assert "call_execution_id" in _CALL_COLUMNS
    assert (
        "ADD COLUMN IF NOT EXISTS call_execution_id text"
        in request_binding.REQUEST_BINDING_SQL
    )


def test_two_concurrent_calls_against_one_world_write_and_read_only_their_own_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryTraceDB(has_call_execution_id=True)
    monkeypatch.setitem(sys.modules, "psycopg", db.module())

    forwarded_headers: list[str | None] = []
    header_lock = threading.Lock()

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            size = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(size) or b"{}")
            with header_lock:
                forwarded_headers.append(self.headers.get(CALL_EXECUTION_ID_HEADER))
            payload = json.dumps({"ok": True, "item": body.get("item")}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    door = WorldDoor(
        HttpExecutor(f"http://127.0.0.1:{upstream.server_port}"),
        PostgresLog("postgresql://unused/w0"),
        DictRoster({}),
    )
    monkeypatch.setattr(tool_trace_proxy, "_door", lambda: door)
    monkeypatch.setattr(tool_trace_proxy, "_channels_given", lambda: False)
    proxy_server = ThreadingHTTPServer(("127.0.0.1", 0), tool_trace_proxy.Handler)
    threading.Thread(target=proxy_server.serve_forever, daemon=True).start()
    proxy_url = f"http://127.0.0.1:{proxy_server.server_port}"
    runtime = _runtime()
    barrier = threading.Barrier(2)

    def run_one_call(call_execution_id: str, item_value: str) -> tuple[Call, ...]:
        barrier.wait(timeout=5)
        cr._clear_tool_trace_calls("postgresql://unused/w0", call_execution_id=call_execution_id)
        req = urllib_request.Request(
            f"{proxy_url}/orders/lookup",
            data=json.dumps({"item": item_value}).encode(),
            method="POST",
            headers={
                "content-type": "application/json",
                CALL_EXECUTION_ID_HEADER: call_execution_id,
            },
        )
        with urllib_request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        barrier.wait(timeout=5)
        return cr.collect_tool_trace_calls(
            runtime, strict=True, call_execution_id=call_execution_id
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(run_one_call, "call-exec-a", "A-100")
            fut_b = pool.submit(run_one_call, "call-exec-b", "B-200")
            calls_a = fut_a.result(timeout=10)
            calls_b = fut_b.result(timeout=10)

        # Missing call_execution_id must fail-open and still execute cleanly.
        untagged_req = urllib_request.Request(
            f"{proxy_url}/orders/lookup",
            data=json.dumps({"item": "NO-ID"}).encode(),
            method="POST",
            headers={"content-type": "application/json"},
        )
        with urllib_request.urlopen(untagged_req, timeout=5) as resp:
            assert resp.status == 200
    finally:
        proxy_server.shutdown()
        upstream.shutdown()

    assert [(c.name, c.arguments, c.call_execution_id) for c in calls_a] == [
        ("lookup", {"item": "A-100"}, "call-exec-a")
    ]
    assert [(c.name, c.arguments, c.call_execution_id) for c in calls_b] == [
        ("lookup", {"item": "B-200"}, "call-exec-b")
    ]
    assert set(forwarded_headers) == {"call-exec-a", "call-exec-b", None}
    # Scoped reads exclude other calls' stamped rows while keeping fail-open unstamped rows.
    rows_a = cr.read_tool_trace("postgresql://unused/w0", call_execution_id="call-exec-a")
    rows_b = cr.read_tool_trace("postgresql://unused/w0", call_execution_id="call-exec-b")
    assert {row["arguments"]["item"] for row in rows_a} == {"A-100", "NO-ID"}
    assert {row["arguments"]["item"] for row in rows_b} == {"B-200", "NO-ID"}
    assert len(cr.read_tool_trace("postgresql://unused/w0")) == 3


def test_old_table_without_call_execution_id_column_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryTraceDB(
        has_call_execution_id=False,
        has_trace_failures=True,
        has_trace_failures_call_execution_id=False,
    )
    monkeypatch.setitem(sys.modules, "psycopg", db.module())
    runtime = _runtime()

    log = PostgresLog("postgresql://unused/w0")
    door = WorldDoor(
        SimpleNamespace(run=lambda _call: Executed(200, {"ok": True})),
        log,
        DictRoster({}),
    )
    setup_outcome = door.enter(
        ToolCall(
            action="orders.setup_call",
            name="setup_call",
            arguments={"order_id": "0"},
            actor=AGENT,
        )
    )
    assert setup_outcome.outcome == "committed"
    db.action_keys.append({"actor_id": "a1", "idempotency_key": "k1"})
    db.trace_failures.append({"agent_tool": "setup_call", "error": "err", "at": 1.0})
    assert len(db.rows) == 1

    # Without call_execution_id on the table, pre-dial clear runs the legacy full clear.
    cr._clear_tool_trace_calls("postgresql://unused/w0", call_execution_id="call-legacy-1")
    assert db.rows == []
    assert db.action_keys == []
    assert db.trace_failures == []

    outcome = door.enter(
        ToolCall(
            action="orders.lookup",
            name="lookup",
            arguments={"order_id": "1"},
            actor=AGENT,
            call_execution_id="call-legacy-1",
        )
    )
    assert outcome.outcome == "committed"
    assert len(db.rows) == 1

    # Scoped read falls back cleanly on UndefinedColumn and reads only the post-clear agent row.
    calls = cr.collect_tool_trace_calls(
        runtime, strict=True, call_execution_id="call-legacy-1"
    )
    assert [(c.name, c.arguments, c.call_execution_id) for c in calls] == [
        ("lookup", {"order_id": "1"}, "call-legacy-1")
    ]


def test_migrated_table_keeps_unstamped_rows_clears_null_and_excludes_other_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryTraceDB(
        has_call_execution_id=True,
        has_trace_failures=True,
        has_trace_failures_call_execution_id=True,
    )
    monkeypatch.setitem(sys.modules, "psycopg", db.module())
    runtime = _runtime()
    log = PostgresLog("postgresql://unused/w0")

    def _row(name: str, at: float, call_id: str | None) -> dict[str, Any]:
        return {
            "name": name,
            "arguments": {"step": name},
            "result": {"ok": True},
            "ok": True,
            "error": "",
            "at": at,
            "action_id": f"act-{name}",
            "outcome": "committed",
            "actor_id": AGENT,
            "call_execution_id": call_id,
        }

    log.write(_row("setup_call", 1.0, None))
    log.write(_row("stale_own", 1.5, "call-1"))
    log.write(_row("other_call", 2.0, "call-other"))
    db.trace_failures.extend(
        [
            {"agent_tool": "setup_fail", "error": "err", "at": 1.0, "call_execution_id": None},
            {"agent_tool": "stale_fail", "error": "err", "at": 1.5, "call_execution_id": "call-1"},
            {"agent_tool": "other_fail", "error": "err", "at": 2.0, "call_execution_id": "call-other"},
        ]
    )

    cr._clear_tool_trace_calls("postgresql://unused/w0", call_execution_id="call-1")
    assert [row["name"] for row in db.rows] == ["other_call"]
    assert [row["agent_tool"] for row in db.trace_failures] == ["other_fail"]

    # An already-sealed bundle or fail-open writer inserts an unstamped row (NULL id).
    log.write(_row("lookup", 3.0, None))
    calls = cr.collect_tool_trace_calls(
        runtime, strict=True, call_execution_id="call-1"
    )
    assert [(call.name, call.call_execution_id) for call in calls] == [
        ("lookup", "call-1")
    ]

    log.write(_row("own_stamped", 4.0, "call-1"))
    assert [row["name"] for row in log.rows(call_execution_id="call-1")] == [
        "lookup",
        "own_stamped",
    ]
    assert [row["name"] for row in log.rows(call_execution_id="call-other")] == [
        "other_call",
        "lookup",
    ]

    assert cr._trace_failures("postgresql://unused/w0", call_execution_id="call-1") == 0
    db.trace_failures.append(
        {"agent_tool": "unstamped_fail", "error": "err", "at": 3.5, "call_execution_id": None}
    )
    assert cr._trace_failures("postgresql://unused/w0", call_execution_id="call-1") == 1
    db.trace_failures.append(
        {"agent_tool": "own_fail", "error": "err", "at": 4.0, "call_execution_id": "call-1"}
    )
    assert cr._trace_failures("postgresql://unused/w0", call_execution_id="call-1") == 2
    assert cr._trace_failures("postgresql://unused/w0", call_execution_id="call-other") == 2

    memory_log = MemoryLog()
    memory_log.write(_row("mem_null", 1.0, None))
    memory_log.write(_row("mem_own", 2.0, "call-1"))
    memory_log.write(_row("mem_other", 3.0, "call-other"))
    assert [row["name"] for row in memory_log.rows(call_execution_id="call-1")] == [
        "mem_null",
        "mem_own",
    ]

    fake_store = SimpleNamespace(
        read_log=lambda _sql: [
            _row("ev_null", 1.0, None),
            _row("ev_own", 2.0, "call-1"),
            _row("ev_other", 3.0, "call-other"),
        ]
    )
    world = HostedWorld(
        fake_store, 0, random.Random(0), {}, _validate_baseline=False
    )
    assert [row["name"] for row in world.events(call_execution_id="call-1")] == [
        "ev_null",
        "ev_own",
    ]


def test_call_execution_id_is_in_tool_evidence_fields_and_ignored_by_digest() -> None:
    assert "call_execution_id" in tool_evidence.FIELDS
    assert set(tool_evidence.FIELDS) == {
        field.name for field in dataclasses.fields(Call) if not field.compare
    }
    plain = Call(name="lookup", arguments={"id": "1"}, result={"ok": True}, at=1.0)
    stamped = Call(
        name="lookup",
        arguments={"id": "1"},
        result={"ok": True},
        at=1.0,
        call_execution_id="ce-digest-1",
    )
    assert plain == stamped
    assert cr._digest(plain) == cr._digest(stamped)


def test_actor_dispatcher_omits_call_execution_id_kwarg_when_absent_and_passes_when_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_kwargs: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cr, "record_door", lambda dsn, bundle_dir=None, records_dsn=None: "door"
    )
    monkeypatch.setattr(cr, "_bundle_contract", lambda _bundle_dir: {})
    monkeypatch.setattr(cr, "build_dispatcher", lambda *args, **kwargs: "dispatcher")
    monkeypatch.setattr(cr, "_world_records", lambda _runtime: None)
    monkeypatch.setattr(cr, "_world_columns", lambda _runtime: None)
    database = SimpleNamespace(
        protocol="postgres", address="superuser-url", tool_address="world-url"
    )
    runtime = SimpleNamespace(
        endpoints={"db": database, "world_door": SimpleNamespace(protocol="http")}
    )

    monkeypatch.setattr(cr, "DoorActs", lambda door, contract: door)
    assert (
        cr._actor_dispatcher({"actors": [{"id": "a"}]}, tmp_path, runtime, "t1", 1.0)
        == "dispatcher"
    )

    def _capture_door_acts(door: Any, contract: Any, **kwargs: Any) -> Any:
        seen_kwargs.append(kwargs)
        return door

    monkeypatch.setattr(cr, "DoorActs", _capture_door_acts)
    assert (
        cr._actor_dispatcher(
            {"actors": [{"id": "a"}]},
            tmp_path,
            runtime,
            "t1",
            1.0,
            call_execution_id="ce-actor-9",
        )
        == "dispatcher"
    )
    assert seen_kwargs == [{"call_execution_id": "ce-actor-9"}]


def test_missing_call_execution_id_falls_back_to_legacy_clear_and_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryTraceDB(has_call_execution_id=True)
    monkeypatch.setitem(sys.modules, "psycopg", db.module())
    log = PostgresLog("postgresql://unused/w0")
    log.write(
        {
            "name": "lookup",
            "arguments": {"id": "1"},
            "result": {"ok": True},
            "ok": True,
            "error": "",
            "at": 1.0,
            "action_id": "a1",
            "outcome": "committed",
            "actor_id": AGENT,
            "call_execution_id": "call-old",
        }
    )
    assert len(cr.read_tool_trace("postgresql://unused/w0")) == 1
    cr._clear_tool_trace_calls("postgresql://unused/w0")
    assert cr.read_tool_trace("postgresql://unused/w0") == []


def test_upload_tool_trace_stamps_call_execution_id_on_every_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads: list[tuple[ArtifactKind, bytes]] = []

    class _Adapter:
        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str
        ) -> str:
            uploads.append((kind, data))
            return "art-1"

    monkeypatch.setattr(cr, "_stray_calls", lambda _binding, _key: {"count": 0, "calls": []})
    calls = (
        Call(name="lookup", arguments={"id": "1"}, result={"ok": True}, at=1.0),
        Call(name="refund", arguments={"id": "1"}, result={"ok": True}, at=2.0),
    )
    binding = cr._RequestBinding(dsn="dsn", token="tok", call_execution_id="ce-upload-1")
    asyncio.run(
        cr._upload_tool_trace(
            _Adapter(),
            calls,
            scenario_key="s1",
            binding=binding,
            call_execution_id="ce-upload-1",
        )
    )
    assert len(uploads) == 1
    kind, payload = uploads[0]
    assert kind is ArtifactKind.TOOL_TRACE
    lines = [json.loads(line) for line in payload.decode("utf-8").splitlines()]
    assert len(lines) == 3
    assert all(line["call_execution_id"] == "ce-upload-1" for line in lines)


def test_voice_runner_scopes_clear_read_and_stamps_uploaded_tool_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / "k1"
    scenario_dir.mkdir(parents=True)
    (bundle / "manifest.json").write_text(json.dumps({"metadata": {}}))
    (bundle / "contract.json").write_text(json.dumps({"agent": "a", "modality": "voice", "tools": []}))
    (scenario_dir / "scenario.json").write_text(
        json.dumps({"scenario_key": "k1", "instruction": "Look up order 1."})
    )
    job = HarnessJob(
        job_id="job-1",
        run_id="run-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.GITHUB,
            repository="org/repo",
            visibility=SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=AgentConnection(
            connector="livekit",
            config={cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud"},
        ),
        scenario_count=1,
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1),
        seed=1,
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.TOOL_TRACE,
        target_provider_secret_values={
            "LIVEKIT_API_KEY": "lk-k",
            "LIVEKIT_API_SECRET": "lk-s",
            "DEEPGRAM_API_KEY": "dg-k",
            "GEMINI_API_KEY": "gm-k",
        },
        simulator_provider_secret_values={
            "SIMULATOR_LIVEKIT_URL": "wss://platform-livekit.example",
            "SIMULATOR_LIVEKIT_API_KEY": "platform-livekit-key",
            "SIMULATOR_LIVEKIT_API_SECRET": "platform-livekit-secret",
            "SIMULATOR_DEEPGRAM_API_KEY": "dg-k",
            "SIMULATOR_GEMINI_API_KEY": "gm-k",
        },
        attempt_number=1,
    )
    cleared_ids: list[str | None] = []
    read_ids: list[str | None] = []
    uploaded: dict[ArtifactKind, bytes] = {}

    class _Adapter:
        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str
        ) -> str:
            uploaded[kind] = data
            return f"art-{kind.value}"

    monkeypatch.setattr(
        cr,
        "_clear_tool_trace_calls",
        lambda _dsn, *, call_execution_id=None: cleared_ids.append(call_execution_id),
    )
    monkeypatch.setattr(
        cr,
        "collect_tool_trace_calls",
        lambda _runtime, *, strict=False, call_execution_id=None: (
            read_ids.append(call_execution_id)
            or (Call(name="lookup_order", arguments={"id": "1"}, result={"ok": True}, at=1.5),)
        ),
    )
    monkeypatch.setattr(cr, "_read_action_log", lambda _dsn, **_kwargs: [])

    async def place_call(_spec: Any) -> SimulationReport:
        return _voice_report()

    runner = cr.CallRunnerImpl(_Adapter(), context, place_call=place_call)
    scenario = SimpleNamespace(
        scenario_key="k1",
        scenario_id="sc-1",
        source_scenario_key="k1",
        call_execution_id="ce-voice-42",
    )
    runtime = _runtime(
        dsn="postgresql://harness:pw@127.0.0.1:1/w0",
        metadata={"livekit_agent_name": "agent-w0"},
    )
    asyncio.run(runner.run(scenario, runtime))

    assert cleared_ids == ["ce-voice-42"]
    assert read_ids == ["ce-voice-42"]
    assert ArtifactKind.TOOL_TRACE in uploaded
    lines = [
        json.loads(line)
        for line in uploaded[ArtifactKind.TOOL_TRACE].decode("utf-8").splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["name"] == "lookup_order"
    assert lines[0]["call_execution_id"] == "ce-voice-42"


def test_chat_runner_propagates_header_and_stamps_uploaded_tool_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / "one"
    scenario_dir.mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "a",
                "one_liner": "Test chat agent",
                "modality": "chat",
                "tools": [],
                "runtime": {
                    "language": "python",
                    "interface": {
                        "kind": "http",
                        "protocol": "openai_chat",
                        "port": 8080,
                        "path": "/chat",
                        "health_path": "/health",
                        "include_tools": True,
                    },
                },
            }
        )
    )
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "one",
                "scenario_id": "scenario-1",
                "instruction": "Look up order 1043.",
            }
        )
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "runtime": {"isolation": RuntimeIsolation.DEDICATED_VM.value},
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.TOOL_TRACE,
        target_provider_secret_values={},
        attempt_number=1,
    )
    wrapper_init_kwargs: dict[str, Any] = {}
    read_ids: list[str | None] = []
    uploaded: dict[ArtifactKind, bytes] = {}

    class _Adapter:
        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str
        ) -> str:
            uploaded[kind] = data
            return f"art-{kind.value}"

    class _Wrapper:
        def __init__(self, **kwargs: Any) -> None:
            wrapper_init_kwargs.update(kwargs)

        async def call(self, _request: Any) -> AgentResponse:
            return AgentResponse(content="Done.")

    async def _single_exchange(*_args: Any, **_kwargs: Any) -> Transcript:
        return Transcript(
            exchanges=[
                Exchange(speaker="customer", text="Look up order 1043", at=1.0),
                Exchange(speaker="agent", text="Done.", at=2.0),
            ],
            calls=[],
            ended=FINISHED,
        )

    monkeypatch.setattr(chat, "HTTPAgentWrapper", _Wrapper)
    monkeypatch.setattr(chat, "tool_world", lambda *_args: SimpleNamespace(calls=[]))
    monkeypatch.setattr(chat, "_drive_conversation", _single_exchange)
    monkeypatch.setattr(
        cr,
        "collect_tool_trace_calls",
        lambda _runtime, *, strict=False, call_execution_id=None: (
            read_ids.append(call_execution_id)
            or (Call(name="issue_refund", arguments={"order_id": "1043"}, at=1.5),)
        ),
    )

    runtime = _runtime(
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://127.0.0.1:9999",
            )
        }
    )
    scenario = SimpleNamespace(
        scenario_key="one",
        scenario_id="scenario-1",
        call_execution_id="ce-chat-77",
    )
    outcome = asyncio.run(chat.HostedChatCallRunner(_Adapter(), context).run(scenario, runtime))

    assert wrapper_init_kwargs["headers"] == {CALL_EXECUTION_ID_HEADER: "ce-chat-77"}
    assert wrapper_init_kwargs["metadata"]["call_execution_id"] == "ce-chat-77"
    assert read_ids == ["ce-chat-77"]
    assert [c.name for c in outcome.calls] == ["issue_refund"]
    lines = [
        json.loads(line)
        for line in uploaded[ArtifactKind.TOOL_TRACE].decode("utf-8").splitlines()
    ]
    assert len(lines) == 1
    assert lines[0]["call_execution_id"] == "ce-chat-77"


def test_retell_chat_and_hosted_agent_propagate_and_stamp_call_execution_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / "one"
    scenario_dir.mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps({"agent": "a", "modality": "chat", "tools": []})
    )
    (scenario_dir / "scenario.json").write_text(
        json.dumps({"scenario_key": "one", "name": "one", "instruction": "Check order."})
    )

    # RetellChatCallRunner
    retell_uploads: list[tuple[ArtifactKind, bytes]] = []
    retell_wrapper_kwargs: dict[str, Any] = {}
    retell_cleared: list[str | None] = []
    retell_read: list[str | None] = []

    class _RetellAdapter:
        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str
        ) -> str:
            retell_uploads.append((kind, data))
            return "art-1"

    class _RetellWrapper:
        def __init__(self, **kwargs: Any) -> None:
            retell_wrapper_kwargs.update(kwargs)

        async def aclose(self) -> None:
            return

    async def _single_exchange(*_args: Any, **_kwargs: Any) -> Transcript:
        return Transcript(
            exchanges=[Exchange(speaker="customer", text="Hi", at=1.0)],
            calls=[],
            ended=FINISHED,
        )

    retell_job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "local",
            "source": {"kind": "provider"},
            "agent": {"connector": "retell", "config": {"agent_id": "ag-1"}},
        }
    )
    retell_ctx = CallRunnerContext(
        job=retell_job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.TOOL_TRACE,
        target_provider_secret_values={"RETELL_API_KEY": "rk"},
        attempt_number=1,
    )
    monkeypatch.setattr(retell, "RetellChatWrapper", _RetellWrapper)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: SimpleNamespace(calls=[]))
    monkeypatch.setattr(retell, "_drive_conversation", _single_exchange)
    monkeypatch.setattr(
        retell,
        "_bind_call",
        lambda _ctx, _rt, _key, call_id=None: cr._RequestBinding(
            dsn="dsn", token="tok", call_execution_id=call_id
        ),
    )
    monkeypatch.setattr(
        retell, "_find_postgres_endpoint", lambda _r: SimpleNamespace(address="dsn")
    )
    monkeypatch.setattr(
        retell,
        "_clear_tool_trace_calls",
        lambda _dsn, *, call_execution_id=None: retell_cleared.append(call_execution_id),
    )
    monkeypatch.setattr(
        retell,
        "collect_tool_trace_calls",
        lambda _rt, *, strict=False, call_execution_id=None: (
            retell_read.append(call_execution_id)
            or (Call(name="search_orders", arguments={"zip": "30301"}, at=1.0),)
        ),
    )
    monkeypatch.setattr(cr, "_stray_calls", lambda _b, _k: {"count": 0, "calls": []})

    asyncio.run(
        retell.RetellChatCallRunner(_RetellAdapter(), retell_ctx).run(
            SimpleNamespace(
                scenario_key="one",
                source_scenario_key="one",
                scenario_id="sc-1",
                call_execution_id="ce-retell-9",
            ),
            _runtime(endpoints={}),
        )
    )
    assert retell_wrapper_kwargs["metadata"]["call_execution_id"] == "ce-retell-9"
    assert retell_wrapper_kwargs["dynamic_variables"]["call_execution_id"] == "ce-retell-9"
    assert retell_cleared == ["ce-retell-9"]
    assert retell_read == ["ce-retell-9"]
    trace_payload = next(
        data for kind, data in retell_uploads if kind is ArtifactKind.TOOL_TRACE
    )
    trace_lines = [json.loads(line) for line in trace_payload.decode("utf-8").splitlines()]
    assert len(trace_lines) == 2
    assert all(line["call_execution_id"] == "ce-retell-9" for line in trace_lines)

    # HostedAgentCallRunner
    agent_uploads: list[tuple[ArtifactKind, bytes]] = []
    agent_cleared: list[str | None] = []
    agent_read: list[str | None] = []
    captured_agent_call_id: list[str | None] = []

    class _HostedAdapter:
        async def upload_artifact(
            self, data: bytes, *, kind: ArtifactKind, scenario_key: str
        ) -> str:
            agent_uploads.append((kind, data))
            return "art-1"

    hosted_job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "local",
            "source": {"kind": "provider"},
            "agent": {
                "connector": "hosted_agent",
                "config": {"name": "a", "instructions": "help"},
            },
        }
    )
    hosted_ctx = CallRunnerContext(
        job=hosted_job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.TOOL_TRACE,
        target_provider_secret_values={},
        attempt_number=1,
    )

    async def _converse(agent: Any, *_args: Any, **_kwargs: Any) -> Transcript:
        captured_agent_call_id.append(agent._call_execution_id)
        return Transcript(
            exchanges=[Exchange(speaker="customer", text="Hi", at=1.0)],
            calls=[],
            ended=FINISHED,
        )

    monkeypatch.setattr(hosted_agent, "_client", lambda: None)
    monkeypatch.setattr(hosted_agent, "converse", _converse)
    monkeypatch.setattr(
        hosted_agent,
        "_clear_tool_trace_calls",
        lambda _dsn, *, call_execution_id=None: agent_cleared.append(call_execution_id),
    )
    monkeypatch.setattr(
        hosted_agent,
        "_read_tool_trace",
        lambda _rt, *, call_execution_id=None: (
            agent_read.append(call_execution_id)
            or (Call(name="book", arguments={"slot": "S1"}, at=2.0),)
        ),
    )
    hosted_runtime = _runtime(
        endpoints={
            hosted_agent.WORLD_MCP_CAPABILITY: RuntimeEndpoint(
                capability=hosted_agent.WORLD_MCP_CAPABILITY,
                protocol="http",
                address="http://127.0.0.1:9100",
                configuration_name="WORLD_MCP_URL",
            ),
            "world_db": RuntimeEndpoint(
                capability="world_db",
                protocol="postgres",
                address="postgresql://nowhere/w",
                configuration_name="DATABASE_URL",
            ),
        }
    )
    asyncio.run(
        hosted_agent.HostedAgentCallRunner(_HostedAdapter(), hosted_ctx).run(
            SimpleNamespace(
                scenario_key="one",
                scenario_id="sc-1",
                call_execution_id="ce-hosted-3",
            ),
            hosted_runtime,
        )
    )
    assert captured_agent_call_id == ["ce-hosted-3"]
    assert agent_cleared == ["ce-hosted-3"]
    assert agent_read == ["ce-hosted-3"]
    hosted_trace = next(
        data for kind, data in agent_uploads if kind is ArtifactKind.TOOL_TRACE
    )
    hosted_lines = [json.loads(line) for line in hosted_trace.decode("utf-8").splitlines()]
    assert len(hosted_lines) == 1
    assert hosted_lines[0]["call_execution_id"] == "ce-hosted-3"


def test_release_tool_server_and_world_tools_stamp_call_execution_id_and_tolerate_old_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert request_binding.call_metadata("tok-1", call_execution_id="ce-1") == {
        "alk_binding": "tok-1",
        "call_execution_id": "ce-1",
    }
    assert (
        request_binding.call_execution_id_from_request(
            {CALL_EXECUTION_ID_HEADER: "ce-hdr"}, {}
        )
        == "ce-hdr"
    )
    assert (
        request_binding.call_execution_id_from_request(
            {}, {"message": {"call": {"metadata": {"call_execution_id": "ce-vapi"}}}}
        )
        == "ce-vapi"
    )
    assert (
        request_binding.call_execution_id_from_request(
            {}, {"chat": {"metadata": {"call_execution_id": "ce-retell-chat"}}}
        )
        == "ce-retell-chat"
    )

    recorded_calls: list[tuple[str, str | None]] = []

    class _FakeWorld:
        database_url = "postgresql://unused/w0"
        binding = None
        handlers = {"lookup": ("", None)}

        def call(
            self,
            name: str,
            arguments: Any,
            *,
            provider_call_id: str | None = None,
            tool_call_id: str | None = None,
            call_execution_id: str | None = None,
            remember: bool = False,
        ) -> Any:
            recorded_calls.append((name, call_execution_id))
            return SimpleNamespace(status="ok", content='{"ok": true}', result={"ok": True}, error="")

    handler_cls = release_tool_server.make_handler(_FakeWorld(), "/tools", "/events")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for body, headers in (
            (
                {
                    "name": "lookup",
                    "args": {"id": "1"},
                    "chat": {"metadata": {"call_execution_id": "ce-retell"}},
                },
                {},
            ),
            (
                {"arguments": {"id": "2"}},
                {CALL_EXECUTION_ID_HEADER: "ce-header"},
            ),
            (
                {"arguments": {"id": "3"}},
                {},
            ),
        ):
            path = "/tools/lookup" if "name" not in body else "/tools"
            req = urllib_request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                data=json.dumps(body).encode(),
                method="POST",
                headers={"content-type": "application/json", **headers},
            )
            with urllib_request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
    finally:
        server.shutdown()

    assert recorded_calls == [
        ("lookup", "ce-retell"),
        ("lookup", "ce-header"),
        ("lookup", None),
    ]

    # WorldTools._trace writes call_execution_id on new table and skips it on old table.
    for has_column in (True, False):
        db = _InMemoryTraceDB(has_call_execution_id=has_column)
        monkeypatch.setitem(sys.modules, "psycopg", db.module())
        tools = WorldTools(handlers={}, environment_tools=[], database_url="postgresql://unused/w0")
        with db.module().connect("postgresql://unused/w0") as conn:
            outcome = SimpleNamespace(
                status="ok", content="ok", result={"a": 1}, error="", operations=[]
            )
            tools._trace(conn, outcome, "lookup", {"id": "1"}, None, None, "ce-wt-1")
        assert len(db.rows) == 1
        if has_column:
            assert db.rows[0]["call_execution_id"] == "ce-wt-1"
        else:
            assert "call_execution_id" not in db.rows[0]


def test_in_process_door_site_server_and_mcp_toolbox_stamp_call_execution_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # InProcessDoor + bootstrap
    memory_log = MemoryLog()
    door = WorldDoor(Routed(None), memory_log, DictRoster({}))
    in_proc = in_process_door.InProcessDoor(door=door)
    monkeypatch.setattr(in_process_door, "_door", lambda: in_proc)
    door_server = ThreadingHTTPServer(("127.0.0.1", 0), in_process_door.Handler)
    threading.Thread(target=door_server.serve_forever, daemon=True).start()
    call_file = tmp_path / "simulation_call_execution_id"
    call_file.write_text("ce-inproc-5\n1", encoding="utf-8")
    monkeypatch.setenv("FI_SIMULATION_CALL_FILE", str(call_file))
    monkeypatch.setattr(
        in_process_door_bootstrap, "URL", f"http://127.0.0.1:{door_server.server_port}"
    )
    try:
        decision = in_process_door_bootstrap._begin("lookup", {"id": "1"})
        assert decision is not None and decision["run"] is True and decision["id"]
        in_proc.end(decision["id"], True, {"found": True})
    finally:
        door_server.shutdown()
    monkeypatch.delenv("FI_SIMULATION_CALL_FILE", raising=False)
    monkeypatch.delenv("ALK_CALL_EXECUTION_FILE", raising=False)
    assert [row["call_execution_id"] for row in memory_log.rows(call_execution_id="ce-inproc-5")] == [
        "ce-inproc-5"
    ]

    # site_server.build_app
    from starlette.testclient import TestClient

    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "index.html").write_text("<html></html>")
    site_calls: list[tuple[str, str | None]] = []
    direct_db = _InMemoryTraceDB(has_call_execution_id=True)
    monkeypatch.setattr(site_server, "psycopg", direct_db.module())

    class _SiteWorld:
        database_url = "postgresql://unused/w0"
        handlers = {"create_order": ("", None)}
        environment_tools: list[Any] = []

        def call(
            self, name: str, arguments: Any, *, call_execution_id: str | None = None
        ) -> Any:
            site_calls.append((name, call_execution_id))
            return SimpleNamespace(status="ok", result={"id": "o1"}, error="")

        def close(self) -> None:
            return

    app = site_server.build_app(_SiteWorld(), site_dir=site_dir, site_key="secret-site-key")
    with TestClient(app) as client:
        resp_ok = client.post(
            "/api/create_order",
            json={"item": "book"},
            headers={"X-ALK-Site-Key": "secret-site-key", CALL_EXECUTION_ID_HEADER: "ce-site-1"},
        )
        assert resp_ok.status_code == 200
        resp_denied = client.post(
            "/api/create_order",
            json={"item": "book"},
            headers={CALL_EXECUTION_ID_HEADER: "ce-site-denied"},
        )
        assert resp_denied.status_code == 403
    assert site_calls == [("create_order", "ce-site-1")]
    assert [row["call_execution_id"] for row in direct_db.rows] == ["ce-site-denied"]

    # mcp_toolbox_adapter._execute (new table + old table fallback)
    for has_column in (True, False):
        db = _InMemoryTraceDB(has_call_execution_id=has_column)
        captured_sql: list[str] = []

        @contextmanager
        def _connect(_dsn: str, *, autocommit: bool = True, cursor_factory: Any = None, options: str = ""):
            class _Conn:
                description = None
                rowcount = 1

                @contextmanager
                def cursor(self):
                    yield self

                def execute(self, statement: str, params: Any = None):
                    if statement.startswith("SELECT 1"):
                        return None
                    captured_sql.append(statement)
                    return db.module().connect("unused").execute(statement, params)

            yield _Conn()

        fake_psycopg = SimpleNamespace(
            connect=_connect,
            RawCursor=object,
            errors=SimpleNamespace(UndefinedColumn=_UndefinedColumn),
        )
        monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
        monkeypatch.setitem(mcp_toolbox_adapter._SHADOW_FREE, "unused", True)
        trace_file = tmp_path / f"toolbox-{has_column}.jsonl"
        mcp_toolbox_adapter._execute(
            "find_item",
            {"statement": "SELECT 1", "parameters": []},
            {},
            database_url="unused",
            trace_path=trace_file,
            call_execution_id="ce-toolbox-7",
        )
        assert json.loads(trace_file.read_text(encoding="utf-8"))["call_execution_id"] == "ce-toolbox-7"
        assert len(db.rows) == 1
        if has_column:
            assert db.rows[0]["call_execution_id"] == "ce-toolbox-7"
        else:
            assert "call_execution_id" not in db.rows[0]


def test_concurrent_world_mcp_requests_stamp_distinct_call_execution_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("mcp")
    import httpx
    from fi.alk.harness.world_mcp import build_app

    monkeypatch.delenv("FI_SIMULATION_CALL_FILE", raising=False)
    monkeypatch.delenv("ALK_CALL_EXECUTION_FILE", raising=False)

    seen: list[tuple[str, str | None]] = []
    started_two = threading.Barrier(2)

    class _ConcurrentWorld:
        def tools(self) -> list[Any]:
            return [
                SimpleNamespace(
                    name="ping",
                    description="Ping",
                    parameters={"type": "object", "properties": {}},
                )
            ]

        def call(
            self, name: str, arguments: Any, *, call_execution_id: str | None = None
        ) -> Any:
            if call_execution_id in ("ce-mcp-a", "ce-mcp-b"):
                started_two.wait(timeout=5)
            seen.append((name, call_execution_id))
            return SimpleNamespace(status="ok", content=f"pong:{call_execution_id}", error="")

        def close(self) -> None:
            return

    app = build_app(_ConcurrentWorld())

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                body = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "ping", "arguments": {}},
                }

                async def invoke(call_id: str | None) -> httpx.Response:
                    headers = {
                        "content-type": "application/json",
                        "accept": "application/json, text/event-stream",
                        **({CALL_EXECUTION_ID_HEADER: call_id} if call_id else {}),
                    }
                    return await client.post("/mcp", json=body, headers=headers)

                resp_a, resp_b = await asyncio.gather(
                    invoke("ce-mcp-a"), invoke("ce-mcp-b")
                )
                resp_none = await invoke(None)
                assert resp_a.status_code == 200 and "pong:ce-mcp-a" in resp_a.text
                assert resp_b.status_code == 200 and "pong:ce-mcp-b" in resp_b.text
                assert resp_none.status_code == 200 and "pong:None" in resp_none.text

    asyncio.run(_run())
    assert set(seen) == {("ping", "ce-mcp-a"), ("ping", "ce-mcp-b"), ("ping", None)}


def test_livekit_bootstrap_stamps_and_file_reader_filters_call_execution_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_TOOL_TRACE", raising=False)
    monkeypatch.delenv("ALK_WORLD_DOOR_URL", raising=False)
    bootstrap_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "fi"
        / "alk"
        / "harness"
        / "livekit_tool_trace_bootstrap.py"
    )
    spec = importlib.util.spec_from_file_location("lk_trace_under_test", bootstrap_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    trace_path = tmp_path / "agent-tool-calls.jsonl"
    call_file = tmp_path / "simulation_call_execution_id"
    monkeypatch.setenv("HARNESS_TOOL_TRACE", str(trace_path))
    monkeypatch.setenv("FI_SIMULATION_CALL_FILE", str(call_file))

    def _event(tool_name: str) -> Any:
        call = SimpleNamespace(name=tool_name, arguments={"k": "v"}, created_at=time.time())
        output = SimpleNamespace(output="ok", is_error=False)
        return SimpleNamespace(zipped=lambda: [(call, output)])

    call_file.write_text("ce-lk-1\n1", encoding="utf-8")
    module._record(_event("tool_one"))
    call_file.write_text("ce-lk-2\n1", encoding="utf-8")
    module._record(_event("tool_two"))

    # Fail-open when call file is missing.
    call_file.unlink()
    module._record(_event("tool_untagged"))

    raw_lines = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    assert [line.get("call_execution_id") for line in raw_lines] == [
        "ce-lk-1",
        "ce-lk-2",
        None,
    ]

    runtime = _runtime(endpoints={}, metadata={"tool_trace_path": str(trace_path)})
    calls_1, _ = cr._read_file_tool_calls(runtime, strict=True, call_execution_id="ce-lk-1")
    calls_2, _ = cr._read_file_tool_calls(runtime, strict=True, call_execution_id="ce-lk-2")
    assert "tool_one" in [call.name for call in calls_1]
    assert "tool_two" not in [call.name for call in calls_1]
    assert "tool_two" in [call.name for call in calls_2]
    assert "tool_one" not in [call.name for call in calls_2]

    row = trace_row(calls_1[0], call_execution_id="ce-lk-1")
    assert row["call_execution_id"] == "ce-lk-1"
