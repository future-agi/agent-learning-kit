"""Regression tests for combining approval_required holds with numbered on_call faults."""

from __future__ import annotations

from typing import Any

from fi.alk.harness.call_runner import fault_notices, unmeasured_reasons
from fi.alk.harness.world.runtime import Call
from fi.alk.harness.world_door import (
    APPROVAL_MISSING,
    DictRoster,
    Executed,
    MemoryLog,
    PostgresLog,
    ToolCall,
    WorldDoor,
)

HOLD = {
    "action": "ledger.update",
    "mode": "approval_required",
    "approval": "approvals.change",
    "approved_when": {"decision": "approved"},
}


class _Executor:
    def __init__(self) -> None:
        self.ran: list[ToolCall] = []

    def run(self, call: ToolCall) -> Executed:
        self.ran.append(call)
        return Executed(200, {"ok": True})


def _door(faults: list[dict[str, Any]]) -> tuple[WorldDoor, MemoryLog, _Executor]:
    log = MemoryLog()
    executor = _Executor()
    door = WorldDoor(
        executor,
        log,
        DictRoster({"approver": {"permitted_actions": ["approvals.change"]}}),
        faults=lambda: list(faults),
    )
    return door, log, executor


def _write(door: WorldDoor) -> Any:
    return door.enter(
        ToolCall(action="ledger.update", name="update", arguments={"id": 1}, effect="write")
    )


def _approve(door: WorldDoor) -> Any:
    return door.enter(
        ToolCall(
            action="approvals.change",
            name="change",
            actor="approver",
            form="record",
            arguments={"decision": "approved"},
        )
    )


def _call(name: str = "update") -> Call:
    return Call(name=name, arguments={}, ok=True)


def test_on_call_1_fault_lands_on_first_approved_attempt_after_approval_refusal() -> None:
    fault = {
        "action": "ledger.update",
        "on_call": 1,
        "mode": "timeout_before_commit",
        "delay_seconds": 0,
    }
    door, log, executor = _door([HOLD, fault])

    first = _write(door)
    assert (first.outcome, first.refusal_code) == ("refused", APPROVAL_MISSING)
    assert executor.ran == []

    assert _approve(door).outcome == "committed"

    second = _write(door)
    assert second.outcome == "faulted"
    assert second.reason == "timeout_before_commit"
    assert [c.action for c in executor.ran if c.action == "ledger.update"] == []

    notices = fault_notices([HOLD, fault], log.rows(), [_call(), _call()])
    assert notices == []
    assert unmeasured_reasons(notices) == ()


def test_on_call_2_fault_counts_only_post_approval_attempts() -> None:
    fault = {
        "action": "ledger.update",
        "on_call": 2,
        "mode": "error",
        "status": 500,
    }
    door, log, executor = _door([HOLD, fault])

    assert _write(door).refusal_code == APPROVAL_MISSING
    assert _approve(door).outcome == "committed"

    first_approved = _write(door)
    assert first_approved.outcome == "committed"
    assert [c.action for c in executor.ran if c.action == "ledger.update"] == ["ledger.update"]

    second_approved = _write(door)
    assert second_approved.outcome == "faulted"
    assert second_approved.status == 500

    notices = fault_notices([HOLD, fault], log.rows(), [_call(), _call(), _call()])
    assert notices == []
    assert unmeasured_reasons(notices) == ()


def test_unretried_approval_refusal_reports_fault_not_triggered_not_outside_door() -> None:
    fault = {
        "action": "ledger.update",
        "on_call": 1,
        "mode": "timeout_before_commit",
        "delay_seconds": 0,
    }
    door, log, _ = _door([HOLD, fault])

    assert _write(door).refusal_code == APPROVAL_MISSING

    notices = fault_notices([HOLD, fault], log.rows(), [_call()])
    assert [(one["code"], one["action"]) for one in notices] == [
        ("fault_not_triggered", "ledger.update")
    ]
    assert "made 0 calls of it" in notices[0]["message"]
    assert "outside the world's door" not in notices[0]["message"]
    assert unmeasured_reasons(notices) == ()


def test_postgres_log_agent_calls_excludes_approval_missing_rows() -> None:
    queries: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
            queries.append((sql, params))
            return type("Cursor", (), {"fetchone": lambda _self: (0,)})()

    class _FakePostgresLog(PostgresLog):
        def _table_columns(self) -> frozenset[str]:
            return frozenset({"name", "action", "actor_id", "refusal_code", "method"})

        def _ensure_call_columns(self) -> None:
            return None

        def _connect(self, **_options: Any) -> _Conn:
            return _Conn()

    log = _FakePostgresLog("postgresql://unused")
    assert log.agent_calls("ledger.update", "update") == 0
    [(sql, params)] = queries
    assert "refusal_code IS NULL OR refusal_code <> %s" in sql
    assert APPROVAL_MISSING in params
