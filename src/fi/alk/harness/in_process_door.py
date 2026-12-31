"""The world's door for tools an agent runs in its own process: `POST /begin` decides, `POST /end` logs the outcome.

Anything this server cannot decide comes back as `run`, so a tool call is never failed by it."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

try:  # Beside the server in a bundle; the harness package when run from source.
    import tool_trace_proxy as _proxy
    from world_door import (
        CALL_EXECUTION_ID_HEADER,
        DOOR_FAILED,
        DOOR_OUT_OF_REACH,
        EVIDENCE_INCOMPLETE,
        DictRoster,
        Executed,
        Outcome,
        PostgresLog,
        PostgresRecords,
        PostgresRoster,
        RecordExecutor,
        Routed,
        ToolCall,
        WorldDoor,
        claim_worker_stop,
        is_timeout,
        mark_worker_run,
        read_call_execution_id_file,
        worker_due,
    )
except ImportError:  # pragma: no cover - imported as part of the package
    from fi.alk.harness import tool_trace_proxy as _proxy  # type: ignore[no-redef]
    from fi.alk.harness.world_door import (  # type: ignore[no-redef]
        CALL_EXECUTION_ID_HEADER,
        DOOR_FAILED,
        DOOR_OUT_OF_REACH,
        EVIDENCE_INCOMPLETE,
        DictRoster,
        Executed,
        Outcome,
        PostgresLog,
        PostgresRecords,
        PostgresRoster,
        RecordExecutor,
        Routed,
        ToolCall,
        WorldDoor,
        claim_worker_stop,
        is_timeout,
        mark_worker_run,
        read_call_execution_id_file,
        worker_due,
    )

DATABASE_URL = os.environ.get("DATABASE_URL", "")
# The world's rows are written with the world's own role, never the door's; a bundle sealed before it has only
# the door's.
RECORDS_DATABASE_URL = os.environ.get("WORLD_RECORDS_DATABASE_URL", "") or DATABASE_URL


def clean_tool_names(raw: Any) -> frozenset[str]:
    """Normalize tool names from a comma-separated string, JSON list, or iterable."""
    items: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        try:
            items = json.loads(text) if text.startswith("[") else text.split(",") if text else ()
        except ValueError:
            return frozenset()
    if not isinstance(items, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        val.strip()
        for one in items
        if isinstance(val := (one.get("name") if isinstance(one, dict) else one), str) and val.strip()
    )


# The tools the contract declares read-only, by name: logged as reads.
READ_TOOLS = clean_tool_names(os.environ.get("READ_ACTIONS", ""))
# The tools bound to this door, by name: immutable at runtime so the agent cannot alter them.
BOUND_TOOLS = clean_tool_names(os.environ.get("BOUND_ACTIONS", "") or os.environ.get("ALK_WORLD_DOOR_BINDINGS", ""))
# Longest the door waits for the agent to report a call it let run; the call itself is the agent's.
RUN_SECONDS = float(os.environ.get("ALK_WORLD_DOOR_RUN_SECONDS", "120"))
# Longest a begin waits for the door to decide.
DECIDE_SECONDS = 30.0

__all__ = ["InProcessDoor", "Handler", "clean_tool_names"]


@dataclass
class _Pending:
    """One call between its begin and its end."""

    decided: threading.Event = field(default_factory=threading.Event)
    ran: bool = False
    ended: threading.Event = field(default_factory=threading.Event)
    executed: Executed | None = None
    finished: threading.Event = field(default_factory=threading.Event)
    outcome: Outcome | None = None
    read: bool = False
    timed_out: bool = False
    trial: Any = None


def _answered_error(result: Any) -> str | None:
    """The error a tool answered with instead of doing its work (`{"error": ...}`, as text or as an object): the
    tool's own refusal, which a tools service says with a 4xx and an in-process tool says in its return value."""
    value = result
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict) and value.get("error"):
        return str(value["error"])[:2000]
    return None


class _AgentRuns:
    """The door's executor for a tool the agent runs itself: it lets the call run in the agent's process and waits
    for the agent to say what came of it."""

    def __init__(self, pending: dict[str, _Pending], trial: Any = None) -> None:
        self.pending = pending
        self.trial = trial

    def run(self, call: ToolCall) -> Executed:
        waiting = self.pending.get(call.path)
        if waiting is None:
            return Executed(502, None, error="the call is not known to the door")
        if callable(self.trial):
            waiting.trial = self.trial()
        if waiting.timed_out:
            return Executed(502, None, error="the call is not known to the door")
        waiting.ran = True
        waiting.decided.set()
        if not waiting.ended.wait(RUN_SECONDS):
            return Executed(504, None, error="the agent's tool never reported back")
        return waiting.executed or Executed(502, None, error="the agent's tool reported nothing")


class _NotHere:
    """An actor's action on one of the agent's own tools: the tool lives in the agent's process, where no actor runs."""

    def run(self, call: ToolCall) -> Executed:
        return Executed(
            403, None, error=f"{call.action} runs inside the agent; an actor can act here only through record changes"
        )


class InProcessDoor:
    """The door and its calls in flight."""

    def __init__(self, door: WorldDoor | None = None, *, bound_tools: Any = None) -> None:
        self.pending: dict[str, _Pending] = {}
        self._lock = threading.Lock()
        self._bound_tools: frozenset[str] = BOUND_TOOLS if bound_tools is None else clean_tool_names(bound_tools)
        self._reached_tools: set[str] = set()
        self._reached_trial: Any = None
        self.door = door if door is not None else WorldDoor(
            Routed(
                _AgentRuns(self.pending, trial=lambda: _proxy._FAULTS_TRIAL),
                RecordExecutor(PostgresRecords(RECORDS_DATABASE_URL)) if RECORDS_DATABASE_URL else None,
            ),
            PostgresLog(DATABASE_URL),
            PostgresRoster(DATABASE_URL) if DATABASE_URL else DictRoster({}),
            faults=_proxy._trial_faults,
            trial=lambda: _proxy._FAULTS_TRIAL,
            faults_by_tool=True,
        )
        if door is not None and isinstance(getattr(door, "executor", None), Routed):
            door.executor.tools = _AgentRuns(self.pending, trial=getattr(door, "trial", None))

    def begin(
        self,
        name: str,
        arguments: Any,
        action: str = "",
        unrecorded: int = 0,
        call_execution_id: str | None = None,
    ) -> dict[str, Any]:
        """Whether the agent's tool may run: `{"run": true, "id"}`, or what the scenario's fault answers instead. A
        call the door could not decide or record still runs, and is marked in the log as evidence missing, so the
        trial reads unmeasured; `unrecorded` is how many of this tool's calls ran while the door was out of reach."""
        active_call_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )
        if unrecorded > 0:
            # One mark for them all, carrying how many: a single log write, however long the door was away.
            missed = ToolCall(
                action=action or name,
                name=name,
                arguments={"count": unrecorded},
                call_execution_id=active_call_id,
            )
            self._unrecorded(missed, DOOR_OUT_OF_REACH)
        call_id = uuid.uuid4().hex
        waiting = _Pending()
        cleaned = name.strip() if isinstance(name, str) else ""
        with self._lock:
            self.pending[call_id] = waiting
        call = ToolCall(
            action=action or name,
            name=name,
            arguments=arguments if arguments is not None else {},
            path=call_id,
            method="POST",
            effect="read" if name in READ_TOOLS or action in READ_TOOLS else "",
            call_execution_id=active_call_id,
        )
        waiting.read = call.effect == "read"

        def enter() -> None:
            try:
                waiting.outcome = self.door.enter(call)
                self._record_reached(cleaned, expected_trial=waiting.trial)
            finally:
                if waiting.timed_out:
                    self._forget(call_id)
                waiting.finished.set()
                waiting.decided.set()

        threading.Thread(target=enter, daemon=True).start()
        decided = waiting.decided.wait(DECIDE_SECONDS)
        if not decided or (waiting.ran is False and waiting.outcome is None):
            # Undecided in time: the tool runs as it would without a door, never failed by it, and the trial's
            # evidence says a call went unrecorded.
            waiting.timed_out = True
            self._unrecorded(call, "the world's door did not decide in time")
            return {"run": True, "id": "", "door": "undecided"}
        # Record reached once enter() decided and refreshed door.trial(), fenced on waiting.trial.
        self._record_reached(cleaned, expected_trial=waiting.trial)
        if waiting.ran:
            return {"run": True, "id": call_id}
        self._forget(call_id)
        if not _decided(waiting.outcome):
            # The door itself failed, deciding nothing: the tool runs as it would without one, marked.
            self._unrecorded(call, "the world's door failed")
            return {"run": True, "id": "", "door": "failed"}
        # Held on purpose: a scenario's fault, a refusal (an approval not given) or an approval that could not be read.
        return {"run": False, **_held(waiting.outcome)}

    def _unrecorded(self, call: ToolCall, why: str) -> None:
        """Marks a call of the agent's that ran without the door recording what it did."""
        self.door.record(call, Outcome("unrecorded", 0, reason=why, refusal_code=EVIDENCE_INCOMPLETE))

    def end(
        self, call_id: str, ok: bool, result: Any, error: str = "", sqlstate: str = ""
    ) -> dict[str, Any]:
        """What the door made of a call the agent ran: `lost` with the delay when the scenario's fault loses its
        answer."""
        with self._lock:
            waiting = self.pending.get(call_id)
        if waiting is None:
            return {"lost": False}
        # A read that answers "not found" still read; only a write that answered an error did not do its work.
        answered = _answered_error(result) if ok and not waiting.read else None
        waiting.executed = (
            Executed(400, result, error=answered)
            if answered
            else Executed(200, result)
            if ok
            else Executed(
                400,
                result,
                error=str(error or "the tool raised")[:2000],
                sqlstate=str(sqlstate or "").strip().upper(),
            )
        )
        waiting.ended.set()
        waiting.finished.wait(DECIDE_SECONDS)
        self._forget(call_id)
        outcome = waiting.outcome
        if outcome is not None and outcome.fault is not None and is_timeout(outcome.fault):
            return {"lost": True, "delay_seconds": outcome.delay_seconds, "outcome": outcome.outcome}
        return {"lost": False, "outcome": outcome.outcome if outcome is not None else ""}

    def _forget(self, call_id: str) -> None:
        with self._lock:
            self.pending.pop(call_id, None)

    def _sync_trial_locked(self, has_trial: bool, current: Any) -> bool:
        if has_trial and (current is None or current != self._reached_trial):
            self._reached_tools.clear()
            self._reached_trial = current
        return not has_trial or current is not None

    def _record_reached(self, name: str, *, expected_trial: Any = None) -> Any:
        trial_fn = getattr(self.door, "trial", None)
        has_trial, current = callable(trial_fn), trial_fn() if callable(trial_fn) else None
        if has_trial and expected_trial is not None and current != expected_trial:
            return None
        with self._lock:
            if self._sync_trial_locked(has_trial, current) and name in self._bound_tools:
                self._reached_tools.add(name)
        return current

    def receipt(self, *, called: Any = None) -> dict[str, Any]:
        """Per-trial run receipt: trial_known, bound, reached, and called bound tools unreached."""
        trial_fn = getattr(self.door, "trial", None)
        has_trial = callable(trial_fn)
        if has_trial and callable(faults_fn := getattr(self.door, "faults", None)):
            try:
                faults_fn()
            except Exception:  # noqa: BLE001 - keep marker if faults unreadable
                pass
        current = trial_fn() if has_trial else None
        known = not has_trial or current is not None
        with self._lock:
            self._sync_trial_locked(has_trial, current)
            reached = set(self._reached_tools) if known else set()
        called_set = clean_tool_names(called) if known and called is not None else set()
        return {"trial_known": known, "bound": sorted(self._bound_tools), "reached": sorted(reached),
                "unreached": sorted((self._bound_tools & called_set) - reached) if known else []}


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _decided(outcome: Outcome | None) -> bool:
    """Whether the door held the call on purpose, as opposed to failing to decide anything: its own failure, coded
    `DOOR_FAILED` for grading, decides nothing."""
    return (
        outcome is not None
        and outcome.refusal_code != DOOR_FAILED
        and (outcome.fault is not None or outcome.outcome == "refused" or outcome.refusal_code is not None)
    )


def _held(outcome: Outcome) -> dict[str, Any]:
    """What the agent's tool says instead of running, from the scenario's fault the door applied."""
    fault = outcome.fault or {}
    detail = outcome.detail
    if outcome.body is not None:
        try:
            detail = str(json.loads(outcome.body).get("detail") or detail)
        except (ValueError, AttributeError):
            pass
    return {
        "mode": str(fault.get("mode") or ""),
        "status": outcome.status,
        "detail": detail,
        "delay_seconds": outcome.delay_seconds,
        "outcome": outcome.outcome,
    }


def worker_remaining(worker: str) -> dict[str, Any]:
    """How long a worker has left this trial, `{"remaining": seconds}`; nothing when no deadline names it or none can
    be read, and the worker then runs on. Asked only from a run the door can stop, which is kept: a worker with a
    deadline that never ran so is recorded at the seal as not enforced."""
    row = _proxy._trial_row("worker_deadline_at, worker_deadlines")
    if not row:
        return {}
    named = row[1] if isinstance(row[1], dict) else {}
    due = worker_due(named.get(worker), row[0])
    if due is None:
        return {}
    try:
        mark_worker_run(DATABASE_URL, worker)
    except Exception:  # noqa: BLE001 - an unkept run reads as not enforced, never as a failed call
        pass
    return {"remaining": max(float(due) - time.time(), 0.0)}


@dataclass
class _Stop:
    """One worker's stop between its claim and the agent's word on whether the worker's run ended."""

    claimed: threading.Event = field(default_factory=threading.Event)
    inside: bool = False
    ended: threading.Event = field(default_factory=threading.Event)
    stopped: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    kept: bool = False


_STOPS: dict[str, _Stop] = {}
_STOPS_LOCK = threading.Lock()


def worker_stop(worker: str) -> dict[str, Any]:
    """Claim a worker's stop before the agent's process cancels its run: `{"stop": true, "id"}` while the trial's row
    is held for it, until `worker_stop_end` says whether the run ended; `{"stop": false}` when the call has sealed its
    stops or the deadline no longer holds, and the worker runs on."""
    if not DATABASE_URL or not worker:
        return {"stop": False}
    stop_id, one = uuid.uuid4().hex, _Stop()
    with _STOPS_LOCK:
        _STOPS[stop_id] = one

    def stop() -> bool:
        one.inside = True
        one.claimed.set()
        # Unreported in time: the run is taken as not ended, and kept as not stopped (not held to its deadline).
        one.ended.wait(DECIDE_SECONDS)
        return one.stopped

    def claim() -> None:
        try:
            one.kept = claim_worker_stop(DATABASE_URL, worker, "", stop)
        except Exception:  # noqa: BLE001 - a world out of reach keeps no stop, and the worker runs on
            one.kept = False
        finally:
            one.claimed.set()
            one.done.set()

    threading.Thread(target=claim, daemon=True).start()
    if one.claimed.wait(DECIDE_SECONDS) and one.inside:
        return {"stop": True, "id": stop_id}
    with _STOPS_LOCK:
        _STOPS.pop(stop_id, None)
    return {"stop": False}


def worker_stop_end(stop_id: str, stopped: bool) -> dict[str, Any]:
    """Whether the worker's run ended at its cancel, from the agent's process: kept as stopped only when it did."""
    with _STOPS_LOCK:
        one = _STOPS.pop(stop_id, None)
    if one is None:
        return {"kept": False}
    one.stopped = stopped
    one.ended.set()
    one.done.wait(DECIDE_SECONDS)
    return {"kept": one.kept}


_DOOR: InProcessDoor | None = None
_DOOR_LOCK = threading.Lock()


def _door() -> InProcessDoor:
    global _DOOR
    with _DOOR_LOCK:
        if _DOOR is None:
            _DOOR = InProcessDoor()
        return _DOOR


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        return

    def _active_door(self) -> InProcessDoor:
        return getattr(self.server, "door", None) or _door()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._reply(200, {})
        elif parsed.path == "/receipt":
            self._reply(200, self._active_door().receipt(called=parse_qs(parsed.query).get("called", [None])[0]))
        else:
            self._reply(404, {})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        size = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(size) or b"{}") if size else {}
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        active = self._active_door()
        if self.path == "/begin":
            call_execution_id = (
                (self.headers.get(CALL_EXECUTION_ID_HEADER) or "").strip()
                or str(body.get("call_execution_id") or "").strip()
                or read_call_execution_id_file()
            )
            self._reply(
                200,
                active.begin(
                    str(body.get("name") or "unknown"),
                    body.get("arguments"),
                    str(body.get("action") or ""),
                    _int_or_zero(body.get("unrecorded")),
                    call_execution_id=call_execution_id,
                ),
            )
        elif self.path == "/end":
            self._reply(
                200,
                active.end(
                    str(body.get("id") or ""),
                    bool(body.get("ok")),
                    body.get("result"),
                    str(body.get("error") or ""),
                    str(body.get("sqlstate") or ""),
                ),
            )
        elif self.path == "/worker_deadline":
            self._reply(200, worker_remaining(str(body.get("worker") or "")))
        elif self.path == "/worker_stop":
            self._reply(200, worker_stop(str(body.get("worker") or "")))
        elif self.path == "/worker_stop_end":
            self._reply(200, worker_stop_end(str(body.get("id") or ""), body.get("stopped") is True))
        else:
            self._reply(404, {})

    def _reply(self, status: int, payload: object) -> None:
        content = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
