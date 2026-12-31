"""`call_runner.py` against in-memory fakes and scripted `SimulationReport`s -- no real LiveKit
call, no real postgres, no monkeypatching LiveKit internals. Matches this repo's own convention
(`test_hosted_entrypoint.py`'s docstring): `asyncio.run` drives every `async def` seam directly.

The test seam is `CallRunnerImpl`'s own boundary: the injectable `place_call(spec) ->
SimulationReport` callable named by the brief. Real production code (`_default_place_call`)
builds the same `SimulationSpec`/`SimulationRunner().run` pair; these tests never construct or
touch a real `SimulationRunner`, `rtc.Room`, or `AgentSession`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness import tool_evidence as evidence
from fi.alk.harness.authoring_entrypoint import _load_provider_import_profile
from fi.alk.harness.bundle_author_v2 import resolve_environment_plan
from fi.alk.harness.bundle_v2 import EvidenceSeam
from fi.alk.harness.hosted_scheduler import CallAborted, CallOutcome
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    FailureDomain,
    HarnessJob,
    ProviderExecutionMode,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.simulation_worker_events import _append as _kit_append
from fi.alk.harness.world.errors import WorldUnavailable
from fi.alk.harness.world.runtime import Call, graded_calls
from fi.simulate.artifacts import ArtifactManifest
from fi.simulate.runtime.failures import FailureStage, SimulationFailure
from fi.simulate.runtime.report import SimulationReport, SimulationTestCaseResult
from fi.simulate.runtime.run import RunStatus
from fi.simulate.runtime.run import TestCaseStatus as CaseStatus
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements
from fi.simulate.simulation.models import Persona as SimPersona
from fi.simulate.simulation.models import TestCaseResult as SimTestCaseResult

LIVEKIT_API_KEY = "LIVEKIT_API_KEY"
LIVEKIT_API_SECRET = "LIVEKIT_API_SECRET"
DEEPGRAM_API_KEY = "DEEPGRAM_API_KEY"
GEMINI_API_KEY = "GEMINI_API_KEY"
RETELL_API_KEY = "RETELL_API_KEY"

_ALL_SECRETS = {
    LIVEKIT_API_KEY: "lk-key",
    LIVEKIT_API_SECRET: "lk-secret",
    DEEPGRAM_API_KEY: "dg-key",
    GEMINI_API_KEY: "gm-key",
}
_ALL_CONFIG = {cr.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud"}


# =================================================================================================
# Fixtures -- self-contained (this file touches nothing outside itself + call_runner.py).
# =================================================================================================


def _job(
    *,
    connector: str = "livekit",
    config: dict[str, Any] | None = None,
    execution: ExecutionMode = ExecutionMode.HOSTED,
    mode: ProviderExecutionMode | None = None,
) -> HarnessJob:
    return HarnessJob(
        job_id="job-abcdef12-xyz",
        run_id="run-1",
        execution=execution,
        source=(
            RepositorySource(
                kind=SourceKind.LOCAL_REPOSITORY,
                local_path="/tmp/agent",
                visibility=SourceVisibility.PRIVATE,
            )
            if execution is ExecutionMode.LOCAL
            else RepositorySource(
                kind=SourceKind.GITHUB,
                repository="org/repo",
                visibility=SourceVisibility.PUBLIC,
                commit_sha="a" * 40,
            )
        ),
        agent=AgentConnection(connector=connector, mode=mode, config=config or {}),
        scenario_count=1,
        runtime=RuntimeRequirements(
            isolation=RuntimeIsolation.DEDICATED_VM,
            cpu_units=1,
        ),
        seed=1,
        # A hosted job plays actors and faults only when its platform turns them on.
        metadata={"actors": {"enabled": True, "share": [0.15, 0.25]}},
    )


def _runtime(
    *,
    metadata: dict[str, Any] | None = None,
    endpoints: dict[str, RuntimeEndpoint] | None = None,
    world_index: int = 0,
) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=world_index,
        bundle_digest="sha256:" + "0" * 64,
        state=RuntimeState.READY,
        endpoints=endpoints or {},
        metadata=metadata or {},
    )


def _postgres_endpoint(
    *, address: str = "postgresql://harness:pw@localhost:15001/w0"
) -> RuntimeEndpoint:
    return RuntimeEndpoint(
        capability="database",
        protocol="postgres",
        address=address,
        configuration_name="DATABASE_URL",
    )


def test_file_tool_trace_is_collected_from_runtime_metadata(tmp_path: Path) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.write_text(
        json.dumps(
            {
                "name": "process_request",
                "arguments": '{"request":"example"}',
                "output": {"request_id": "request-1"},
                "is_error": False,
                "agent_id": "run-worker-7",
                "agent_key": "worker-a",
                "agent_role": "Request processor",
                "task_id": "task-4",
                "task_name": "Process request",
            }
        )
        + "\n"
        + json.dumps(
            {
                "name": "write_record",
                "arguments": {},
                "output": "declined",
                "is_error": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    calls = cr.collect_file_tool_calls(
        _runtime(metadata={"tool_trace_path": str(trace)})
    )
    assert [call.name for call in calls] == ["process_request", "write_record"]
    assert calls[0].arguments == {"request": "example"}
    assert calls[0].ok is True
    assert calls[0].worker_id == "worker-a"
    assert calls[0].worker_label == "Request processor"
    assert calls[0].task_id == "task-4"
    assert calls[0].task_label == "Process request"
    assert calls[1].ok is False
    assert calls[1].error == "declined"


def test_the_sealed_trace_row_keeps_the_runtime_worker_task_and_event_ids(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.world.runtime import trace_row

    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {
            "name": "lookup",
            "arguments": {},
            "output": "found",
            "is_error": False,
            "source": "crewai",
            "agent_key": "researcher",
            "task_name": "Find weather",
            "event_id": "e2",
            "parent_event_id": "e1",
        },
        {"name": "lookup", "arguments": {}, "output": "found", "is_error": False},
    )
    observed, plain = (
        trace_row(call)
        for call in cr.collect_file_tool_calls(
            _runtime(metadata={"tool_trace_path": str(trace)})
        )
    )

    assert (observed["worker_id"], observed["task_label"]) == (
        "researcher",
        "Find weather",
    )
    assert observed["runtime_ids"] == {"event_id": "e2", "parent_event_id": "e1"}
    assert not {
        "worker_id",
        "worker_label",
        "task_id",
        "task_label",
        "runtime_ids",
    } & set(plain)


def _events(**fields) -> list[tuple]:
    from fi.alk.harness.world.runtime import Call, trace_row

    row = trace_row(Call(name="ask", arguments={}, at=4.0, **fields))
    return [
        (one["type"], one["id"], one["worker_id"], one.get("by"), one["parent_id"], one["relationship"], one["at"])
        for one in row["worker_events"]
    ]


def test_a_hand_off_whose_worker_returned_is_a_delegated_and_a_returned_worker_event() -> None:
    placed = dict(runtime_ids={"event_id": "e2"}, parent_span_id="e1", relationship="observed")
    assert _events(worker_id="lead", delegated_to="research", ended_at=6.5, **placed) == [
        ("delegated", "e2", "research", "lead", "e1", "observed", 4.0),
        ("returned", "e2", "research", "lead", "e1", "observed", 6.5),
    ]


def test_a_control_pass_and_a_hand_off_still_out_have_no_returned_worker_event() -> None:
    ids = {"runtime_ids": {"event_id": "e2"}}
    assert [one[0] for one in _events(worker_id="lead", delegated_to="billing", transferred=True, **ids)] == [
        "transferred"
    ]
    assert [one[0] for one in _events(worker_id="lead", delegated_to="research", **ids)] == ["delegated"]


def test_a_tool_call_worker_event_names_its_worker_place_end_and_outcome() -> None:
    from fi.alk.harness.world.runtime import Call, trace_row

    refused = trace_row(
        Call(name="refund", arguments={}, ok=False, refused=True, at=4.0, ended_at=4.5, worker_id="billing",
             runtime_ids={"event_id": "e3"}, parent_span_id="e2", relationship="observed")
    )
    (event,) = refused["worker_events"]
    assert (event["type"], event["worker_id"], event["parent_id"], event["ended_at"], event["status"]) == (
        "tool_call", "billing", "e2", 4.5, "refused",
    )
    # A call no runtime attributed still carries its event, so a reader can tell a new run from an old one.
    (plain,) = trace_row(Call(name="lookup", arguments={}, at=1.0))["worker_events"]
    assert (plain["worker_id"], plain["relationship"], plain["status"]) == (None, "unknown", "ok")


def test_a_worker_event_names_a_declared_worker_by_its_contract_id_and_keeps_the_framework_s_name(tmp_path) -> None:
    from fi.alk.harness.world.runtime import Call, trace_row

    (tmp_path / "contract.json").write_text(
        json.dumps({"workers": [{"id": "refund", "name": "Refund Desk"}, {"id": "lookup", "name": ""}]})
    )
    workers = cr.declared_worker_ids(tmp_path)
    assert workers == {"Refund Desk": "refund"}
    handed = trace_row(Call(name="ask", arguments={}, worker_id="Lead", delegated_to="Refund Desk", ended_at=2.0,
                            runtime_ids={"event_id": "e1"}), workers)
    assert [(one["worker_id"], one["worker_name"], one["by"], one["by_name"]) for one in handed["worker_events"]] == [
        ("refund", "Refund Desk", "Lead", "Lead"),
    ] * 2
    # A call on a worker's door channel already carries its id, and a name no worker declares stays as it was.
    (by_channel,) = trace_row(Call(name="refund", arguments={}, worker_id="refund"), workers)["worker_events"]
    (unknown,) = trace_row(Call(name="note", arguments={}, worker_id="Scribe"), workers)["worker_events"]
    assert (by_channel["worker_id"], unknown["worker_id"], unknown["worker_name"]) == ("refund", "Scribe", "Scribe")
    assert cr.declared_worker_ids(None) == {} and cr.declared_worker_ids(tmp_path / "missing") == {}


# A worker's run, as a CrewAI agent records it: a hand-off, not a call checks grade.
_HANDOFF_LINE = {
    "name": "Draft checker",
    "arguments": {},
    "output": "valid",
    "is_error": False,
    "source": "crewai",
    "agent_key": "DraftFlow",
    "delegated_to": "Draft checker",
    "at": 4.0,
    "ended_at": 6.5,
    "kind": "handoff",
}

_SPAN_LINES = (
    {
        "name": "ask_writer",
        "arguments": {},
        "output": None,
        "is_error": False,
        "source": "otel",
        "agent_key": "Coordinator",
        "delegated_to": "Writer",
        "at": 1.0,
        "ended_at": 3.0,
    },
    {
        "name": "draft_note",
        "arguments": {},
        "output": None,
        "is_error": False,
        "source": "otel",
        "agent_key": "Writer",
        "at": 2.0,
    },
)


def _observed() -> list[Call]:
    # Stamped once their results were read, later than they started and in the other order.
    return [
        Call(
            name="ask_writer",
            arguments={"topic": "tides"},
            result="done",
            ok=True,
            at=9.2,
        ),
        Call(
            name="draft_note",
            arguments={"topic": "tides"},
            result="drafted",
            ok=True,
            at=9.1,
        ),
    ]


def test_span_lines_name_the_agent_of_calls_another_source_observed_and_add_none(
    tmp_path: Path,
) -> None:
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        *_SPAN_LINES,
        {"name": "draft_note", "arguments": {}, "output": "written", "is_error": False},
    )
    calls = cr._with_span_calls(
        _observed(), _runtime(metadata={"tool_trace_path": str(trace)})
    )
    assert [
        (c.name, c.arguments, c.worker_id, c.delegated_to, c.at, c.ended_at)
        for c in calls
    ] == [
        ("ask_writer", {"topic": "tides"}, "Coordinator", "Writer", 1.0, 3.0),
        ("draft_note", {"topic": "tides"}, "Writer", "", 2.0, 0.0),
    ]


def test_a_runtime_s_hand_off_keeps_when_the_worker_returned_and_is_never_graded(
    tmp_path: Path,
) -> None:
    # CrewAI's observer writes each agent a flow runs as a hand-off, with its own start and end.
    from fi.alk.harness.world.runtime import graded_calls, trace_row

    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {
            "name": "Draft checker",
            "arguments": {},
            "output": "valid",
            "is_error": False,
            "source": "crewai",
            "agent_key": "DraftFlow",
            "delegated_to": "Draft checker",
            "at": 4.0,
            "ended_at": 6.5,
            "kind": "handoff",
        },
    )
    calls = cr.collect_file_tool_calls(
        _runtime(metadata={"tool_trace_path": str(trace)})
    )
    (row,) = (trace_row(call) for call in calls)
    assert (
        row["worker_id"],
        row["delegated_to"],
        row["at"],
        row["ended_at"],
        row["kind"],
    ) == ("DraftFlow", "Draft checker", 4.0, 6.5, "delegated")
    assert graded_calls(calls) == []


def test_a_span_that_recorded_no_arguments_reads_as_none_not_as_raw_text(
    tmp_path: Path,
) -> None:
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {**_SPAN_LINES[1], "arguments": "", "output": ""},
        {"name": "note", "arguments": "not json", "output": "", "is_error": False},
    )
    calls = cr.collect_file_tool_calls(
        _runtime(metadata={"tool_trace_path": str(trace)})
    )
    assert [(c.name, c.arguments) for c in calls] == [
        ("note", {"raw": "not json"}),
        ("draft_note", {}),
    ]


@pytest.mark.parametrize(
    "seam", [EvidenceSeam.TOOL_TRACE, EvidenceSeam.HTTP_TOOL, None]
)
def test_a_process_agent_s_seam_calls_keep_their_evidence_and_take_the_agent_from_its_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: EvidenceSeam | None
) -> None:
    trace = _trace_lines(tmp_path / "agent-tool-calls.jsonl", *_SPAN_LINES)
    for reader in ("collect_tool_trace_calls", "_collect_http_tool_calls"):
        monkeypatch.setattr(cr, reader, lambda runtime, **_: tuple(_observed()))
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=seam)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=None)
    calls = runner._collect_calls(_runtime(metadata={"tool_trace_path": str(trace)}))
    # With no seam, the spans are the only evidence.
    assert [(c.name, c.result, c.worker_id) for c in calls] == [
        ("ask_writer", "done" if seam else None, "Coordinator"),
        ("draft_note", "drafted" if seam else None, "Writer"),
    ]


def test_a_result_traced_as_the_text_of_a_dict_reaches_checks_as_the_dict(tmp_path: Path) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.write_text(
        "".join(
            json.dumps({"name": "verify_otp", "arguments": {}, "output": output, "is_error": False}) + "\n"
            for output in ("{'verified': True}", '{"verified": true}', "sent")
        ),
        encoding="utf-8",
    )
    calls = cr.collect_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))
    assert [call.result for call in calls] == [{"verified": True}, {"verified": True}, "sent"]


def _trace_lines(path: Path, *records: dict) -> Path:
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    return path


def test_file_tool_trace_merges_agent_line_with_livekit_hook_time(
    tmp_path: Path,
) -> None:
    # The agent writes what it executed while the tool runs; the hook writes the model's
    # call, with its time, after the step. They are one call.
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {
            "name": "cancel_ride",
            "arguments": {"booking_ref": "bk_1", "caller_explicitly_confirmed": True},
            "output": {"status": "cancelled"},
            "is_error": False,
        },
        {
            "name": "cancel_ride",
            "arguments": '{"caller_explicitly_confirmed": true}',
            "output": "{'status': 'cancelled'}",
            "is_error": False,
            "at": 134.9,
            "source": "livekit",
        },
    )
    calls = cr.collect_file_tool_calls(
        _runtime(metadata={"tool_trace_path": str(trace)})
    )
    assert [(call.arguments, call.result, call.at) for call in calls] == [
        (
            {"booking_ref": "bk_1", "caller_explicitly_confirmed": True},
            {"status": "cancelled"},
            134.9,
        )
    ]


@pytest.mark.parametrize("hook_first", [False, True], ids=["agent line first", "hook line first"])
def test_file_tool_trace_counts_each_call_once_whichever_line_comes_first_and_however_the_agent_names_it(
    tmp_path: Path, hook_first: bool
) -> None:
    # The agent's own line names the world route it reached; the hook names the tool the model called.
    agent = [
        {"name": "prepare_cancellation", "arguments": {}, "output": {"confirmation_token": "t1"}, "is_error": False},
        {
            "name": "request_policy_cancellation",
            "arguments": {"confirmation_token": "t1", "reason": "moving", "policy_id": "pol_elena"},
            "output": {"detail": "declined"},
            "is_error": False,
        },
    ]
    hook = [
        {"name": "prepare_cancellation", "arguments": "{}", "output": "{}", "is_error": False, "at": 10.0,
         "source": "livekit"},
        {"name": "cancel_policy", "arguments": '{"confirmation_token": "t1", "reason": "moving"}',
         "output": "{}", "is_error": False, "at": 20.0, "source": "livekit"},
    ]
    trace = _trace_lines(tmp_path / "agent-tool-calls.jsonl", *(hook + agent if hook_first else agent + hook))

    written, _ = cr._read_file_tool_calls(
        _runtime(metadata={"tool_trace_path": str(trace)}),
        routes={"cancel_policy": "request_policy_cancellation"},
    )

    assert sorted((call.name, call.at, call.arguments.get("policy_id")) for call in written) == [
        ("cancel_policy", 20.0, "pol_elena"),
        ("prepare_cancellation", 10.0, None),
    ]


def test_file_tool_trace_counts_once_a_local_tool_the_agent_records_from_two_places(tmp_path: Path) -> None:
    # As the insurance agent writes a state-only tool: its tools client records it, and so does its own
    # function_tools_executed hook; LiveKit's hook then times it once. One call.
    prepared = {"confirmation_token": "bXB3", "summary_to_read": "Cancel MM-5590318 on 2027-01-15."}
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {"name": "prepare_cancellation", "arguments": {}, "output": prepared, "is_error": False},
        {"name": "prepare_cancellation", "arguments": {}, "output": prepared, "is_error": False},
        {"name": "prepare_cancellation", "arguments": "{}", "output": str(prepared), "is_error": False, "at": 12.5,
         "source": "livekit"},
    )

    written, _ = cr._read_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))

    assert [(call.name, call.at) for call in written] == [("prepare_cancellation", 12.5)]


def test_file_tool_trace_keeps_two_calls_of_one_tool_the_hook_timed_twice(tmp_path: Path) -> None:
    prepared = {"confirmation_token": "t1"}
    line = {"name": "prepare_cancellation", "arguments": {}, "output": prepared, "is_error": False}
    hook = {"name": "prepare_cancellation", "arguments": "{}", "output": "{}", "is_error": False, "source": "livekit"}
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        line, line, {**hook, "at": 5.0}, line, line, {**hook, "at": 9.0},
    )

    written, _ = cr._read_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))

    assert sorted(call.at for call in written) == [5.0, 9.0]


def test_file_tool_trace_counts_lines_with_one_call_id_as_one_call(tmp_path: Path) -> None:
    prepared = {"confirmation_token": "t1"}
    line = {"name": "prepare_cancellation", "arguments": {}, "output": prepared, "is_error": False}
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {**line, "call_id": "call_a"},
        {**line, "call_id": "call_a"},
        {**line, "call_id": "call_b"},
        {"name": "prepare_cancellation", "arguments": "{}", "output": "{}", "is_error": False, "at": 7.0,
         "source": "livekit", "call_id": "call_b"},
    )

    written, _ = cr._read_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))

    assert [(cr._call_id(call), call.at) for call in written] == [("call_a", 0.0), ("call_b", 7.0)]
    assert cr.repeated_untimed_notices(written) == []


def test_identical_untimed_lines_with_no_call_id_stay_two_calls_and_say_so(tmp_path: Path) -> None:
    # A trial's trace as the insurance agent wrote it: the hook did not time this call, and the agent's two
    # recorders wrote it twice with no call id. Nothing tells one call written twice from two calls.
    phantom = {
        "name": "prepare_cancellation",
        "arguments": {},
        "output": {
            "confirmation_token": "D_L4o2ag2yb0DTRk",
            "summary_to_read": "cancelling policy MM-4471902, which ends the cover on it",
        },
        "is_error": False,
    }
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        phantom,
        phantom,
        {"name": "verify_identity", "arguments": {"policy_number": "MM-4471902"}, "output": {"policy_id": "pol_dana"},
         "is_error": False, "at": 1794863063.19, "source": "livekit"},
    )

    written, _ = cr._read_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))

    assert [call.name for call in written] == ["prepare_cancellation", "prepare_cancellation", "verify_identity"]
    [notice] = cr.repeated_untimed_notices(written)
    assert notice["code"] == cr.CALLS_MAYBE_REPEATED
    assert "prepare_cancellation" in notice["message"] and "no call id" in notice["message"]
    assert notice["code"] not in cr.UNMEASURED_NOTICES


def test_file_tool_trace_keeps_a_rejected_call_apart_from_a_same_name_success(
    tmp_path: Path,
) -> None:
    # LiveKit rejects malformed arguments before the agent function runs, so only the
    # successful call of the batch has an agent line, but the hook writes both.
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {
            "name": "get_weather",
            "arguments": {"city": "Paris"},
            "output": {"forecast": "sun"},
            "is_error": False,
        },
        {
            "name": "get_weather",
            "arguments": '{"city": ',
            "output": "invalid arguments",
            "is_error": True,
            "at": 100.0,
            "source": "livekit",
        },
        {
            "name": "get_weather",
            "arguments": '{"city": "Paris"}',
            "output": "{'forecast': 'sun'}",
            "is_error": False,
            "at": 101.0,
            "source": "livekit",
        },
    )
    calls = cr.collect_file_tool_calls(
        _runtime(metadata={"tool_trace_path": str(trace)})
    )
    assert sorted((call.at, call.ok, call.result) for call in calls) == [
        (100.0, False, None),
        (101.0, True, {"forecast": "sun"}),
    ]


def test_file_tool_trace_clear_removes_previous_attempt(tmp_path: Path) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.write_text("stale\n", encoding="utf-8")
    cr._clear_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))
    assert not trace.exists()


def _kept(monkeypatch: pytest.MonkeyPatch, trace: Path) -> None:
    """The runner may read the trace file but not remove it, as where the agent's own user owns its folder."""
    unlink = Path.unlink

    def refused(self: Path, missing_ok: bool = False) -> None:
        if self == trace:
            raise PermissionError(13, "Permission denied", str(self))
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refused)


def _agent_call(at: float) -> str:
    """One call's line as the kit's LiveKit hook writes it: keys sorted, so ``at`` sits near the front and the line's
    last bytes are the same for every call of one tool with one result."""
    return (
        json.dumps(
            {
                "name": "look_up_order",
                "arguments": {"order_id": "1043"},
                "output": "shipped",
                "is_error": False,
                "at": at,
                "source": "livekit",
            },
            sort_keys=True,
        )
        + "\n"
    )


def _agent_calls(trace: Path, count: int, at: float) -> None:
    with trace.open("a", encoding="utf-8") as lines:
        for index in range(count):
            lines.write(_agent_call(at + index))


def test_a_trial_reads_only_its_own_calls_when_the_trace_file_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One world, three trials one after another, with 1, 2 and 2 calls of their own: the file keeps growing, and each
    # trial still reads only what was written after it started, never an earlier trial's calls.
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _kept(monkeypatch, trace)
    read = []
    for trial, own in enumerate((1, 2, 2)):
        cr._clear_file_tool_calls(runtime)
        _agent_calls(trace, own, at=1000.0 * (trial + 1))
        read.append(len(cr.collect_file_tool_calls(runtime, strict=True)))
    assert read == [1, 2, 2]


def test_a_trace_file_replaced_during_the_trial_is_read_from_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 3, at=100.0)
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    # Someone with the folder's rights removed the file; the agent's next call starts a new one. The old file is held
    # open meanwhile, so the new one cannot take its inode number (ext4 reuses a freed one at once).
    monkeypatch.undo()
    with trace.open("rb") as old:
        trace.unlink()
        _agent_calls(trace, 1, at=200.0)
        assert trace.stat().st_ino != os.fstat(old.fileno()).st_ino
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        200.0
    ]


def test_an_earlier_trial_s_line_still_being_written_at_the_start_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 1, at=100.0)
    with trace.open("a", encoding="utf-8") as lines:
        lines.write('{"name": "look_up_order", "argu')
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    # The earlier trial's last line ends after this trial began; this trial's agent calls no tool.
    with trace.open("a", encoding="utf-8") as lines:
        lines.write('ments": {}, "at": 101.0}\n')
    assert cr.collect_file_tool_calls(runtime, strict=True) == ()
    _agent_calls(trace, 1, at=200.0)
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        200.0
    ]


def test_a_trial_s_first_call_after_an_earlier_writer_died_mid_line_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 1, at=100.0)
    # The earlier writer stopped partway through a line: no newline ever follows.
    with trace.open("a", encoding="utf-8") as lines:
        lines.write('{"name": "look_up_order", "argu')
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    _agent_calls(trace, 1, at=200.0)
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        200.0
    ]


def test_a_trial_s_own_cut_first_line_after_an_earlier_writer_died_mid_line_fails_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 1, at=100.0)
    with trace.open("a", encoding="utf-8") as lines:
        lines.write('{"name": "look_up_order", "argu')
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    # This trial's one call is itself cut when the trace is read: its line has no newline yet.
    with trace.open("a", encoding="utf-8") as lines:
        lines.write(_agent_call(200.0)[:40])
    # Never "this trial called no tool": the one record it wrote cannot be read.
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_seam_calls(runtime, None, strict=True)


def _span_record(at: float) -> dict:
    return {
        "name": "look_up_order",
        "arguments": {"order_id": "1043"},
        "output": "shipped",
        "is_error": False,
        "at": at,
        "source": "otel",
    }


def _cut_by_a_size_limit(trace: Path, record: dict, keep: int) -> None:
    """The kit's own writer, under a file-size limit that lets ``keep`` bytes of its line in: the kernel cuts the write
    short and refuses the rest, as a full disk does."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    signalled = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (trace.stat().st_size + keep, hard))
    try:
        with pytest.raises(OSError):
            _kit_append(trace, record)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, signalled)


def test_a_trial_s_cut_first_call_run_on_by_its_next_after_an_earlier_writer_died_fails_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.touch()
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _kit_append(trace, _span_record(100.0))
    _cut_by_a_size_limit(
        trace, _span_record(150.0), 31
    )  # the earlier writer dies mid-line
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    _cut_by_a_size_limit(trace, _span_record(200.0), 50)  # this trial's first call, cut
    _kit_append(
        trace, _span_record(201.0)
    )  # space comes back: its next call lands whole, run on from the cut one
    # The trial's one line holds both calls and reads as neither: never "no call".
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_seam_calls(runtime, None, strict=True)


def test_a_trial_s_only_call_run_on_from_an_earlier_line_whose_writer_died_after_the_mark_fails_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    earlier = _agent_call(150.0)
    trace.write_text(_agent_call(100.0) + earlier[:40], encoding="utf-8")
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    with trace.open("a", encoding="utf-8") as lines:
        lines.write(
            earlier[40:90]
        )  # the earlier writer goes on past the mark, then dies
        lines.write(_agent_call(200.0))
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)


def test_an_earlier_line_still_unended_when_a_trial_with_no_call_is_read_fails_its_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bytes after the mark with no newline cannot be told from this trial's own cut line: the read is loud, never
    # "no call", whichever they are.
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    earlier = _agent_call(150.0)
    trace.write_text(_agent_call(100.0) + earlier[:40], encoding="utf-8")
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    with trace.open("a", encoding="utf-8") as lines:
        lines.write(earlier[40:90])
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)


def test_an_earlier_writer_s_tail_ending_on_a_nested_object_with_a_name_fails_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    earlier = json.dumps(
        {
            "name": "find_user",
            "arguments": {"user": {"name": "Alice"}},
            "output": "found",
            "is_error": False,
            "at": 150.0,
            "source": "livekit",
        },
        sort_keys=True,
    )
    inner = earlier.index('{"name": "Alice"}')
    trace.write_text(_agent_call(100.0) + earlier[:inner], encoding="utf-8")
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    with trace.open("a", encoding="utf-8") as lines:
        lines.write(
            '{"name": "Alice"}'
        )  # the earlier writer dies just past the inner object; this trial calls nothing
    # Read alone it is a call this trial did not make; dropped, it could be a call this trial did make (below).
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)
    assert cr.collect_file_tool_calls(runtime) == ()


def test_a_trial_s_own_named_record_unended_after_a_dead_writer_fails_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An agent's own writer that records a call with no arguments and no time, read before its newline is written.
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    trace.write_text(_agent_call(100.0) + _agent_call(101.0)[:30], encoding="utf-8")
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    with trace.open("a", encoding="utf-8") as lines:
        # Run on from the dead writer's line, as the next write lands; read before its own newline.
        lines.write(json.dumps({"name": "lookup_account", "output": "ok"}))
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)


@pytest.mark.parametrize("marked", [True, False])
def test_a_line_cut_inside_a_character_fails_the_capture_and_never_escapes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    # An agent's own writer that keeps non-ASCII text as it is; its line is cut inside "é".
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    line = json.dumps(
        {"name": "note", "arguments": {"text": "café"}, "at": 200.0}, ensure_ascii=False
    ).encode()
    cut = line[: line.index("é".encode()) + 1]
    if marked:
        trace.write_bytes(
            _agent_call(100.0).encode() + b'{"name": "look_up_order", "argu'
        )
        _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    with trace.open("ab") as lines:
        lines.write(cut)
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_seam_calls(runtime, None, strict=True)
    assert cr.collect_file_tool_calls(runtime) == ()


def test_a_trace_file_truncated_in_place_and_grown_past_the_mark_is_read_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 3, at=100.0)
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    inode = trace.stat().st_ino
    trace.write_text("", encoding="utf-8")
    _agent_calls(trace, 4, at=300.0)
    assert trace.stat().st_ino == inode
    # Not the last call alone, as from the old mark: the text before the mark is no longer what was there, so the file
    # was rewritten during this trial and all of it is this trial's.
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        300.0,
        301.0,
        302.0,
        303.0,
    ]


def test_a_trace_file_rewritten_in_place_is_read_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An agent's own writer that rewrites the whole file at each call. A rewritten trace is read whole as this trial's,
    # as a shorter one is: the earlier records it keeps are counted with this trial's. The kit's own writers only
    # append.
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 3, at=100.0)
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    inode = trace.stat().st_ino
    records = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    for at in (200.0, 201.0):
        records.append(json.loads(_agent_call(at)))
        with trace.open("r+", encoding="utf-8") as lines:
            lines.truncate(0)
            lines.writelines(
                json.dumps({**record, "ended_at": record["at"]}, sort_keys=True) + "\n"
                for record in records
            )
    assert trace.stat().st_ino == inode
    # Never the old mark's slice, which here would start partway through a record.
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        100.0,
        101.0,
        102.0,
        200.0,
        201.0,
    ]


def test_a_trace_file_replaced_by_a_longer_one_is_read_from_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 2, at=100.0)
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    # The old file held open, so the new one has another inode number (ext4 reuses a freed one at once).
    with trace.open("rb") as old:
        os.remove(trace)
        _agent_calls(trace, 4, at=500.0)
        assert trace.stat().st_ino != os.fstat(old.fileno()).st_ino
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        500.0,
        501.0,
        502.0,
        503.0,
    ]


def test_a_trace_file_recreated_under_the_same_inode_is_read_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As ext4 often does: the new file takes the old one's inode number.
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 3, at=100.0)
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    old = trace.stat()
    os.remove(trace)
    _agent_calls(trace, 4, at=400.0)
    stat = Path.stat

    def same_inode(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        info = stat(self, follow_symlinks=follow_symlinks)
        if self != trace:
            return info
        fields = list(info)
        fields[1], fields[2] = old.st_ino, old.st_dev
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "stat", same_inode)
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        400.0,
        401.0,
        402.0,
        403.0,
    ]


@pytest.mark.parametrize("own", [0, 2])
def test_a_short_trace_file_whose_earlier_line_ends_while_the_trial_starts_is_read_from_the_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: int
) -> None:
    # The kept file is shorter than one line: an earlier trial's writer has written the line's start only, and ends it
    # just after the trial measured the file. Its end is the earlier trial's: never a cut record of this trial's, so a
    # trial that called no tool reads as one, not as a capture that failed.
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    line = _agent_call(100.0)
    trace.write_text(line[:20], encoding="utf-8")
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    with trace.open("a", encoding="utf-8") as lines:
        lines.write(line[20:])
    _agent_calls(trace, own, at=200.0)
    assert [call.at for call in cr.collect_file_tool_calls(runtime, strict=True)] == [
        200.0 + index for index in range(own)
    ]


def test_a_trial_whose_trace_cannot_be_cleared_or_measured_reads_as_a_failed_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    _agent_calls(trace, 2, at=100.0)
    _kept(monkeypatch, trace)
    stat = Path.stat

    def unmeasured(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == trace:
            raise PermissionError(13, "Permission denied", str(self))
        return stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", unmeasured)
    cr._clear_file_tool_calls(runtime)
    monkeypatch.setattr(Path, "stat", stat)
    _agent_calls(trace, 1, at=200.0)
    # Never the earlier trial's two calls as this one's: the capture failed.
    with pytest.raises(cr.ToolCaptureFailed):
        cr.collect_file_tool_calls(runtime, strict=True)
    assert cr.collect_file_tool_calls(runtime) == ()


def test_an_earlier_trial_s_unrecorded_hand_off_is_not_this_trial_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    trace.write_text(
        json.dumps({"kind": cr.HAND_OFF_UNRECORDED}) + "\n", encoding="utf-8"
    )
    _kept(monkeypatch, trace)
    cr._clear_file_tool_calls(runtime)
    _agent_calls(trace, 1, at=200.0)
    assert cr.hand_off_notices(runtime) == []


def test_provider_reported_tool_call_is_used_when_guest_trace_is_empty(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector="retell",
        mode=ProviderExecutionMode.PROVIDER_IMPORT,
        config={"agent_id": "source-retell-agent"},
        secrets={RETELL_API_KEY: "retell-key"},
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        report = _report(
            transcript="user: window\nagent: saved",
            messages=[
                {"role": "user", "content": "window"},
                {"role": "assistant", "content": "saved"},
            ],
        )
        assert report.test_cases[0].result is not None
        report.test_cases[0].result.metadata["evidence"] = [
            {
                "adapter": "retell",
                "metadata": {
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "name": "record_preference",
                            "arguments": {"preference": "window"},
                            "result": {"recorded": True},
                            "ok": True,
                            "at": 4.25,
                        }
                    ]
                },
            }
        ]
        return report

    adapter = FakeAdapter()
    outcome = _run(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"provider_target_id": "cloned-retell-agent"}),
    )

    assert len(outcome.calls) == 1
    assert outcome.calls[0].name == "record_preference"
    assert outcome.calls[0].arguments == {"preference": "window"}
    assert outcome.calls[0].result == {"recorded": True}
    assert any(kind is cr.ArtifactKind.TOOL_TRACE for kind, _, _ in adapter.uploads)


def _context(
    *,
    tmp_path: Path,
    connector: str = "livekit",
    config: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
    simulator_secrets: dict[str, str] | None = None,
    execution: ExecutionMode = ExecutionMode.HOSTED,
    evidence_seam: EvidenceSeam | None = EvidenceSeam.HTTP_TOOL,
    attempt_number: int = 1,
    mode: ProviderExecutionMode | None = None,
) -> tuple[HarnessJob, cr.CallRunnerContext]:
    job = _job(
        connector=connector,
        config=config if config is not None else dict(_ALL_CONFIG),
        execution=execution,
        mode=mode,
    )
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    context = cr.CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=evidence_seam,
        target_provider_secret_values=secrets
        if secrets is not None
        else dict(_ALL_SECRETS),
        attempt_number=attempt_number,
        simulator_provider_secret_values=(
            simulator_secrets
            if simulator_secrets is not None
            else {
                "SIMULATOR_LIVEKIT_URL": "wss://platform-livekit.example",
                "SIMULATOR_LIVEKIT_API_KEY": "platform-livekit-key",
                "SIMULATOR_LIVEKIT_API_SECRET": "platform-livekit-secret",
                "SIMULATOR_DEEPGRAM_API_KEY": _ALL_SECRETS[DEEPGRAM_API_KEY],
                "SIMULATOR_GEMINI_API_KEY": _ALL_SECRETS[GEMINI_API_KEY],
            }
        ),
    )
    return job, context


def _write_scenario_doc(
    bundle_dir: Path,
    *,
    scenario_key: str,
    folder_name: str | None = None,
    instruction: str = "Cancel order #42.",
    persona: dict[str, Any] | None = None,
    fixture: dict[str, Any] | None = None,
    tests: str = "",
) -> None:
    folder = bundle_dir / "scenarios" / (folder_name or scenario_key)
    folder.mkdir(parents=True, exist_ok=True)
    body = {
        "scenario_key": scenario_key,
        "scenario_id": "",
        "sub_goals": [],
        "instruction": instruction,
        "persona": persona,
        "fixture": fixture or {},
        "tests": tests,
    }
    (folder / "scenario.json").write_text(json.dumps(body), encoding="utf-8")


@dataclass
class _FakeScenario:
    """`CallRunnerImpl.run` reads only `.scenario_key` off the scheduler's `Scenario` protocol."""

    scenario_key: str
    scenario_id: str = ""


@dataclass
class FakeAdapter:
    """Narrow `ArtifactUploader` fake -- records every call, returns a real `sha256:<hex>` id
    unless the kind is in `refuse_kinds` (mirrors the real adapter's null-not-crash contract)."""

    refuse_kinds: frozenset = field(default_factory=frozenset)
    uploads: list[tuple[Any, str | None, bytes]] = field(default_factory=list)

    async def upload_artifact(
        self, data: bytes, *, kind, scenario_key=None, deadline=None
    ) -> str | None:
        if kind in self.refuse_kinds:
            return None
        import hashlib

        digest = hashlib.sha256(data).hexdigest()
        self.uploads.append((kind, scenario_key, data))
        return f"sha256:{digest}"


def _persona() -> SimPersona:
    return SimPersona(persona={"name": "customer"}, situation="s", outcome="o")


def _report(
    *,
    status: RunStatus = RunStatus.COMPLETED,
    case_status: CaseStatus | None = CaseStatus.COMPLETED,
    transcript: str = "hello there",
    messages: list[dict[str, str]] | None = None,
    failure: SimulationFailure | None = None,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    no_cases: bool = False,
    run_id: str = "sim-run-1",
    result_metadata: dict[str, Any] | None = None,
) -> SimulationReport:
    messages = messages if messages is not None else [{"role": "user", "content": "hi"}]
    started_at = started_at or datetime.now(timezone.utc)
    ended_at = ended_at or (started_at + timedelta(seconds=30))
    cases: list[SimulationTestCaseResult] = []
    if not no_cases:
        assert case_status is not None
        result = SimTestCaseResult(
            persona=_persona(),
            transcript=transcript,
            messages=messages,
            metadata=result_metadata or {},
        )
        cases.append(
            SimulationTestCaseResult(
                test_case_id="tc-1",
                status=case_status,
                persona=_persona(),
                result=result,
                failure=failure,
                started_at=started_at,
                ended_at=ended_at,
            )
        )
    return SimulationReport(
        run_id=run_id,
        spec_hash="hash",
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        test_cases=cases,
        artifacts=ArtifactManifest(run_id=run_id),
    )


def _run(
    runner: cr.CallRunnerImpl, scenario: _FakeScenario, runtime: EnvironmentRuntime
) -> CallOutcome:
    return asyncio.run(runner.run(scenario, runtime))


def _run_expect_abort(
    runner: cr.CallRunnerImpl, scenario: _FakeScenario, runtime: EnvironmentRuntime
) -> CallAborted:
    try:
        asyncio.run(runner.run(scenario, runtime))
    except CallAborted as exc:
        return exc
    raise AssertionError("expected CallAborted, nothing was raised")


def _run_expect_world_unavailable(
    runner: cr.CallRunnerImpl, scenario: _FakeScenario, runtime: EnvironmentRuntime
) -> WorldUnavailable:
    try:
        asyncio.run(runner.run(scenario, runtime))
    except WorldUnavailable as exc:
        return exc
    raise AssertionError("expected WorldUnavailable, nothing was raised")


# =================================================================================================
# Room naming (deterministic scheme, pinned verbatim by this file). WHY only a prefix at the wire:
# engines/livekit.py::_resolve_room_name appends its own `-{invocation_id}-{test_case_id[-12:]}`
# suffix in managed room_mode unless `room_name_verbatim` is set (this runner does not set it), so
# the pinned string below is the deterministic PREFIX every dialed room carries, not the full
# on-the-wire room name.
# =================================================================================================


def test_room_name_matches_the_pinned_deterministic_scheme() -> None:
    name = cr._room_name(
        job_id="abcdef1234567890",
        attempt_number=2,
        scenario_key="cancel-order",
        scenario_attempt=3,
    )
    assert name == "harness-abcdef12-a2-cancel-order-s3"


def test_room_name_uses_only_the_first_eight_chars_of_job_id() -> None:
    short = cr._room_name(
        job_id="ab", attempt_number=1, scenario_key="k", scenario_attempt=1
    )
    assert short == "harness-ab-a1-k-s1"


# =================================================================================================
# Pre-dial validation.
# =================================================================================================


def test_missing_target_provider_secrets_aborts_pre_dial_without_calling_place_call(
    tmp_path: Path,
) -> None:
    called = False

    async def place_call(spec):
        nonlocal called
        called = True
        raise AssertionError("place_call must never be reached")

    _job_obj, context = _context(tmp_path=tmp_path, secrets={})
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.partial is None
    assert str(exc).startswith("voice_capability_unavailable: missing")
    assert LIVEKIT_API_KEY in str(exc)
    assert not called


def test_missing_llm_credential_names_the_either_or_pair(tmp_path: Path) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        simulator_secrets={"SIMULATOR_DEEPGRAM_API_KEY": "dg-key"},
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ={})
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert "GEMINI_API_KEY_or_GOOGLE_API_KEY" in str(exc)


def test_google_api_key_alone_satisfies_the_llm_credential_check(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        simulator_secrets={
            "SIMULATOR_DEEPGRAM_API_KEY": "dg-key",
            "SIMULATOR_GOOGLE_API_KEY": "g-key",
        },
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context)
    assert runner._missing_config is None


def test_platform_barge_in_rate_reaches_call_subprocess(tmp_path: Path) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        simulator_secrets={"HARNESS_CALLER_BARGE_IN_RATE": "0.2"},
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ={})
    assert runner._environ["HARNESS_CALLER_BARGE_IN_RATE"] == "0.2"


def test_missing_livekit_url_config_aborts_pre_dial(tmp_path: Path) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, config={})
    runner = cr.CallRunnerImpl(FakeAdapter(), context)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert "config=livekit_url" in str(exc)


def test_missing_dispatch_identity_metadata_aborts_pre_dial(tmp_path: Path) -> None:
    """Verified finding: `EnvironmentRuntime.metadata` is always `{}` in this worktree's HEAD --
    this is the realistic default a real hosted run hits today (CONTRACT NOTE 3)."""
    called = False

    async def place_call(spec):
        nonlocal called
        called = True
        raise AssertionError("place_call must never be reached")

    _job_obj, context = _context(tmp_path=tmp_path)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(runner, _FakeScenario("k1"), _runtime(metadata={}))
    assert "voice_dispatch_identity_unavailable" in str(exc)
    assert "livekit_agent_name" in str(exc)
    assert not called


def test_missing_scenario_document_aborts_pre_dial(tmp_path: Path) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    runner = cr.CallRunnerImpl(FakeAdapter(), context)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("no-such-key"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert "voice_scenario_document_unavailable" in str(exc)


def test_scenario_document_matched_by_scenario_key_field_not_folder_name(
    tmp_path: Path,
) -> None:
    """scenario_source.py's own convention: `scenario_key` is a field INSIDE scenario.json, not
    necessarily the folder name -- this runner must match the same way, not assume they agree."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(
        context.bundle_dir,
        scenario_key="the-real-key",
        folder_name="some-other-folder-name",
    )

    captured: dict[str, Any] = {}

    async def place_call(spec):
        captured["spec"] = spec
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("the-real-key"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert captured["spec"] is not None


# =================================================================================================
# Happy path: COMPLETED -> real CallOutcome, artifacts uploaded, dispatch/room wiring correct.
# =================================================================================================


def test_completed_call_uploads_transcript_and_returns_populated_outcome(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.HTTP_TOOL
    )
    _write_scenario_doc(
        context.bundle_dir, scenario_key="k1", instruction="Cancel order #42."
    )

    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ended = started + timedelta(seconds=45)
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]

    async def place_call(spec):
        return _report(
            transcript="hi\nhello",
            messages=messages,
            started_at=started,
            ended_at=ended,
            result_metadata={"stop_reason": "simulator_end_call"},
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    assert isinstance(outcome, CallOutcome)
    assert outcome.turns == 2
    assert outcome.duration_ms == 45_000
    assert outcome.transcript_artifact is not None
    assert outcome.transcript_artifact.startswith("sha256:")
    assert outcome.calls == ()  # http_tool: STOPPED, always zero -- CONTRACT NOTE 1
    assert outcome.stop_reason == "simulator_end_call"
    assert len(adapter.uploads) == 1


def test_dispatch_agent_name_and_livekit_url_flow_into_the_built_spec(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        config={cr.LIVEKIT_URL_CONFIG_KEY: "wss://custom.livekit.cloud"},
    )
    _write_scenario_doc(
        context.bundle_dir, scenario_key="k1", instruction="Do the thing."
    )

    captured: dict[str, Any] = {}

    async def place_call(spec):
        captured["spec"] = spec
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    spec = captured["spec"]
    agent_definition = spec.environment.config["agent_definition"]
    livekit_runtime = spec.environment.config["livekit_runtime"]
    assert agent_definition["agent_name"] == "agent-w0"
    assert agent_definition["system_prompt"] == "Do the thing."
    # WHY prefix-match, not exact-match: this asserts what THIS runner puts on the spec, which is
    # exactly the pinned deterministic scheme -- but engines/livekit.py::_resolve_room_name appends
    # its own suffix in managed room_mode before the room is actually dialed, so a reader must not
    # take this string as the full on-the-wire room name.
    assert livekit_runtime["room_name"].startswith("harness-job-abcd-a1-k1-s1")
    assert livekit_runtime["url"] == "wss://custom.livekit.cloud/"
    assert (
        spec.environment.config["params"]["agent_first_silence_timeout_seconds"] == 60.0
    )
    assert spec.environment.config["params"]["min_turn_messages"] == 6


def test_the_spec_is_built_off_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    """Choosing the caller's voice may wait on Cartesia; the scheduler's loop keeps running meanwhile."""
    import threading

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1", instruction="Do the thing.")
    built = cr._build_spec
    seen: dict[str, Any] = {}

    def slow_build(**kwargs):
        ran = threading.Event()
        seen["loop"].call_soon_threadsafe(ran.set)
        # On the loop's own thread the callback could not run until this returned.
        seen["loop_ran"] = ran.wait(timeout=2)
        return built(**kwargs)

    async def place_call(spec):
        return _report()

    async def run():
        seen["loop"] = asyncio.get_running_loop()
        await runner.run(_FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))

    monkeypatch.setattr(cr, "_build_spec", slow_build)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    asyncio.run(run())
    assert seen["loop_ran"] is True


@pytest.mark.parametrize("call_key", ["call-key", ""])
def test_the_voice_check_uses_the_calls_private_key(tmp_path: Path, monkeypatch, call_key) -> None:
    from fi.alk.harness import simulator_voice

    keys: list[str] = []
    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)
    monkeypatch.setattr(simulator_voice, "_cartesia_voice_served", lambda voice, key: keys.append(key) or True)
    cr._build_spec(
        run_id="r1",
        room_name="room",
        agent_name="agent-w0",
        doc={"instruction": "Book a ride.", "persona": {"name": "Noor", "gender": "female"}},
        livekit_url="wss://example.livekit.cloud",
        call_timeout_seconds=60.0,
        run_seconds=60.0,
        recordings_root=tmp_path,
        simulator_config={"simulator_tts_provider": "cartesia"},
        environ={"CARTESIA_API_KEY": call_key, "DEEPGRAM_API_KEY": "dg"},
    )
    # The private per-call key reaches the check without being exported to this process.
    assert keys[:1] == [call_key]
    assert "CARTESIA_API_KEY" not in os.environ


@pytest.mark.parametrize(
    ("connector", "target_key", "target_id", "provider_key", "transport"),
    [
        ("vapi", "assistant_id", "assistant-123", "VAPI_API_KEY", "vapi_websocket"),
        ("retell", "agent_id", "agent-123", "RETELL_API_KEY", "retell_webcall"),
    ],
)
def test_provider_connect_only_builds_direct_target_spec(
    tmp_path: Path,
    connector: str,
    target_key: str,
    target_id: str,
    provider_key: str,
    transport: str,
) -> None:
    secrets = {**_ALL_SECRETS, provider_key: "provider-key"}
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector=connector,
        config={
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://custom.livekit.cloud",
            target_key: target_id,
        },
        secrets=secrets,
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="provider-call")
    captured: dict[str, Any] = {}

    async def place_call(spec):
        captured["spec"] = spec
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(runner, _FakeScenario("provider-call"), _runtime())

    definition = captured["spec"].environment.config["agent_definition"]
    assert definition["target"][target_key] == target_id
    assert definition["target"]["provider"] == connector
    assert definition["transport"]["kind"] == transport
    # Provider-hosted targets own their end-call tool. Five alternating messages are sufficient
    # for a complete agent-first clarification flow; no sixth caller acknowledgement is possible
    # after the provider disconnects.
    assert captured["spec"].environment.config["params"]["min_turn_messages"] == 5


@pytest.mark.parametrize("connector", ["phone", "vapi", "retell"])
def test_phone_connect_only_dials_with_platform_sip_credentials(
    tmp_path: Path, connector: str
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector=connector,
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config={
            "phone_number": "+14155551234",
            "target_system_prompt": "You help callers book appointments.",
            **(
                {"assistant_id": "existing-agent"}
                if connector == "vapi"
                else {"agent_id": "existing-agent"}
                if connector == "retell"
                else {}
            ),
        },
        secrets={"VAPI_API_KEY": "test-vapi", "RETELL_API_KEY": "test-retell"},
        simulator_secrets={
            "LIVEKIT_URL": "wss://platform-livekit.example",
            "LIVEKIT_API_KEY": "platform-livekit-key",
            "LIVEKIT_API_SECRET": "platform-livekit-secret",
            "DEEPGRAM_API_KEY": "platform-deepgram-key",
            "GEMINI_API_KEY": "platform-gemini-key",
            "SIP_OUTBOUND_TRUNK_ID": "trunk-platform",
            "SIP_OUTBOUND_FROM_NUMBER": "+14155550000",
        },
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="phone-call")
    captured: dict[str, Any] = {}

    async def place_call(spec):
        captured["spec"] = spec
        return _report()

    runner = cr.CallRunnerImpl(
        FakeAdapter(), context, place_call=place_call, environ={}
    )
    _run(runner, _FakeScenario("phone-call"), _runtime())

    definition = captured["spec"].environment.config["agent_definition"]
    transport = definition["transport"]
    assert transport["kind"] == "sip_outbound"
    assert transport["sip_trunk_id"] == "trunk-platform"
    assert transport["sip_number"] == "+14155550000"
    assert transport["sip_call_to"] == "+14155551234"
    assert definition["system_prompt"] == "You help callers book appointments."
    assert captured["spec"].environment.config["params"]["min_turn_messages"] == 5


def test_phone_connect_only_authoring_uses_only_supplied_prompt() -> None:
    job = _job(
        connector="phone",
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config={
            "phone_number": "+14155551234",
            "target_system_prompt": "You help callers book appointments.",
        },
    )
    assert _load_provider_import_profile(job, None) == {
        "provider": "phone",
        "modality": "voice",
        "phone_number": "+14155551234",
        "system_prompt": "You help callers book appointments.",
        "tools": [],
    }


_LIVEKIT_HOSTED_CONFIG = {
    cr.LIVEKIT_URL_CONFIG_KEY: "wss://customer.livekit.cloud",
    "agent_name": "returns-agent",
    "target_system_prompt": "You handle returns.",
}


@pytest.mark.parametrize(
    ("config", "error"),
    [
        (
            {"target_system_prompt": "You handle returns."},
            "livekit_connect_only_requires_agent_name",
        ),
        (
            {"agent_name": "returns-agent"},
            "livekit_connect_only_requires_target_system_prompt",
        ),
        (
            {"agent_name": "returns-agent", "target_system_prompt": "x" * 65537},
            "livekit_connect_only_requires_target_system_prompt",
        ),
    ],
)
def test_livekit_connect_only_requires_agent_name_and_prompt(
    config: dict[str, Any], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        AgentConnection(
            connector="livekit", mode=ProviderExecutionMode.CONNECT_ONLY, config=config
        )


def test_livekit_connect_only_authoring_uses_the_pasted_prompt_and_drops_secrets(
    tmp_path: Path,
) -> None:
    secrets = tmp_path / "authoring-target-secrets.json"
    secrets.write_text('{"LIVEKIT_API_KEY": "lk-key"}', encoding="utf-8")
    job = _job(
        connector="livekit",
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config=dict(_LIVEKIT_HOSTED_CONFIG),
    )

    assert _load_provider_import_profile(job, secrets) == {
        "provider": "livekit",
        "modality": "voice",
        "agent_name": "returns-agent",
        "system_prompt": "You handle returns.",
        "tools": [],
    }
    assert not secrets.exists()


def test_livekit_connect_only_dispatches_the_configured_agent_name(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config=dict(_LIVEKIT_HOSTED_CONFIG),
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="livekit-call")
    captured: dict[str, Any] = {}

    async def place_call(spec):
        captured["spec"] = spec
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("livekit-call"),
        _runtime(metadata={"livekit_agent_name": "agent-from-source"}),
    )

    config = captured["spec"].environment.config
    assert config["agent_definition"]["agent_name"] == "returns-agent"
    assert config["livekit_runtime"]["url"] == "wss://customer.livekit.cloud/"


def test_phone_connect_only_rejects_customer_dialer_override() -> None:
    with pytest.raises(ValueError, match="phone_dialer_config_is_platform_owned"):
        AgentConnection(
            connector="phone",
            mode=ProviderExecutionMode.CONNECT_ONLY,
            config={
                "phone_number": "+14155551234",
                "target_system_prompt": "You help callers book appointments.",
                "sip_outbound_from_number": "+14155559999",
            },
        )


@pytest.mark.parametrize(
    ("connector", "extra_config", "expected_error"),
    [
        (
            "phone",
            {"target_system_prompt": "You help callers book appointments."},
            "phone_connect_only_requires_e164_phone_number",
        ),
        (
            "vapi",
            {"assistant_id": "existing-assistant"},
            "provider_phone_requires_e164_phone_number",
        ),
        (
            "retell",
            {"agent_id": "existing-agent"},
            "provider_phone_requires_e164_phone_number",
        ),
    ],
)
@pytest.mark.parametrize("phone_number", ["+1234", "+123456", "+1234567890123456"])
def test_connect_only_phone_number_rejects_invalid_e164_lengths(
    connector: str,
    extra_config: dict[str, Any],
    expected_error: str,
    phone_number: str,
) -> None:
    with pytest.raises(ValueError, match=expected_error):
        AgentConnection(
            connector=connector,
            mode=ProviderExecutionMode.CONNECT_ONLY,
            config={"phone_number": phone_number, **extra_config},
        )


@pytest.mark.parametrize(
    ("connector", "extra_config"),
    [
        ("phone", {"target_system_prompt": "You help callers book appointments."}),
        ("vapi", {"assistant_id": "existing-assistant"}),
        ("retell", {"agent_id": "existing-agent"}),
    ],
)
@pytest.mark.parametrize(
    "phone_number", ["+1234567", "+14155551234", "+123456789012345"]
)
def test_connect_only_phone_number_accepts_valid_e164_lengths(
    connector: str,
    extra_config: dict[str, Any],
    phone_number: str,
) -> None:
    connection = AgentConnection(
        connector=connector,
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config={"phone_number": phone_number, **extra_config},
    )
    assert connection.config["phone_number"] == phone_number


def test_phone_connect_only_does_not_launch_customer_source(tmp_path: Path) -> None:
    job = _job(
        connector="phone",
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config={
            "phone_number": "+14155551234",
            "target_system_prompt": "You help callers book appointments.",
        },
    ).model_copy(
        update={
            "source": RepositorySource(
                kind=SourceKind.PROVIDER, visibility=SourceVisibility.PUBLIC
            )
        }
    )
    plan = resolve_environment_plan(tmp_path, job)
    assert plan.packaging == "provider_connect_only"
    assert plan.control_service is None


def test_phone_connect_only_requires_platform_sip_not_target_sip(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector="phone",
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config={
            "phone_number": "+14155551234",
            "target_system_prompt": "You help callers book appointments.",
        },
        secrets={
            "SIP_OUTBOUND_TRUNK_ID": "customer-trunk",
            "SIP_OUTBOUND_FROM_NUMBER": "+14155550000",
        },
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="phone-call")
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ={})
    with pytest.raises(CallAborted, match="SIP_OUTBOUND_TRUNK_ID"):
        _run(runner, _FakeScenario("phone-call"), _runtime())


def test_provider_import_calls_runtime_clone_instead_of_source_target(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector="vapi",
        mode=ProviderExecutionMode.PROVIDER_IMPORT,
        config={
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://custom.livekit.cloud",
            "assistant_id": "source-assistant",
        },
        secrets={**_ALL_SECRETS, "VAPI_API_KEY": "provider-key"},
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="provider-import-call")
    captured: dict[str, Any] = {}

    async def place_call(spec):
        captured["spec"] = spec
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("provider-import-call"),
        _runtime(metadata={"provider_target_id": "cloned-assistant"}),
    )

    definition = captured["spec"].environment.config["agent_definition"]
    assert definition["target"]["assistant_id"] == "cloned-assistant"


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"provider_target_id": "source-assistant"},
        {
            "provider_target_id": "other-source",
            "provider_import_source_target_id": "other-source",
        },
    ],
    ids=["rebuilt-without-clone", "source-as-clone", "recorded-source-as-clone"],
)
def test_provider_import_without_its_clone_never_calls_the_source_target(
    tmp_path: Path, metadata: dict[str, Any]
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector="vapi",
        mode=ProviderExecutionMode.PROVIDER_IMPORT,
        config={
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://custom.livekit.cloud",
            "assistant_id": "source-assistant",
        },
        secrets={**_ALL_SECRETS, "VAPI_API_KEY": "provider-key"},
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="provider-import-call")
    placed: list[Any] = []

    async def place_call(spec):
        placed.append(spec)
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    with pytest.raises(CallAborted, match="provider_clone_unavailable"):
        _run(
            runner,
            _FakeScenario("provider-import-call"),
            _runtime(metadata=metadata),
        )

    assert placed == []


_BUNDLE_TARGET_SPECS = {
    "provider_import": {
        "type": "vapi",
        "source_target_id": "source-assistant",
        "public_capability": "tools",
    },
    "provider_lifecycle": {"type": "vapi", "public_capability": "tools"},
}


def _write_bundle_target(bundle_dir: Path, key: str) -> None:
    (bundle_dir / "manifest.json").write_text(
        json.dumps({"metadata": {key: _BUNDLE_TARGET_SPECS[key]}}),
        encoding="utf-8",
    )


@pytest.mark.parametrize("mode", [None, ProviderExecutionMode.CONNECT_ONLY])
@pytest.mark.parametrize("key", sorted(_BUNDLE_TARGET_SPECS))
def test_a_bundle_that_provisions_its_target_calls_the_clone_in_any_job_mode(
    tmp_path: Path, key: str, mode: ProviderExecutionMode | None
) -> None:
    # A release bundle declares its target whatever mode the job was submitted in.
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector="vapi",
        mode=mode,
        config={
            cr.LIVEKIT_URL_CONFIG_KEY: "wss://custom.livekit.cloud",
            "assistant_id": "source-assistant",
        },
        secrets={**_ALL_SECRETS, "VAPI_API_KEY": "provider-key"},
    )
    _write_bundle_target(context.bundle_dir, key)
    _write_scenario_doc(context.bundle_dir, scenario_key="provider-import-call")
    placed: list[Any] = []

    async def place_call(spec):
        placed.append(spec)
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    with pytest.raises(CallAborted, match="provider_clone_unavailable"):
        _run(runner, _FakeScenario("provider-import-call"), _runtime())
    assert placed == []

    _run(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("provider-import-call"),
        _runtime(metadata={"provider_target_id": "cloned-assistant"}),
    )

    definition = placed[0].environment.config["agent_definition"]
    assert definition["target"]["assistant_id"] == "cloned-assistant"


@pytest.mark.parametrize(
    ("connector", "target_key"), [("vapi", "assistant_id"), ("retell", "agent_id")]
)
def test_a_phone_dial_on_a_bundle_that_imports_its_target_dials_the_number(
    tmp_path: Path, connector: str, target_key: str
) -> None:
    # A phone dial reaches the number, so a world with no clone still places it.
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector=connector,
        mode=ProviderExecutionMode.CONNECT_ONLY,
        config={
            "phone_number": "+14155551234",
            "target_system_prompt": "You help callers book appointments.",
            target_key: "source-assistant",
        },
        secrets={"VAPI_API_KEY": "test-vapi", "RETELL_API_KEY": "test-retell"},
        simulator_secrets={
            "LIVEKIT_URL": "wss://platform-livekit.example",
            "LIVEKIT_API_KEY": "platform-livekit-key",
            "LIVEKIT_API_SECRET": "platform-livekit-secret",
            "DEEPGRAM_API_KEY": "platform-deepgram-key",
            "GEMINI_API_KEY": "platform-gemini-key",
            "SIP_OUTBOUND_TRUNK_ID": "trunk-platform",
            "SIP_OUTBOUND_FROM_NUMBER": "+14155550000",
        },
    )
    _write_bundle_target(context.bundle_dir, "provider_import")
    _write_scenario_doc(context.bundle_dir, scenario_key="phone-call")
    placed: list[Any] = []

    async def place_call(spec):
        placed.append(spec)
        return _report()

    runner = cr.CallRunnerImpl(
        FakeAdapter(), context, place_call=place_call, environ={}
    )
    _run(runner, _FakeScenario("phone-call"), _runtime())

    transport = placed[0].environment.config["agent_definition"]["transport"]
    assert transport["kind"] == "sip_outbound"
    assert transport["sip_call_to"] == "+14155551234"


def test_scenario_attempt_counter_increments_per_scenario_key_across_retries(
    tmp_path: Path,
) -> None:
    """The scheduler retries the SAME scenario_key (e.g. after evidence_missing) -- successive
    `run()` calls for one key must get distinct room names, or a LiveKit room collision follows."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    _write_scenario_doc(context.bundle_dir, scenario_key="k2")

    rooms: list[str] = []

    async def place_call(spec):
        rooms.append(spec.environment.config["livekit_runtime"]["room_name"])
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    _run(runner, _FakeScenario("k1"), runtime)
    _run(runner, _FakeScenario("k2"), runtime)
    _run(runner, _FakeScenario("k1"), runtime)

    assert rooms[0].endswith("-k1-s1")
    assert rooms[1].endswith("-k2-s1")
    assert rooms[2].endswith("-k1-s2")


# =================================================================================================
# Failure semantics -- the three cases the brief pins.
# =================================================================================================


def test_a_failed_calls_log_line_keeps_why_the_simulators_session_closed(
    tmp_path: Path, caplog
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    kept = {
        "close_reason": "error",
        "error_type": "stt_error",
        "status_code": "401",
    }
    message = (
        "The simulator's voice session closed before the conversation began: its "
        "speech-to-text failed"
    )

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="livekit_simulator_session_closed",
                message=message,
                details={**kept, "other": "left out"},
            ),
        )

    caplog.set_level("WARNING")
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    [line] = [
        record.getMessage()
        for record in caplog.records
        if record.msg.startswith("voice_call_failed")
    ]
    assert json.loads(line.partition("details=")[2]) == kept
    # The receipt's text is the message alone: none of the details.
    assert str(aborted) == f"voice_call_not_completed: failed: {message}"


def test_agent_unavailable_status_raises_world_unavailable(tmp_path: Path) -> None:
    """Verified against engines/livekit.py: AGENT_UNAVAILABLE fires ONLY on a readiness-stage
    timeout with a session started but no target dispatched -- exactly "dispatch fails, agent
    never joins," matching the brief's explicit WorldUnavailable case."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        failure = SimulationFailure(
            stage=FailureStage.READINESS,
            code="agent_unavailable",
            message="Target agent did not become ready",
        )
        return _report(case_status=CaseStatus.AGENT_UNAVAILABLE, failure=failure)

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_world_unavailable(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert "Target agent did not become ready" in str(exc)


def test_non_completed_status_raises_call_aborted_with_partial(tmp_path: Path) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ended = started + timedelta(seconds=12)

    async def place_call(spec):
        failure = SimulationFailure(
            stage=FailureStage.RUNNING, code="case_execution_error", message="boom"
        )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=failure,
            started_at=started,
            ended_at=ended,
            transcript="",
            messages=[],
        )

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.partial is not None
    assert exc.partial.duration_ms == 12_000
    assert exc.partial.calls == ()
    assert "boom" in str(exc)


def test_non_completed_tool_trace_call_preserves_evidence_and_uploads_trace(
    tmp_path: Path, monkeypatch
) -> None:
    """A failed voice call must not discard tool evidence collected before the failure."""
    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    captured = Call(
        name="get_ride_options",
        arguments={"pickup": "SFO"},
        result={"options": ["economy"]},
        ok=True,
        error=None,
        refused=False,
        at="2026-01-01T00:00:01.000Z",
    )
    monkeypatch.setattr(
        cr, "collect_tool_trace_calls", lambda runtime, **_: (captured,)
    )

    async def place_call(spec):
        failure = SimulationFailure(
            stage=FailureStage.RUNNING,
            code="call_timeout",
            message="conversation exceeded its limit",
        )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=failure,
            transcript="user: hello",
            messages=[{"role": "user", "content": "hello"}],
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    assert exc.partial is not None
    assert exc.partial.calls == (captured,)
    trace_uploads = [
        item for item in adapter.uploads if item[0] is cr.ArtifactKind.TOOL_TRACE
    ]
    assert len(trace_uploads) == 1
    assert (
        json.loads(trace_uploads[0][2].decode().splitlines()[0])["name"]
        == "get_ride_options"
    )


def test_no_test_cases_in_report_raises_call_aborted_with_timing_only_partial(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(status=RunStatus.TIMED_OUT, no_cases=True)

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.partial is not None
    assert exc.partial.turns == 0
    assert exc.partial.calls == ()


def test_place_call_exception_raises_call_aborted_with_timing_partial_never_raw(
    tmp_path: Path,
) -> None:
    """world-handle-interface.md's partial-call rule: a generic exception must never lose timing
    (the brief: "never let a raw exception escape post-dial")."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        raise RuntimeError("engine exploded")

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.partial is not None
    assert exc.partial.started_at is not None
    assert exc.partial.ended_at is not None
    assert "engine exploded" in str(exc)


def test_translate_report_upload_failure_raises_call_aborted_with_timing_partial_never_raw(
    tmp_path: Path,
) -> None:
    """The same partial-call rule as `place_call` failing above, but for a failure INSIDE
    `_translate_report` itself (a transcript/recording read or an `upload_artifact` surprise) --
    this must also never escape `run()` raw and lose the timing the call already measured."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    class RaisingAdapter:
        async def upload_artifact(
            self, data, *, kind, scenario_key=None, deadline=None
        ):
            raise RuntimeError("upload exploded")

    async def place_call(spec):
        return _report(
            transcript="hi",
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "yo"},
            ],
        )

    runner = cr.CallRunnerImpl(RaisingAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.partial is not None
    assert exc.partial.started_at is not None
    assert exc.partial.ended_at is not None
    assert exc.partial.calls == ()
    assert "upload exploded" in str(exc)


def test_place_call_outer_timeout_raises_call_aborted_with_timing_partial(
    tmp_path: Path, monkeypatch
) -> None:
    """Forces the runner-owned `asyncio.wait_for` to actually fire (not just the SDK's own
    internal one) by shrinking every phase-overhead constant to a few milliseconds -- avoids a
    multi-minute real sleep in the test suite while still exercising the real timeout code path."""
    monkeypatch.setattr(cr, "CONNECT_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(cr, "READINESS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(cr, "CLEANUP_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(cr, "_RUN_SECONDS_PAD_SECONDS", 0.01)
    monkeypatch.setattr(cr, "_OUTER_WAIT_FOR_PAD_SECONDS", 0.01)

    _job_obj, context = _context(
        tmp_path=tmp_path,
        config={cr.LIVEKIT_URL_CONFIG_KEY: "wss://x", cr.CALL_TIMEOUT_CONFIG_KEY: 0.01},
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        await asyncio.Event().wait()  # never completes on its own

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert "voice_call_runner_timeout" in str(exc)
    assert exc.partial is not None
    assert exc.partial.calls == ()


def test_silent_agent_real_engine_shape_returns_normal_outcome_with_empty_calls(
    tmp_path: Path,
) -> None:
    """Pins the shape the real engine actually produces for a silent agent-first call
    (engines/livekit.py::_conversation_outcome): status FAILED, code "no_conversation", zero
    messages -- never a COMPLETED case with zero turns (COMPLETED requires >= min_turn_messages
    and role alternation, a shape the engine cannot produce for a silent call). Must still surface
    as a NORMAL CallOutcome with the real (zero) turn count, never a WorldUnavailable/CallAborted,
    letting the scheduler's own coverage guarantee turn it into evidence_missing."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        failure = SimulationFailure(
            stage=FailureStage.RUNNING,
            code="no_conversation",
            message="No conversation turns were committed before the inactivity deadline",
            retryable=True,
        )
        return _report(
            case_status=CaseStatus.FAILED, failure=failure, transcript="", messages=[]
        )

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert isinstance(outcome, CallOutcome)
    assert outcome.turns == 0
    assert outcome.calls == ()
    assert outcome.transcript_artifact is None  # empty transcript -- never uploaded


def test_silent_agent_conversation_silence_timeout_code_also_returns_normal_outcome(
    tmp_path: Path,
) -> None:
    """The engine's other zero-turn silent code (the agent-first silence watchdog firing before
    any turn ever lands) must map the same way as "no_conversation" above."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        failure = SimulationFailure(
            stage=FailureStage.RUNNING,
            code="conversation_silence_timeout",
            message="Agent-first conversation stalled after it began",
            retryable=True,
        )
        return _report(
            case_status=CaseStatus.FAILED, failure=failure, transcript="", messages=[]
        )

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert isinstance(outcome, CallOutcome)
    assert outcome.turns == 0
    assert outcome.calls == ()


def test_silent_agent_mapping_is_scoped_to_zero_turns_only(tmp_path: Path) -> None:
    """A short-but-nonzero conversation carrying the same failure code must NOT be laundered into
    a normal outcome -- only a genuinely zero-turn silent call qualifies; this stays a CallAborted
    exactly like any other non-completed status."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]

    async def place_call(spec):
        failure = SimulationFailure(
            stage=FailureStage.RUNNING,
            code="conversation_silence_timeout",
            message="Agent-first conversation stalled after it began",
            retryable=True,
        )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=failure,
            transcript="hi\nhello",
            messages=messages,
        )

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    exc = _run_expect_abort(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.partial is not None
    assert exc.partial.turns == 2
    assert exc.code == "target_agent_stalled"


def test_silence_after_caller_turn_is_attributed_to_target_agent(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_silence_timeout",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="assistant: Is that correct?\nuser: Yes, that is correct.",
            messages=[
                {"role": "assistant", "content": "Is that correct?"},
                {"role": "user", "content": "Yes, that is correct."},
            ],
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "target_agent_stalled"
    assert "Target agent produced no response" in str(exc)


# The payment-timeout voice trials' last turns: the agent's markdown reply, and one cut off mid-sentence.
_MARKDOWN_REPLY = (
    "Here's what I found:\n\n- **Order 1045:** Head torch, $35.00, delivered 5 days ago.\n"
    "- **Return window:** It's inside the 30-day window, with 25 days left.\n- **Refunds issued:** None"
)
_CUT_OFF_REPLY = (
    "Please don't assume the refund has gone through. I can check the order again in a little while. "
    "Would you like me to do that, or would you prefer to"
)


@pytest.mark.parametrize(
    ("last", "code"),
    [
        ("Would you like me to go ahead?", "simulator_stalled"),
        ("Refund R-1043 issued.", "simulator_stalled"),
        (_MARKDOWN_REPLY, "target_agent_stalled"),
        ("- Your refund of", "target_agent_stalled"),
        (_CUT_OFF_REPLY, "target_agent_stalled"),
    ],
)
def test_a_stall_is_attributed_from_the_last_turn(
    tmp_path: Path, last: str, code: str
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: I'd like a refund for order 1045.\nassistant: " + last,
            messages=[
                {"role": "user", "content": "I'd like a refund for order 1045."},
                {"role": "assistant", "content": last},
            ],
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == code


@pytest.mark.parametrize(
    "hold_turn",
    [
        "Please hold the line while I check on that.",
        "Please hold the line while I pull up the policy details.",
        "Let me put you on a brief hold.",
        "I'm going to place you on hold for just a moment.",
        "Could you hold on a moment?",
        "Could you please hold the line for a second?",
        "Please stay on the line while I verify that. Thank you.",
        "One moment, please, while I look that up.",
        "Give me a second to check that.",
        "Hold on, let me check that for you.",
        "Got it, thank you. I'll be right back.",
        "Please hold the line. I need to look up the policy.",
        "Please hold while I check Dr. Patel's schedule.",
        "Please hold the line while I remove the hold on your account.",
        "Thank you for that information, please hold while I check.",
        "I need to put you on a brief hold.",
        "No. Please hold while I check.",
    ],
)
def test_a_caller_hold_request_stall_is_attributed_to_simulator(
    tmp_path: Path, hold_turn: str
) -> None:
    """When the simulated caller asks the agent to hold and never resumes, blame the simulator."""
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.usage import failure_domain_for_code

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_silence_timeout",
                message="Conversation ended after silence timeout",
                retryable=True,
            ),
            transcript=f"assistant: Sure, I can help with that.\nuser: {hold_turn}",
            messages=[
                {"role": "assistant", "content": "Sure, I can help with that."},
                {"role": "user", "content": hold_turn},
            ],
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "simulator_stalled"
    assert failure_domain_for_code(exc.code) is FailureDomain.SIMULATOR
    assert "hold" in str(exc).lower()


@pytest.mark.parametrize(
    "caller_turn",
    [
        "Can you put a hold on my card?",
        "There is a hold on my account.",
        "Why is there a $50 hold on my credit card?",
        "Please lift the hold on my account.",
        "Please hold my package at the depot.",
        "Can you hold my reservation until 8 PM?",
        "Could you hold on to my reservation?",
        "Can you wait until Tuesday to ship it?",
        "Hold on, did you say $50 or $15?",
        "Hold on, tell me the total.",
        "One moment, what is your cancellation policy?",
        "Yes, that is correct.",
        "I only have one minute.",
        "They told me to hold the line.",
        "The last agent said he would be right back.",
        "Hold on a second. Okay, it's REF-6612.",
        "One moment. My policy number is 4471.",
        "Hold on. That's not the amount you quoted me.",
        "Wait, I'll take the Tuesday slot instead.",
    ],
)
def test_a_caller_turn_with_domain_hold_or_question_still_attributes_stall_to_target_agent(
    tmp_path: Path, caller_turn: str
) -> None:
    """Domain uses of 'hold' or substantive questions still blame the silent target agent."""
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.usage import failure_domain_for_code

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_silence_timeout",
                message="Conversation ended after silence timeout",
                retryable=True,
            ),
            transcript=f"assistant: How can I help?\nuser: {caller_turn}",
            messages=[
                {"role": "assistant", "content": "How can I help?"},
                {"role": "user", "content": caller_turn},
            ],
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "target_agent_stalled"
    assert failure_domain_for_code(exc.code) is FailureDomain.AGENT


def test_permanent_agent_error_after_caller_hold_request_stays_target_agent_failed(
    tmp_path: Path,
) -> None:
    """A crashed agent must remain target_agent_failed even if the caller asked to hold first."""
    from fi.alk.harness.job import FailureDomain

    _job_obj, context = _context(tmp_path=tmp_path)
    usage = _UsageSeen()
    context = replace(context, usage_reporter=usage)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='STT credit quota exhausted (429 Too Many Requests)', "
                "status_code=429, retryable=False\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_silence_timeout",
                message="Conversation ended after silence timeout",
                retryable=True,
            ),
            transcript="assistant: Sure.\nuser: Please hold the line.\n",
            messages=[
                {"role": "assistant", "content": "Sure."},
                {"role": "user", "content": "Please hold the line."},
            ],
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )
    assert aborted.code == "target_agent_failed"
    assert "STT credit quota exhausted" in str(aborted)
    assert [one["failure_domain"] for one in usage.recorded] == [FailureDomain.AGENT]


def test_a_stall_under_a_transcript_failure_and_a_failed_teardown_both_reach_the_receipt(tmp_path: Path) -> None:
    """As the payment-timeout trial afba0ff3 ended: the caller asked for the refund, the agent went quiet while its
    refund was held, the transcript could not be fully captured, and a teardown step failed."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.FINALIZING,
                code="transcript_finalization_failed",
                message="The final call transcript could not be completely captured",
                retryable=True,
            ),
            transcript="assistant: Would you like me to go ahead?\nuser: Yes, go ahead and submit the refund.",
            messages=[
                {"role": "assistant", "content": "Would you like me to go ahead?"},
                {"role": "user", "content": "Yes, go ahead and submit the refund."},
            ],
            result_metadata={
                "stop_reason": "conversation_stalled",
                "cleanup_status": "failed",
                "cleanup_errors": ["delete_room:TimeoutError"],
            },
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    # The transcript failure still decides the code; the stall and the teardown are said beside it.
    assert exc.code != "target_agent_stalled"
    message = str(exc)
    assert "could not be completely captured" in message
    assert "also stalled (target_agent_stalled: Target agent produced no response" in message
    assert "call teardown failed at delete_room:TimeoutError" in message


def test_provider_tool_failure_is_attributed_to_target_agent(tmp_path: Path) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="target_agent_tool_failed",
                message="Target agent tool 'lookup_account' failed: ENOTFOUND api.example.com",
                retryable=False,
            ),
            result_metadata={
                "evidence": [
                    {
                        "source_id": "retell-call",
                        "adapter": "retell",
                        "evidence_class": "provider_reported",
                        "metadata": {
                            "tool_calls": [
                                {
                                    "name": "lookup_account",
                                    "ok": False,
                                    "error": "ENOTFOUND api.example.com",
                                }
                            ]
                        },
                    }
                ]
            },
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "target_agent_tool_failed"
    assert "lookup_account" in str(exc)


def test_silence_after_complete_target_turn_is_attributed_to_simulator(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Continue.\nassistant: Is that correct?",
            messages=[
                {"role": "user", "content": "Continue."},
                {"role": "assistant", "content": "Is that correct?"},
            ],
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "simulator_stalled"
    assert "Simulated caller produced no response" in str(exc)


# =================================================================================================
# Evidence collection.
# =================================================================================================


def test_http_tool_seam_always_returns_no_calls() -> None:
    """CONTRACT NOTE 1: STOPPED, verified -- no invented capture proxy."""
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    assert cr._collect_http_tool_calls(runtime) == ()


def test_find_postgres_endpoint_matches_by_protocol_not_a_fixed_slug_name() -> None:
    """Corrects the brief's literal `runtime.endpoints["database"]` wording: capability slugs are
    bundle-author-chosen (verified against `build_endpoints`/`_find_postgres_endpoint` in
    hosted_entrypoint.py) -- a bundle naming its slug anything else must still resolve."""
    endpoint = _postgres_endpoint()
    runtime = _runtime(endpoints={"orders_store": endpoint})
    found = cr._find_postgres_endpoint(runtime)
    assert found is endpoint


def test_find_postgres_endpoint_returns_none_when_absent() -> None:
    runtime = _runtime(
        endpoints={
            "queue": RuntimeEndpoint(
                capability="queue", protocol="amqp", address="amqp://x"
            )
        }
    )
    assert cr._find_postgres_endpoint(runtime) is None


class _FakeCursor:
    def __init__(self, rows: list[tuple[Any, ...]], columns: list[str]) -> None:
        self._rows = rows
        self.description = [(name,) for name in columns]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None


class _FakeConnection:
    def __init__(self, rows: list[tuple[Any, ...]], columns: list[str]) -> None:
        self._rows = rows
        self._columns = columns
        self.executed: list[str] = []

    def execute(self, statement: str, params: Any = None) -> _FakeCursor:
        self.executed.append(statement)
        if "_alk_trace_failures" in statement:  # no call ran untraced
            return _FakeCursor([(False,)], ["present"])
        if "to_regclass" in statement:
            # A world without the trial tables yet: the catalog read finds none of their columns.
            return _FakeCursor([], ["relname", "attname"])
        if "_alk_worker_stops" in statement:
            # No worker was stopped: the rows are the door's log, not stops.
            return _FakeCursor([], self._columns)
        return _FakeCursor(self._rows, self._columns)

    def __enter__(self) -> "_FakeConnection":
        return self

    def __exit__(self, *exc_info: Any) -> bool:
        return False


class _FakePsycopg:
    def __init__(self, rows: list[tuple[Any, ...]], columns: list[str]) -> None:
        self._rows = rows
        self._columns = columns
        self.connections: list[_FakeConnection] = []

    def connect(self, dsn: str, **kwargs: Any) -> _FakeConnection:
        connection = _FakeConnection(self._rows, self._columns)
        self.connections.append(connection)
        return connection


class _RaisingPsycopg:
    class Error(Exception):
        pass

    def connect(self, dsn: str, **kwargs: Any) -> Any:
        raise self.Error("connection refused")


def test_tool_trace_keeps_the_door_s_outcome_apart_from_a_failure(monkeypatch) -> None:
    """A row the door wrote says whether the world refused the call or it broke before running."""
    columns = ["name", "arguments", "result", "ok", "error", "at", "outcome", "refusal_code"]
    rows = [
        ("cancel_order", {}, None, False, "already shipped", 1.0, "refused", "world_rule"),
        ("refund", {}, None, False, "refund is not permitted", 2.0, "refused", "not_permitted"),
        ("lookup", {}, None, False, "TypeError: unavailable", 3.0, "faulted", None),
        ("legacy", {}, None, False, "not found", 4.0, None, None),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    calls = cr.collect_tool_trace_calls(_runtime(endpoints={"database": _postgres_endpoint()}))
    assert [(c.name, c.refused, c.refusal_code) for c in calls] == [
        ("cancel_order", True, "world_rule"),
        ("refund", True, "not_permitted"),
        ("lookup", False, ""),
        ("legacy", True, ""),
    ]


def test_tool_trace_translates_rows_and_applies_v1_refused_rule(monkeypatch) -> None:
    """world-handle-interface.md V1 rule: `refused = not ok` (a trace cannot distinguish refusal
    from crash)."""
    columns = ["name", "arguments", "result", "ok", "error", "at"]
    rows = [
        ("lookup_order", {"id": "1"}, {"status": "shipped"}, True, "", 100.5),
        ("cancel_order", {"id": "2"}, None, False, "not found", 101.0),
    ]
    fake = _FakePsycopg(rows, columns)
    monkeypatch.setitem(sys.modules, "psycopg", fake)

    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    calls = cr.collect_tool_trace_calls(runtime)

    assert calls == (
        Call(
            name="lookup_order",
            arguments={"id": "1"},
            result={"status": "shipped"},
            ok=True,
            error="",
            refused=False,
            at=100.5,
        ),
        Call(
            name="cancel_order",
            arguments={"id": "2"},
            result=None,
            ok=False,
            error="not found",
            refused=True,
            at=101.0,
        ),
    )


def test_tool_trace_keeps_the_path_the_tool_proxy_logged(monkeypatch) -> None:
    columns = ["id", "name", "endpoint", "arguments", "result", "ok", "error", "at"]
    rows = [(1, "search", "/orders/search", {}, None, True, "", 1.0)]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})

    assert cr.collect_tool_trace_calls(runtime)[0].endpoint == "/orders/search"


def test_tool_trace_reads_only_the_agent_s_own_actions_as_its_calls(
    monkeypatch,
) -> None:
    old = ["name", "arguments", "result", "ok", "error", "at"]
    agent_rows = [
        ("lookup_order", {"id": "1"}, {"status": "shipped"}, True, "", 100.5),
        ("cancel_order", {"id": "2"}, None, False, "not found", 101.0),
    ]
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(agent_rows, old))
    before = cr.collect_tool_trace_calls(runtime)

    columns = [*old, "action_id", "actor_id", "worker_id", "outcome"]
    rows = [
        (*agent_rows[0], "a1", "agent", None, "committed"),
        (
            "approve",
            {"item": "1"},
            {"ok": True},
            True,
            "",
            100.7,
            "a2",
            "reviewer",
            None,
            "committed",
        ),
        (*agent_rows[1], "a3", "agent", None, "refused"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    after = cr.collect_tool_trace_calls(runtime)
    # The new rows also say which channel each call came in on (a null worker_id is the shared address).
    assert [one.channel for one in after] == ["", ""]
    assert [replace(one, channel=None) for one in after] == list(before)
    assert [one.name for one in before] == ["lookup_order", "cancel_order"]


def test_tool_trace_read_failure_degrades_to_no_calls_never_crashes(
    monkeypatch,
) -> None:
    """No producer exists yet (CONTRACT NOTE 2) -- a missing table / connection failure must
    degrade to `()`, never raise past this function."""
    monkeypatch.setitem(sys.modules, "psycopg", _RaisingPsycopg())
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    assert cr.collect_tool_trace_calls(runtime) == ()


def test_tool_trace_missing_endpoint_degrades_to_no_calls() -> None:
    runtime = _runtime(endpoints={})
    assert cr.collect_tool_trace_calls(runtime) == ()


def test_a_strict_tool_trace_read_says_the_capture_failed(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "psycopg", _RaisingPsycopg())
    with pytest.raises(cr.ToolCaptureFailed, match="tool_trace read failed"):
        cr.collect_tool_trace_calls(
            _runtime(endpoints={"database": _postgres_endpoint()}), strict=True
        )
    with pytest.raises(cr.ToolCaptureFailed, match="no world database"):
        cr.collect_tool_trace_calls(_runtime(endpoints={}), strict=True)


def test_a_strict_trace_file_read_fails_only_on_a_file_it_cannot_read(
    tmp_path: Path, monkeypatch
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})
    # No file: the agent called no tool, or nothing wrote one. Neither is a failed read.
    assert cr.collect_file_tool_calls(runtime, strict=True) == ()
    _trace_lines(trace, {"name": "lookup", "arguments": {}})

    def refuse(*_args: Any, **_kwargs: Any) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(type(trace), "read_text", refuse)
    assert cr.collect_file_tool_calls(runtime) == ()
    with pytest.raises(cr.ToolCaptureFailed, match="tool_trace file unreadable"):
        cr.collect_file_tool_calls(runtime, strict=True)


@pytest.mark.parametrize(
    "lines,failed,names",
    [
        pytest.param(['{"name": "lookup", "argu'], True, [], id="cut-json-line"),
        pytest.param(['["lookup"]'], True, [], id="not-an-object"),
        pytest.param(['{"arguments": {}}'], True, [], id="no-name"),
        pytest.param(
            ['{"name": "lookup", "arguments": {}}', '{"name": "book", "argu'],
            True,
            ["lookup"],
            id="one-bad-line-among-good",
        ),
        pytest.param(["", "   "], False, [], id="blank-lines-only"),
    ],
)
def test_a_trace_file_with_an_unreadable_record_is_a_failed_capture(
    tmp_path: Path, lines: list[str], failed: bool, names: list[str]
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
    runtime = _runtime(metadata={"tool_trace_path": str(trace)})

    # Lenient reads drop what they cannot parse, as before.
    assert [call.name for call in cr.collect_file_tool_calls(runtime)] == names
    if failed:
        with pytest.raises(cr.ToolCaptureFailed, match="unreadable record"):
            cr.collect_file_tool_calls(runtime, strict=True)
    else:
        calls = cr.collect_file_tool_calls(runtime, strict=True)
        assert [call.name for call in calls] == names


class _NoTablePsycopg:
    """Connects, then finds no `_alk_tool_trace` table, as a world whose seed never ran."""

    class UndefinedTable(Exception):
        sqlstate = "42P01"

    def connect(self, dsn: str, **kwargs: Any) -> Any:
        missing = self.UndefinedTable('relation "_alk_tool_trace" does not exist')

        class Connection:
            def execute(self, *_args: Any, **_kwargs: Any) -> Any:
                raise missing

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc_info: Any) -> bool:
                return False

        return Connection()


@pytest.mark.parametrize("seam", [EvidenceSeam.HTTP_TOOL, EvidenceSeam.TOOL_TRACE])
def test_voice_trials_on_one_world_each_count_their_own_calls_when_the_trace_file_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: EvidenceSeam
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=seam)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    trace_path = tmp_path / "agent-tool-calls.jsonl"
    _kept(monkeypatch, trace_path)
    made = iter([1, 2, 2])

    async def place_call(spec):
        _agent_calls(trace_path, next(made), at=100.0)
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    runtime = _runtime(
        metadata={"livekit_agent_name": "agent-w0", "tool_trace_path": str(trace_path)}
    )
    counted = [len(_run(runner, _FakeScenario("k1"), runtime).calls) for _ in range(3)]

    assert counted == [1, 2, 2]


@pytest.mark.parametrize(
    "seam,trace,database,failed,captured",
    [
        pytest.param(
            EvidenceSeam.HTTP_TOOL, "none", None, False, [], id="http-tool-empty"
        ),
        pytest.param(
            EvidenceSeam.HTTP_TOOL,
            "unreadable",
            None,
            True,
            [],
            id="trace-file-unreadable",
        ),
        pytest.param(
            EvidenceSeam.TOOL_TRACE, "none", "empty", False, [], id="tool-trace-empty"
        ),
        pytest.param(
            EvidenceSeam.TOOL_TRACE,
            "none",
            "down",
            True,
            [],
            id="tool-trace-connection-refused",
        ),
        pytest.param(
            EvidenceSeam.TOOL_TRACE,
            "none",
            "no-table",
            True,
            [],
            id="tool-trace-table-missing",
        ),
        pytest.param(
            EvidenceSeam.TOOL_TRACE,
            "unreadable",
            "rows",
            True,
            ["lookup"],
            id="trace-file-unreadable-but-the-seam-captured",
        ),
        pytest.param(
            EvidenceSeam.TOOL_TRACE,
            "spans",
            "down",
            False,
            ["ask_writer", "draft_note"],
            id="span-lines-with-the-database-down",
        ),
        # A hand-off is kept for the record but is not a call checks grade, so it does not
        # stand in for the database the seam could not read.
        pytest.param(
            EvidenceSeam.TOOL_TRACE,
            "handoff",
            "down",
            True,
            ["Draft checker"],
            id="handoff-only-with-the-database-down",
        ),
        pytest.param(
            EvidenceSeam.TOOL_TRACE,
            "handoff",
            "empty",
            False,
            ["Draft checker"],
            id="handoff-only-with-the-database-read",
        ),
        pytest.param(
            EvidenceSeam.HTTP_TOOL, "cut-handoff", None, True, ["Draft checker"], id="cut-line-beside-a-handoff"
        ),
        pytest.param(EvidenceSeam.HTTP_TOOL, "cut-call", None, True, ["lookup"], id="cut-line-beside-a-call"),
        # A trace that is not UTF-8 cannot be split into this trial's lines at all (`TraceNotText`).
        pytest.param(EvidenceSeam.HTTP_TOOL, "torn-utf8", None, True, [], id="trace-file-not-utf8"),
        pytest.param(
            EvidenceSeam.HTTP_TOOL, "cut", None, True, [], id="trace-file-of-cut-lines"
        ),
    ],
)
def test_a_completed_call_says_whether_its_tool_capture_failed(
    tmp_path: Path,
    monkeypatch,
    seam: EvidenceSeam,
    trace: str,
    database: str | None,
    failed: bool,
    captured: list[str],
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=seam)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    trace_path = tmp_path / "agent-tool-calls.jsonl"
    columns = ["name", "arguments", "result", "ok", "error", "at"]
    if database == "down":
        monkeypatch.setitem(sys.modules, "psycopg", _RaisingPsycopg())
    elif database == "no-table":
        monkeypatch.setitem(sys.modules, "psycopg", _NoTablePsycopg())
    elif database is not None:
        rows = [("lookup", {}, "ok", True, "", 1.0)] if database == "rows" else []
        monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    read_text = Path.read_text

    def read_unless_refused(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == trace_path:
            raise PermissionError("denied")
        return read_text(self, *args, **kwargs)

    async def place_call(spec):
        # Written during the call, after the runner cleared the previous attempt's file.
        if trace == "unreadable":
            _trace_lines(trace_path, {"name": "lookup", "arguments": {}})
            monkeypatch.setattr(type(trace_path), "read_text", read_unless_refused)
        elif trace == "spans":
            _trace_lines(trace_path, *_SPAN_LINES)
        elif trace == "handoff":
            _trace_lines(trace_path, _HANDOFF_LINE)
        elif trace in {"cut-handoff", "cut-call", "torn-utf8"}:
            _trace_lines(trace_path, _HANDOFF_LINE if trace == "cut-handoff" else {"name": "lookup"})
            with trace_path.open("ab") as stream:
                stream.write(b'{"name":"\xe2\x82' if trace == "torn-utf8" else b"{\n")
        elif trace == "cut":
            trace_path.write_text('{"name": "lookup", "argu\n', encoding="utf-8")
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(
            metadata={
                "livekit_agent_name": "agent-w0",
                "tool_trace_path": str(trace_path),
            },
            endpoints={"database": _postgres_endpoint()} if database else None,
        ),
    )

    assert outcome.tool_capture_failed is failed
    assert [call.name for call in outcome.calls] == captured


@pytest.mark.parametrize(
    "seam,armed,trace,kept,collected",
    [
        # The tracer is in place for every declared tool and the trial wrote nothing: no call is a result, whether
        # the harness could remove the trace between trials or not.
        pytest.param(None, ["lookup", "refund"], None, False, True, id="trace-removed-and-no-call"),
        pytest.param(None, ["lookup", "refund"], None, True, True, id="trace-kept-and-no-call"),
        # A trace file being there says nothing: a hand-off line wrote it, or an earlier trial, with no tracer in place.
        pytest.param(None, None, "handoff", False, False, id="file-of-a-hand-off-line-only"),
        pytest.param(None, None, None, True, False, id="trace-kept-with-the-tracer-not-installed"),
        pytest.param(None, ["lookup"], None, False, False, id="one-declared-tool-not-traced"),
        pytest.param(None, ["lookup", "refund"], "cut", False, False, id="this-trials-line-is-cut"),
        # The seam with no capture surface never reads whole.
        pytest.param(EvidenceSeam.HTTP_TOOL, ["lookup", "refund"], None, False, False, id="http-tool-seam"),
    ],
)
def test_a_file_traced_call_with_no_tool_call_is_a_result_only_where_every_declared_tool_is_traced(
    tmp_path: Path, monkeypatch, seam, armed, trace: str | None, kept: bool, collected: bool
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=seam)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    contract = context.bundle_dir / "contract.json"
    body = json.loads(contract.read_text()) if contract.is_file() else {}
    entries = [{"tool": name, "mode": "import", "module": "agent", "callable": name} for name in ("lookup", "refund")]
    contract.write_text(json.dumps({**body, "tool_entrypoints": entries}))
    trace_path = tmp_path / "agent-tool-calls.jsonl"
    if armed is not None:
        # Written by the agent's process when its tracer starts (`livekit_tool_trace_bootstrap._note_armed`).
        Path(str(trace_path) + ".armed").write_text(json.dumps({"tracer": "declared_tools", "tools": armed}) + "\n")
    if kept:
        # Under per-user isolation the harness cannot remove the agent's trace between trials.
        _trace_lines(trace_path, {"name": "lookup", "arguments": {}, "at": 1.0})
        unlink = Path.unlink

        def unlink_unless_kept(self: Path, *args: Any, **kwargs: Any) -> None:
            if self == trace_path:
                raise PermissionError("denied")
            unlink(self, *args, **kwargs)

        monkeypatch.setattr(type(trace_path), "unlink", unlink_unless_kept)

    async def place_call(spec):
        if trace == "handoff":
            _trace_lines(trace_path, _HANDOFF_LINE)
        elif trace == "cut":
            trace_path.write_text('{"name": "lookup", "argu\n', encoding="utf-8")
        return _report()

    outcome = _run(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0", "tool_trace_path": str(trace_path)}),
    )

    assert graded_calls(outcome.calls) == []
    assert outcome.evidence_collected is collected


@pytest.mark.parametrize(
    "mode,service,proxy_log_read,result",
    [
        # As the seal writes a tool the proxy fronts (`bundle_author_v2._tools_behind_the_proxy`).
        pytest.param("service", "tools-api", True, True, id="behind-the-proxy-and-its-log-read"),
        pytest.param("service", "tools-api", False, False, id="the-proxys-log-not-read"),
        # A tool the seal left as the reading found it calls a host the proxy does not front.
        pytest.param("unreachable", "", True, False, id="a-route-the-proxy-does-not-front"),
        pytest.param("service", "billing", True, False, id="another-service"),
    ],
)
def test_a_tool_behind_the_proxy_is_watched_only_where_the_proxys_log_was_read(
    tmp_path: Path, mode: str, service: str, proxy_log_read: bool, result: bool
) -> None:
    entry = {"tool": "refund", "mode": mode, "service": service, "endpoint": "refunds/issue"}
    (tmp_path / "contract.json").write_text(json.dumps({"tool_entrypoints": [entry]}))
    runtime = _runtime(metadata={"tool_trace_path": str(tmp_path / "agent-tool-calls.jsonl")})

    assert cr.no_call_is_a_result(runtime, tmp_path, None, proxy_log_read=proxy_log_read) is result
    # A contract that declares no tool has nothing whose silence could be a result.
    (tmp_path / "contract.json").write_text(json.dumps({"tool_entrypoints": []}))
    assert cr.no_call_is_a_result(runtime, tmp_path, None, proxy_log_read=True) is False


def test_tool_trace_result_string_form_is_truncated_at_2000_chars(monkeypatch) -> None:
    long_string = "x" * 3000
    columns = ["name", "arguments", "result", "ok", "error", "at"]
    rows = [("t", {}, long_string, True, "", 1.0)]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    calls = cr.collect_tool_trace_calls(runtime)
    assert len(calls) == 1
    assert len(calls[0].result) == 2000


def test_tool_trace_parsed_json_result_is_not_truncated(monkeypatch) -> None:
    """Per world-handle-interface.md: "result — parsed JSON where the source captured JSON, else
    a string; both result (string form) and error truncated at 2,000 chars" -- truncation applies
    to the STRING form only."""
    big_list = list(range(3000))
    columns = ["name", "arguments", "result", "ok", "error", "at"]
    rows = [("t", {}, big_list, True, "", 1.0)]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    calls = cr.collect_tool_trace_calls(runtime)
    assert calls[0].result == big_list


def test_tool_trace_holds_only_the_agents_calls(monkeypatch) -> None:
    """A world actor's action shares the trace table with the agent's calls; it is never graded as the agent's,
    and never fires an actor waiting on one of the agent's tools."""
    # The voice call actor imports LiveKit, which the newest-dependencies CI row doesn't install.
    pytest.importorskip("livekit")
    from fi.simulate.simulation.engines.call_actor_voice import world_access

    columns = [
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "actor_id",
        "outcome",
    ]
    rows = [
        ("read_record", {"id": "d1"}, {"stage": "open"}, True, "", 1.0, "agent", "ok"),
        ("approve", {"id": "d1"}, None, False, "refused", 2.0, "reviewer", "refused"),
        ("update", {"id": "d1"}, {"ok": True}, True, "", 3.0, None, None),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    assert [one.name for one in cr.collect_tool_trace_calls(runtime)] == [
        "read_record",
        "update",
    ]
    assert world_access("postgresql://x/y")() == ["read_record", "update"]


def test_tool_trace_clear_is_best_effort_and_never_raises(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "psycopg", _RaisingPsycopg())
    cr._clear_tool_trace_calls("postgresql://x/y")  # must not raise


def test_completed_call_with_tool_trace_seam_collects_evidence(
    tmp_path: Path, monkeypatch
) -> None:
    columns = ["name", "arguments", "result", "ok", "error", "at"]
    rows = [("do_thing", {}, "done", True, "", 5.0)]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report()

    runtime = _runtime(
        metadata={"livekit_agent_name": "agent-w0"},
        endpoints={"database": _postgres_endpoint()},
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    outcome = _run(runner, _FakeScenario("k1"), runtime)
    assert len(outcome.calls) == 1
    assert outcome.calls[0].name == "do_thing"


# =================================================================================================
# Credential export (WHY: the LiveKit engine reads these via ambient os.environ, not spec fields).
# =================================================================================================


def test_construction_exports_target_provider_secrets_to_environ_once(
    tmp_path: Path,
) -> None:
    fake_environ: dict[str, str] = {}
    _job_obj, context = _context(tmp_path=tmp_path)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)
    assert runner._environ[LIVEKIT_API_KEY] == "lk-key"
    assert runner._environ[LIVEKIT_API_SECRET] == "lk-secret"
    assert runner._environ[DEEPGRAM_API_KEY] == "dg-key"
    assert runner._environ[GEMINI_API_KEY] == "gm-key"


def test_vapi_control_key_is_only_exported_to_private_call_environment(tmp_path):
    _job_obj, context = _context(
        tmp_path=tmp_path,
        secrets={**_ALL_SECRETS, "VAPI_PUBLIC_API_KEY": "public-control-key"},
    )
    parent_environment = {}
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=parent_environment)
    assert runner._environ["VAPI_PUBLIC_API_KEY"] == "public-control-key"
    assert "VAPI_PUBLIC_API_KEY" not in parent_environment


def test_construction_never_exports_secrets_outside_the_target_provider_map(
    tmp_path: Path,
) -> None:
    fake_environ: dict[str, str] = {}
    secrets = dict(_ALL_SECRETS)
    secrets["UNRELATED_ALIAS"] = "should-not-export"
    _job_obj, context = _context(tmp_path=tmp_path, secrets=secrets)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)
    assert "UNRELATED_ALIAS" not in runner._environ


def test_construction_uses_platform_simulator_key_without_exposing_agent_model_key(
    tmp_path: Path,
) -> None:
    fake_environ: dict[str, str] = {}
    target = {
        LIVEKIT_API_KEY: "lk-key",
        LIVEKIT_API_SECRET: "lk-secret",
        "ANTHROPIC_API_KEY": "customer-agent-key",
    }
    simulator = {
        "SIMULATOR_DEEPGRAM_API_KEY": "platform-deepgram-key",
        "SIMULATOR_GEMINI_API_KEY": "platform-gemini-key",
    }
    _job_obj, context = _context(
        tmp_path=tmp_path,
        secrets=target,
        simulator_secrets=simulator,
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)
    assert runner._environ[DEEPGRAM_API_KEY] == "platform-deepgram-key"
    assert runner._environ[GEMINI_API_KEY] == "platform-gemini-key"
    assert "ANTHROPIC_API_KEY" not in runner._environ


def test_hosted_run_never_falls_back_to_customer_simulator_keys(tmp_path: Path) -> None:
    fake_environ: dict[str, str] = {}
    target = dict(_ALL_SECRETS)
    _job_obj, context = _context(
        tmp_path=tmp_path,
        secrets=target,
        simulator_secrets={},
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)
    assert DEEPGRAM_API_KEY not in runner._environ
    assert GEMINI_API_KEY not in runner._environ
    assert runner._missing_config is not None


def test_local_sdk_remains_byok_for_simulator_credentials(tmp_path: Path) -> None:
    fake_environ: dict[str, str] = {}
    _job_obj, context = _context(
        tmp_path=tmp_path,
        execution=ExecutionMode.LOCAL,
        simulator_secrets={},
    )
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)
    assert runner._environ[DEEPGRAM_API_KEY] == "dg-key"
    assert runner._environ[GEMINI_API_KEY] == "gm-key"


def test_platform_simulator_credentials_win_without_replacing_target_livekit(
    tmp_path: Path,
) -> None:
    fake_environ = {
        DEEPGRAM_API_KEY: "platform-deepgram",
        GEMINI_API_KEY: "platform-gemini",
        "GOOGLE_APPLICATION_CREDENTIALS": "/run/futureagi/platform-vertex.json",
        "GOOGLE_CLOUD_PROJECT": "platform-project",
    }
    _job_obj, context = _context(tmp_path=tmp_path)

    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)

    assert runner._environ[LIVEKIT_API_KEY] == "lk-key"
    assert runner._environ[LIVEKIT_API_SECRET] == "lk-secret"
    assert runner._environ[DEEPGRAM_API_KEY] == "platform-deepgram"
    assert runner._environ[GEMINI_API_KEY] == "platform-gemini"
    assert (
        runner._environ["GOOGLE_APPLICATION_CREDENTIALS"]
        == "/run/futureagi/platform-vertex.json"
    )
    assert runner._missing_config is None


def test_close_quiesces_livekit_objects_before_event_loop_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_environ: dict[str, str] = {}
    _job_obj, context = _context(tmp_path=tmp_path)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)
    collections: list[None] = []
    monkeypatch.setattr(cr.gc, "collect", lambda: collections.append(None))

    async def close_twice() -> None:
        await runner.close()
        await runner.close()

    asyncio.run(close_twice())

    assert collections == [None, None]
    assert runner._closed is True


def test_provider_voice_uses_platform_livekit_without_exposing_customer_livekit(
    tmp_path: Path,
) -> None:
    fake_environ: dict[str, str] = {}
    target = {
        RETELL_API_KEY: "customer-retell-key",
        LIVEKIT_API_KEY: "customer-livekit-must-not-export",
        LIVEKIT_API_SECRET: "customer-livekit-secret-must-not-export",
    }
    simulator = {
        "SIMULATOR_LIVEKIT_URL": "wss://platform-livekit.example",
        "SIMULATOR_LIVEKIT_API_KEY": "platform-livekit-key",
        "SIMULATOR_LIVEKIT_API_SECRET": "platform-livekit-secret",
        "SIMULATOR_DEEPGRAM_API_KEY": "platform-deepgram",
        "SIMULATOR_GEMINI_API_KEY": "platform-gemini",
    }
    _job_obj, context = _context(
        tmp_path=tmp_path,
        connector="retell",
        mode=ProviderExecutionMode.PROVIDER_IMPORT,
        config={"agent_id": "source-agent"},
        secrets=target,
        simulator_secrets=simulator,
    )

    runner = cr.CallRunnerImpl(FakeAdapter(), context, environ=fake_environ)

    assert runner._environ[LIVEKIT_API_KEY] == "platform-livekit-key"
    assert runner._environ[LIVEKIT_API_SECRET] == "platform-livekit-secret"
    assert runner._environ[RETELL_API_KEY] == "customer-retell-key"
    assert runner._livekit_url == "wss://platform-livekit.example"
    assert runner._missing_config is None


def test_auto_connector_resolves_to_livekit_from_target_secrets() -> None:
    job = _job(connector="auto")
    assert (
        cr._resolve_connector(job, {cr.LIVEKIT_URL_ALIAS: "wss://x.livekit.cloud"})
        == "livekit"
    )


def test_auto_connector_resolves_to_livekit_from_config() -> None:
    job = _job(connector="auto", config=dict(_ALL_CONFIG))
    assert cr._resolve_connector(job, {}) == "livekit"


def test_auto_connector_resolves_to_vapi_and_retell_from_target_secrets() -> None:
    job = _job(connector="auto")
    assert cr._resolve_connector(job, {cr.VAPI_API_KEY_ALIAS: "k"}) == "vapi"
    assert cr._resolve_connector(job, {cr.RETELL_API_KEY_ALIAS: "k"}) == "retell"


def test_explicit_connector_is_never_overridden() -> None:
    job = _job(connector="retell")
    assert cr._resolve_connector(job, {cr.LIVEKIT_URL_ALIAS: "wss://x"}) == "retell"


def _timed_out_runner(tmp_path: Path, turns: int):
    """A runner whose call comes back TIMED_OUT after `turns` messages."""
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    messages = [{"role": "user", "content": f"turn {i}"} for i in range(turns)]

    async def place_call(spec):
        return _report(
            status=RunStatus.TIMED_OUT,
            case_status=CaseStatus.TIMED_OUT,
            messages=messages,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_deadline",
                message="Conversation exceeded its deadline",
            ),
        )

    return cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)


def test_completed_voice_call_reports_measured_duration(tmp_path: Path) -> None:
    class Reporter:
        def __init__(self) -> None:
            self.checked: list[str] = []
            self.recorded: list[dict[str, Any]] = []

        def check(self, action: str) -> None:
            self.checked.append(action)

        def record(self, **facts: Any) -> None:
            self.recorded.append(facts)

    _job_obj, context = _context(tmp_path=tmp_path)
    reporter = Reporter()
    context = replace(context, usage_reporter=reporter)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(run_id="measured-run")

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "a-w0"}),
    )

    assert reporter.checked == ["voice_call"]
    assert len(reporter.recorded) == 1
    recorded = reporter.recorded[0]
    assert isinstance(recorded["occurred_at"], datetime)
    assert {key: value for key, value in recorded.items() if key != "occurred_at"} == {
        "action": "voice_call",
        "scenario_key": "k1",
        "amount": 0.5,
        "funding": "platform",
        "outcome": "completed",
        "failure_domain": None,
    }


def test_failed_text_call_reports_partial_tokens_and_failure_domain() -> None:
    class Reporter:
        def __init__(self) -> None:
            self.recorded: list[dict[str, Any]] = []

        def record(self, **facts: Any) -> None:
            self.recorded.append(facts)

    reporter = Reporter()
    partial = chat.Transcript(simulator_input_tokens=11, simulator_output_tokens=7)
    failure = CallAborted("simulator stalled", code="simulator_stalled")

    async def record() -> None:
        setattr(failure, "partial_transcript", partial)
        await chat._record_text_usage(
            reporter,
            scenario_key="k1",
            started=datetime.now(timezone.utc),
            funding="platform",
            transcript=None,
            failure=failure,
        )

    asyncio.run(record())

    assert reporter.recorded[0]["amount"] == 18
    assert reporter.recorded[0]["outcome"] == "failed"
    assert reporter.recorded[0]["failure_domain"] == "simulator"

    for code, domain in (
        ("target_timeout", "agent"),
        ("target_auth_failed", "agent"),
        ("target_protocol_error", "agent"),
        ("policy_protocol_error", "agent"),
        ("simulator_stalled", "simulator"),
        ("not_a_known_code", "infrastructure"),
    ):
        reporter.recorded.clear()
        failure = CallAborted("call failed", code=code)
        asyncio.run(record())
        (one,) = reporter.recorded
        assert (one["action"], one["outcome"], one["failure_domain"]) == (
            "text_call",
            "failed",
            domain,
        ), code


def test_a_timed_out_call_with_a_real_conversation_is_graded_not_aborted(
    tmp_path: Path,
) -> None:
    """An intake agent may ask thirty to fifty questions, so reaching the deadline is an ordinary
    outcome. A measured 51-turn call lost all three sub-goals to `held: null` because the timeout was
    treated as infrastructure."""
    outcome = _run(
        _timed_out_runner(tmp_path, 8),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "a-w0"}),
    )
    assert outcome is not None, (
        "a timed-out call that held a conversation must still be graded"
    )


def test_a_timed_out_call_that_never_got_going_still_aborts(tmp_path: Path) -> None:
    """The carve-out salvages evidence; it does not excuse a call that produced none."""
    aborted = _run_expect_abort(
        _timed_out_runner(tmp_path, 1),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "a-w0"}),
    )
    assert "voice_call_not_completed" in str(aborted)


def test_the_returned_outcome_keeps_the_transcript_the_judge_needs():
    """The final outcome used to be rebuilt field by field, which dropped `messages` in silence.

    A judged sub-goal about what was said then had no transcript, and the judge could only answer
    that it could not tell -- observed on a real localhost run before this was fixed.
    """
    from dataclasses import replace

    from fi.alk.harness.hosted_scheduler import CallOutcome

    said = ({"role": "user", "content": "call me back tomorrow"},)
    base = CallOutcome(
        calls=(),
        turns=12,
        started_at="2026-09-10T00:00:00.000Z",
        ended_at="2026-09-10T00:01:24.000Z",
        duration_ms=84000,
        transcript_artifact="sha256:" + "0" * 64,
        messages=said,
    )
    assert replace(base, calls=()).messages == said


def test_a_tool_result_sent_as_text_is_read_back_into_its_shape():
    from fi.alk.harness.call_runner import _structured

    assert _structured('{"id": 7}') == {"id": 7}
    assert _structured("{'id': 7}") == {"id": 7}
    assert _structured("[1, 2]") == [1, 2]
    assert _structured("[INFO] booked") == "[INFO] booked"
    assert _structured({"id": 7}) == {"id": 7}
    assert len(_structured("x" * 5000)) == 2000


# --- TH-9550, amendment 4.1 (1b): a local job's Google settings go with the job's own file ---

_JOB_ADC = json.dumps({"type": "service_account", "project_id": "job-canary"})
_JOB_GOOGLE = {
    "GOOGLE_APPLICATION_CREDENTIALS_JSON": _JOB_ADC,
    "GOOGLE_CLOUD_PROJECT": "job-project",
    "GOOGLE_CLOUD_LOCATION": "job-location",
    "GOOGLE_GENAI_USE_VERTEXAI": "true",
    "GOOGLE_API_KEY": "job-google-key-canary",
    "GEMINI_API_KEY": "job-gemini-key-canary",
    "OPENAI_API_KEY": "job-openai-key-canary",
}
_GOOGLE_SETTINGS = ("GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "GOOGLE_GENAI_USE_VERTEXAI")


def _local_call_environment(tmp_path, *, secrets, environ, simulator_secrets=None):
    _job_obj, context = _context(
        tmp_path=tmp_path,
        execution=ExecutionMode.LOCAL,
        secrets=secrets,
        simulator_secrets=simulator_secrets if simulator_secrets is not None else {},
    )
    return cr.CallRunnerImpl(FakeAdapter(), context, environ=environ)


def _assert_customer_keys_kept(call_environment):
    # The gate is about the Google settings only: the customer's keys stay (1b).
    assert call_environment["GOOGLE_API_KEY"] == "job-google-key-canary"
    assert call_environment["GEMINI_API_KEY"] == "job-gemini-key-canary"
    assert call_environment["OPENAI_API_KEY"] == "job-openai-key-canary"


def test_the_jobs_google_settings_replace_the_hosts_when_the_jobs_own_file_is_in_effect(tmp_path):
    runner = _local_call_environment(
        tmp_path,
        secrets=dict(_JOB_GOOGLE),
        environ={"GOOGLE_CLOUD_PROJECT": "host-project"},
    )

    call_environment = runner._environ

    assert runner._adc_path is not None
    assert call_environment["GOOGLE_APPLICATION_CREDENTIALS"] == str(runner._adc_path)
    assert Path(call_environment["GOOGLE_APPLICATION_CREDENTIALS"]).read_text() == _JOB_ADC
    assert call_environment["GOOGLE_CLOUD_PROJECT"] == "job-project"
    assert call_environment["GOOGLE_CLOUD_LOCATION"] == "job-location"
    assert call_environment["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
    assert "host-project" not in call_environment.values()
    _assert_customer_keys_kept(call_environment)


def test_the_jobs_google_settings_are_dropped_when_the_host_has_a_credentials_file(tmp_path):
    runner = _local_call_environment(
        tmp_path,
        secrets=dict(_JOB_GOOGLE),
        environ={
            "GOOGLE_APPLICATION_CREDENTIALS": "/host/google.json",
            "GOOGLE_CLOUD_PROJECT": "host-project",
        },
    )

    call_environment = runner._environ

    assert runner._adc_path is None
    assert call_environment["GOOGLE_APPLICATION_CREDENTIALS"] == "/host/google.json"
    assert call_environment["GOOGLE_CLOUD_PROJECT"] == "host-project"
    assert "GOOGLE_CLOUD_LOCATION" not in call_environment
    assert "GOOGLE_GENAI_USE_VERTEXAI" not in call_environment
    assert "job-project" not in call_environment.values()
    _assert_customer_keys_kept(call_environment)


def test_the_jobs_google_settings_are_dropped_without_the_jobs_own_file(tmp_path):
    secrets = {name: value for name, value in _JOB_GOOGLE.items() if "JSON" not in name}

    runner = _local_call_environment(
        tmp_path, secrets=secrets, environ={"GOOGLE_CLOUD_PROJECT": "host-project"}
    )

    call_environment = runner._environ
    assert runner._adc_path is None
    assert call_environment["GOOGLE_CLOUD_PROJECT"] == "host-project"
    assert "GOOGLE_CLOUD_LOCATION" not in call_environment
    assert "GOOGLE_GENAI_USE_VERTEXAI" not in call_environment
    _assert_customer_keys_kept(call_environment)


def test_the_jobs_google_settings_are_dropped_when_the_file_in_effect_is_the_platforms(tmp_path):
    platform_adc = json.dumps({"type": "service_account", "project_id": "platform-canary"})
    runner = _local_call_environment(
        tmp_path,
        secrets=dict(_JOB_GOOGLE),
        environ={},
        simulator_secrets={"SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": platform_adc},
    )

    call_environment = runner._environ

    assert Path(call_environment["GOOGLE_APPLICATION_CREDENTIALS"]).read_text() == platform_adc
    for name in _GOOGLE_SETTINGS:
        assert name not in call_environment


def test_the_hosts_google_settings_are_removed_when_the_jobs_own_file_is_in_effect_and_it_sends_none(
    tmp_path,
):
    # The job sends its credentials JSON and no project, location or switch; the host has all
    # three. The host's must not join the job's file.
    secrets = {"GOOGLE_APPLICATION_CREDENTIALS_JSON": _JOB_ADC}

    runner = _local_call_environment(
        tmp_path,
        secrets=secrets,
        environ={
            "GOOGLE_CLOUD_PROJECT": "host-project",
            "GOOGLE_CLOUD_LOCATION": "host-location",
            "GOOGLE_GENAI_USE_VERTEXAI": "host-switch",
        },
    )

    call_environment = runner._environ
    assert runner._adc_path is not None
    assert Path(call_environment["GOOGLE_APPLICATION_CREDENTIALS"]).read_text() == _JOB_ADC
    for name in _GOOGLE_SETTINGS:
        assert name not in call_environment
    assert not {"host-project", "host-location", "host-switch"} & set(call_environment.values())


_VERTEX_ONLY_JOB = {
    "LIVEKIT_API_KEY": "lk-key",
    "LIVEKIT_API_SECRET": "lk-secret",
    "DEEPGRAM_API_KEY": "dg-key",
    "GOOGLE_APPLICATION_CREDENTIALS_JSON": _JOB_ADC,
    "GOOGLE_CLOUD_PROJECT": "job-project",
}


def test_the_config_check_does_not_count_the_jobs_project_the_gate_drops(tmp_path):
    # The host has a credentials file and no project, so the gate drops the job's project and
    # the call runs with none. The check must say Vertex is not ready, not pass.
    runner = _local_call_environment(
        tmp_path,
        secrets=dict(_VERTEX_ONLY_JOB),
        environ={"GOOGLE_APPLICATION_CREDENTIALS": "/host/google.json"},
    )

    assert "GOOGLE_CLOUD_PROJECT" not in runner._environ
    assert runner._missing_config is not None
    assert any("VERTEX_ADC" in alias for alias in runner._missing_config.aliases)


def test_the_config_check_counts_the_jobs_project_when_the_gate_keeps_it(tmp_path):
    runner = _local_call_environment(
        tmp_path, secrets=dict(_VERTEX_ONLY_JOB), environ={}
    )

    assert runner._environ["GOOGLE_CLOUD_PROJECT"] == "job-project"
    assert runner._missing_config is None


def test_the_platforms_google_settings_do_not_pair_with_the_jobs_own_file(tmp_path):
    # The platform holds a project but no credentials file, so the job's file is the one in
    # effect: its project goes with it, and the platform's never sits beside it.
    runner = _local_call_environment(
        tmp_path,
        secrets=dict(_VERTEX_ONLY_JOB),
        environ={},
        simulator_secrets={"GOOGLE_CLOUD_PROJECT": "platform-project"},
    )

    assert runner._environ["GOOGLE_CLOUD_PROJECT"] == "job-project"
    assert "platform-project" not in runner._environ.values()


def test_the_platforms_google_settings_are_dropped_when_the_jobs_own_file_sends_none(tmp_path):
    secrets = dict(_VERTEX_ONLY_JOB)
    del secrets["GOOGLE_CLOUD_PROJECT"]
    runner = _local_call_environment(
        tmp_path,
        secrets=secrets,
        environ={},
        simulator_secrets={
            "GOOGLE_CLOUD_PROJECT": "platform-project",
            "GOOGLE_CLOUD_LOCATION": "platform-location",
        },
    )

    assert not {"platform-project", "platform-location"} & set(runner._environ.values())




def test_a_call_keeps_who_its_call_actors_were_and_what_happened_to_each(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness.call_actor import CallActor, CallActorList, save_call_actors
    from fi.simulate.simulation.call_actors import LOUDNESS_RANGE

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    document = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    body = json.loads(document.read_text())
    body["actors"] = [
        {
            "id": "near",
            "instruction": "You want them to hurry.",
            "trigger": {"kind": "always"},
        },
        {"id": "other", "instruction": "x", "trigger": {"kind": "always"}},
    ]
    document.write_text(json.dumps(body))
    save_call_actors(
        context.bundle_dir,
        CallActorList(
            call_actors=[
                CallActor(
                    id="near",
                    name="Rowan",
                    role="someone with the person",
                    channel="audio_mix",
                ),
                CallActor(
                    id="other", name="Kai", role="a neighbour", channel="audio_mix"
                ),
            ]
        ),
    )
    summary = [
        {
            "actor": "near",
            "name": "Rowan",
            "triggered": True,
            "delivered": 1,
            "dropped": [],
        }
    ]
    events = [{"actor": "near", "kind": "delivered", "text": "Hurry up"}]

    placed = []
    # The provider has no voice left for Kai that no one else on the call has.
    chosen = cr.persona_voice
    monkeypatch.setattr(
        cr,
        "persona_voice",
        lambda persona, *args, **kwargs: (
            "" if persona.get("name") == "Kai" else chosen(persona, *args, **kwargs)
        ),
    )

    async def place_call(spec):
        placed.append(spec.model_dump_json())
        return _report(
            result_metadata={"call_actors": summary, "call_actor_events": events}
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    # The grader reads every actor, the one that could not enter as never triggered.
    assert outcome.call_actors == (
        *({**row, "acted": 0} for row in summary),
        {"actor": "other", "name": "Kai", "triggered": False, "acted": 0},
    )
    [transcript] = [
        json.loads(data)
        for kind, _key, data in adapter.uploads
        if kind is cr.ArtifactKind.TRANSCRIPT
    ]
    record = transcript["call_actors"]
    assert record["summary"] == [{**row, "acted": 0} for row in summary] and record["events"] == events
    resolved, other = record["resolved"]
    assert (resolved["id"], resolved["instruction"]) == (
        "near",
        "You want them to hurry.",
    )
    # Kept on the record with why it never entered, and never put on the call.
    assert (other["id"], other["entered"], other["reason"]) == (
        "other",
        False,
        "no_distinct_voice",
    )
    assert "Rowan" in placed[0] and "Kai" not in placed[0]
    low, high = LOUDNESS_RANGE
    assert low <= resolved["loudness_ratio"] <= high


def _with_actors(tmp_path: Path) -> Path:
    from fi.alk.harness.actors import Actor, ActorList, save_actors

    tmp_path.mkdir(parents=True, exist_ok=True)
    save_actors(
        tmp_path,
        ActorList(
            actors=[
                Actor(
                    id="reviewer",
                    name="Robin",
                    role="reviewer",
                    permitted_actions=["records.approve"],
                )
            ]
        ),
    )
    return tmp_path


def test_actors_act_through_a_door_in_the_runner_and_no_token_is_ever_written(tmp_path, monkeypatch) -> None:
    from fi.alk.harness.actor_dispatch import DoorActs
    from fi.alk.harness.world_door import HttpExecutor

    bundle = _with_actors(tmp_path / "bundle")
    doc = {"actors": [{"id": "reviewer", "actions": [{"action": "records.approve"}]}]}
    proxy = RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://127.0.0.1:9")
    tools = RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:8")
    ready = _runtime(endpoints={"tool_proxy": proxy, "tools_api": tools, "database": _postgres_endpoint()})
    assert cr._actor_dispatcher({}, bundle, ready, "t1", 60.0) is None
    no_tools = _runtime(endpoints={"tool_proxy": proxy, "database": _postgres_endpoint()})
    assert cr._actor_dispatcher(doc, bundle, no_tools, "t1", 60.0) is None
    dispatcher = cr._actor_dispatcher(doc, bundle, ready, "t1", 60.0)
    assert isinstance(dispatcher.act, DoorActs)
    tools_executor = dispatcher.act.door.executor.tools
    assert isinstance(tools_executor, HttpExecutor) and tools_executor.upstream == "http://127.0.0.1:8"
    # Nothing an agent's process could read lets it act as an actor.
    assert not list(tmp_path.rglob("actor-token"))

def test_actor_rows_are_sealed_named_and_with_their_outcome_and_the_agent_s_are_left_to_its_calls(
    tmp_path, monkeypatch
) -> None:
    bundle = _with_actors(tmp_path)
    columns = [
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "action_id",
        "actor_id",
        "outcome",
        "refusal_code",
        "parent_event_id",
        "on_behalf_of",
    ]
    rows = [
        (
            "request_approval",
            {"item": "d1"},
            {"ok": True},
            True,
            "",
            1.0,
            "a1",
            "agent",
            "committed",
            None,
            None,
            None,
        ),
        (
            "approve",
            {"item": "d1"},
            '{"ok": true}',
            True,
            "",
            2.0,
            "a2",
            "reviewer",
            "committed",
            None,
            "a1",
            None,
        ),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    assert cr._actor_rows(runtime, bundle) == [
        {
            "name": "records.approve",
            "arguments": {"item": "d1"},
            "result": {"ok": True},
            "ok": True,
            "error": "",
            "refused": False,
            "at": 2.0,
            "action_id": "a2",
            "actor_id": "reviewer",
            "actor_name": "Robin",
            "actor_role": "reviewer",
            "outcome": "committed",
            "refusal_code": None,
            "parent_event_id": "a1",
            "on_behalf_of": None,
        }
    ]
    assert [call.name for call in cr.collect_tool_trace_calls(runtime)] == [
        "request_approval"
    ]
    assert cr._actor_rows(runtime, tmp_path / "no-actors") == []


def test_with_actors_the_agent_s_sealed_calls_carry_their_own_action_ids_to_link_a_cause(
    tmp_path, monkeypatch
) -> None:
    bundle = _with_actors(tmp_path)
    columns = [
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "action_id",
        "actor_id",
        "outcome",
    ]
    rows = [
        ("request_approval", {}, None, True, "", 1.0, "a1", "agent", "committed"),
        ("approve", {}, None, True, "", 2.0, "a2", "reviewer", "committed"),
        ("update", {}, None, False, "no", 3.0, "a3", "agent", "refused"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    runtime = _runtime(endpoints={"database": _postgres_endpoint()})
    calls = cr.collect_tool_trace_calls(runtime)
    assert cr._agent_marks(runtime, bundle, calls) == [
        {"action_id": "a1", "outcome": "committed"},
        {"action_id": "a3", "outcome": "refused"},
    ]
    assert cr._agent_marks(runtime, bundle, calls[1:]) == [
        {"action_id": "a3", "outcome": "refused"}
    ]
    assert cr._agent_marks(runtime, bundle, [*calls, calls[0]]) == []


def test_a_world_actor_s_actions_are_sealed_with_the_transcript_never_as_the_agent_s_calls(
    tmp_path, monkeypatch
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    _with_actors(context.bundle_dir)
    columns = [
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "action_id",
        "actor_id",
        "outcome",
    ]
    rows = [
        ("request_approval", {}, None, True, "", 1.0, "a1", "agent", "committed"),
        ("approve", {}, None, True, "", 2.0, "a2", "reviewer", "committed"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        return _report(
            transcript="user: hello", messages=[{"role": "user", "content": "hello"}]
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(
            endpoints={"database": _postgres_endpoint()},
            metadata={"livekit_agent_name": "agent-w0"},
        ),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    trace = [
        json.loads(line)
        for line in sealed[cr.ArtifactKind.TOOL_TRACE].decode().splitlines()
    ]
    assert [(one["name"], one["action_id"]) for one in trace] == [
        ("request_approval", "a1")
    ]
    transcript = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])
    assert [
        (one["name"], one["actor_id"]) for one in transcript["world_actors"]["actions"]
    ] == [("records.approve", "reviewer")]


def test_a_hand_off_record_among_the_agent_s_calls_takes_no_action_id_and_moves_none(
    tmp_path, monkeypatch
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    _with_actors(context.bundle_dir)
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    rows = [
        ("request_approval", {}, None, True, "", 1.0, "a1", "agent", "committed"),
        ("approve", {}, None, True, "", 2.0, "a2", "reviewer", "committed"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        return _report(
            transcript="user: hello", messages=[{"role": "user", "content": "hello"}]
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    # The worker's run comes first in the record; it is not one of the world's actions.
    calls = (
        Call(name="Approvals worker", arguments={}, delegated_to="Approvals worker", handoff=True),
        Call(name="request_approval", arguments={}, ok=True, at=1.0),
    )
    monkeypatch.setattr(runner, "_collect_calls", lambda _runtime, **_: calls)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(
            endpoints={"database": _postgres_endpoint()},
            metadata={"livekit_agent_name": "agent-w0"},
        ),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    trace = [json.loads(line) for line in sealed[cr.ArtifactKind.TOOL_TRACE].decode().splitlines()]
    assert [(one["name"], one.get("action_id")) for one in trace] == [
        ("Approvals worker", None),
        ("request_approval", "a1"),
    ]


def test_a_call_with_no_words_still_seals_what_an_actor_did_in_the_world(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    _with_actors(context.bundle_dir)
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    rows = [("approve", {}, None, True, "", 2.0, "a2", "reviewer", "committed")]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        return _report(transcript="", messages=[])

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(endpoints={"database": _postgres_endpoint()}, metadata={"livekit_agent_name": "agent-w0"}),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    transcript = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])
    assert [(one["name"], one["actor_id"]) for one in transcript["world_actors"]["actions"]] == [
        ("records.approve", "reviewer")
    ]


def test_a_call_where_only_a_world_actor_took_part_lists_it_in_the_call_s_actor_record(
    tmp_path, monkeypatch
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    _with_actors(context.bundle_dir)
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    rows = [("approve", {}, None, True, "", 2.0, "a2", "reviewer", "committed")]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=None)

    outcome = asyncio.run(
        runner._translate_report(
            _report(transcript="user: hello", messages=[{"role": "user", "content": "hello"}]),
            runtime=_runtime(endpoints={"database": _postgres_endpoint()}),
            scenario_key="k1",
            started_at=datetime.now(timezone.utc),
            actor_decisions=[
                {"actor": "reviewer", "play": "mocked", "action": "records.approve", "outcome": "committed"}
            ],
        )
    )

    row = {"actor": "reviewer", "name": "Robin", "triggered": True, "delivered": 1, "dropped": [],
           "acts_in_world": True, "acted": 1}
    assert row in outcome.call_actors
    [transcript] = [
        json.loads(data) for kind, _key, data in adapter.uploads if kind is cr.ArtifactKind.TRANSCRIPT
    ]
    # The run's actor filter reads this record, so a call where only the world actor took part is found by it.
    assert transcript["call_actors"]["summary"] == [row]


def test_a_trial_s_faults_go_to_the_world_database_and_are_cleared_after_the_call(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    document = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    body = json.loads(document.read_text())
    body["faults"] = [{"action": "approve", "mode": "timeout_before_commit"}]
    document.write_text(json.dumps(body))
    written = []
    monkeypatch.setattr(cr, "_write_trial_state", lambda runtime, faults: written.append(list(faults)))

    async def place_call(spec):
        return _report(transcript="user: hello", messages=[{"role": "user", "content": "hello"}])

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(runner, _FakeScenario("k1"), _runtime(endpoints={"database": _postgres_endpoint()},
                                                metadata={"livekit_agent_name": "agent-w0"}))
    assert written == [[{"action": "approve", "mode": "timeout_before_commit"}], []]
    assert not list(tmp_path.rglob("trial.json")) and not list(tmp_path.rglob("actor-token"))

def test_a_trial_with_no_faults_behind_a_tool_proxy_still_writes_its_own_none(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    written = []
    monkeypatch.setattr(cr, "_write_trial_state", lambda runtime, faults: written.append(list(faults)))

    async def place_call(spec):
        return _report(transcript="user: hello", messages=[{"role": "user", "content": "hello"}])

    endpoints = {"database": _postgres_endpoint(), "tool_proxy": RuntimeEndpoint(capability="tool_proxy", protocol="http", address="http://p")}
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(runner, _FakeScenario("k1"), _runtime(endpoints=endpoints, metadata={"livekit_agent_name": "agent-w0"}))
    # An earlier trial's faults left in the world can never apply to this one.
    assert written == [[]]


def test_a_world_database_out_of_reach_fails_only_a_trial_with_faults_to_set(monkeypatch) -> None:
    def unreachable(runtime, faults):
        raise OSError("connection to postgresql://world:secret@db refused")

    monkeypatch.setattr(cr, "_write_trial_state", unreachable)
    # Nothing to set: the trial runs as dev would have run it.
    cr._set_trial_faults(None, [])
    with pytest.raises(RuntimeError) as failed:
        cr._set_trial_faults(None, [{"action": "approve", "mode": "timeout_before_commit"}])
    # The failure names the error's type only: a database error's text can carry the world's password.
    assert "secret" not in str(failed.value) and "OSError" in str(failed.value)


def test_a_trial_s_action_log_is_read_over_one_connection_and_reopened_after_a_failed_read(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    opened = []

    class _Connection:
        def __init__(self) -> None:
            self.fail = False
            self.closed = False

        def execute(self, _sql):
            if self.fail:
                raise RuntimeError("connection lost")
            return SimpleNamespace(
                description=[("name",)], fetchall=lambda: [("approve",)]
            )

        def close(self) -> None:
            self.closed = True

    def connect(_dsn, _timeout_ms=None):
        opened.append(_Connection())
        return opened[-1]

    monkeypatch.setattr(cr, "_read_only", connect)
    log = cr._ActionLog("postgresql://world")
    # Each row comes with what came of it, as `logged_outcome` reads it.
    read = [{"name": "approve", "outcome": "committed"}]
    assert log() == log() == read and len(opened) == 1
    opened[0].fail = True
    with pytest.raises(RuntimeError):
        log()
    assert opened[0].closed and log() == read and len(opened) == 2


def test_an_actor_on_the_agent_s_tool_waits_for_the_route_the_log_records_for_it(
    tmp_path, monkeypatch
) -> None:
    bundle = _with_actors(tmp_path / "bundle")
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "tool_entrypoints": [
                    {
                        "tool": "ask_for_approval",
                        "endpoint": "/records/request_approval",
                    }
                ]
            }
        )
    )
    doc = {
        "actors": [
            {
                "id": "reviewer",
                "actions": [
                    {
                        "action": "records.approve",
                        "trigger": {"kind": "on_tool", "tool": "ask_for_approval"},
                    }
                ],
            }
        ]
    }
    proxy = RuntimeEndpoint(
        capability="tool_proxy", protocol="http", address="http://127.0.0.1:9"
    )
    tools = RuntimeEndpoint(capability="tools_api", protocol="http", address="http://127.0.0.1:8")
    ready = _runtime(endpoints={"tool_proxy": proxy, "tools_api": tools, "database": _postgres_endpoint()})
    dispatcher = cr._actor_dispatcher(doc, bundle, ready, "t1", 60.0)
    log = [{"name": "request_approval", "actor_id": "agent", "action_id": "a1"}]
    [(_actor, action)] = [(one[0], one[2]) for one in dispatcher.pending]
    assert dispatcher._cause(_actor, action.trigger, 0.0, log, 0) == "a1"


def test_an_actor_that_cannot_act_is_recorded_with_the_real_reason(tmp_path, monkeypatch):
    import fi.alk.harness.call_runner as cr

    bundle = _with_actors(tmp_path / "bundle")
    doc = {"actors": [{"id": "reviewer", "actions": [{"action": "records.approve"}]}]}
    why: list = []
    assert cr._actor_dispatcher(doc, bundle, _runtime(endpoints={"database": _postgres_endpoint()}), "t1", 60.0,
                                why_not=why) is None
    assert why[0][0] == "no_world_door"

def test_the_speaking_actors_actions_file_is_the_run_s_alone(tmp_path):
    import stat

    import fi.alk.harness.call_runner as cr

    path = cr._private_actions_file(tmp_path / "call-workers" / "actor-actions-r1.jsonl")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.read_text() == ""


def test_a_voice_trial_whose_fault_could_not_apply_reaches_the_scheduler_as_unmeasured(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    document = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    body = json.loads(document.read_text())
    body["faults"] = [{"action": "approve", "mode": "timeout_before_commit"}]
    document.write_text(json.dumps(body))
    monkeypatch.setattr(cr, "_write_trial_state", lambda runtime, faults: None)

    async def place_call(spec):
        return _report(transcript="hello", messages=[])

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    outcome = _run(runner, _FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))
    # No world database held the fault, so the trial never ran under it.
    assert outcome.unmeasured and "could not be applied" in outcome.unmeasured[0]


def test_a_voice_trial_whose_log_or_faults_cannot_be_read_says_its_faults_are_unreadable(tmp_path, monkeypatch):
    from types import SimpleNamespace

    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=None)
    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda runtime: SimpleNamespace(address="dsn"))
    fault = [{"action": "approve", "mode": "unavailable"}]

    def unreadable(dsn, **_):
        raise RuntimeError("down")

    monkeypatch.setattr(cr, "trial_faults_readable", lambda dsn: False)
    [notice] = runner._fault_notices(object(), fault, [])
    assert notice["code"] == "fault_unreadable" and cr.unmeasured_reasons([notice])
    monkeypatch.setattr(cr, "trial_faults_readable", lambda dsn: True)
    monkeypatch.setattr(cr, "_read_action_log", unreadable)
    [notice] = runner._fault_notices(object(), fault, [])
    assert notice["code"] == "fault_unreadable" and "action log could not be read" in notice["message"]


def test_a_voice_call_with_no_words_still_seals_the_notice_for_a_fault_it_never_reached(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    document = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    body = json.loads(document.read_text())
    body["faults"] = [{"action": "approve", "mode": "timeout_before_commit"}]
    document.write_text(json.dumps(body))
    monkeypatch.setattr(cr, "_write_trial_state", lambda runtime, faults: None)

    async def place_call(spec):
        return _report(transcript="", messages=[])

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(runner, _FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    # The trial ran without its fault; with no words, that is the only place the person learns it.
    assert json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])["notices"][0]["code"] in ("fault_not_applied", "fault_not_triggered")


def test_a_voice_call_hands_the_scheduler_the_notice_that_worker_limits_were_not_held(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    document = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    body = json.loads(document.read_text())
    body["worker_budget_seconds"] = 30
    document.write_text(json.dumps(body))
    monkeypatch.setattr(cr, "_write_trial_state", lambda *args, **kwargs: None)

    placed = []

    async def place_call(spec):
        placed.append(spec)
        return _report(transcript="hello", messages=[])

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    outcome = _run(runner, _FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))
    # The bundle was sealed without a door that holds worker limits: the scheduler must hear it to hold the grading,
    # and no call is placed for a trial that is held whatever it does.
    assert [one["code"] for one in outcome.notices] == ["worker_limits_not_enforced"]
    assert placed == [] and outcome.calls == ()


def test_a_voice_trial_says_its_span_source_was_on_but_never_that_it_was_silent(tmp_path, monkeypatch) -> None:
    """Through the voice runner: the LiveKit worker wrote a tracer line for the tool it ran, and the hook noted the
    framework's span source as on, with no tool span. A voice trial reads spans for hand-offs, so that is no sign of a
    silent source."""
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    monkeypatch.setattr(cr, "_write_trial_state", lambda *args, **kwargs: None)
    trace = tmp_path / "agent-tool-calls.jsonl"

    async def place_call(spec):
        line = {"name": "lookup", "arguments": {}, "output": "ok", "is_error": False, "at": 1.0, "source": "livekit"}
        trace.write_text(json.dumps(line) + "\n", encoding="utf-8")
        (tmp_path / "agent-tool-calls.jsonl.observing").write_text(
            json.dumps({"framework": "agents", "state": "on"}) + "\n", encoding="utf-8"
        )
        return _report(transcript="hello", messages=[])

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0", "tool_trace_path": str(trace)}),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    codes = [one["code"] for one in json.loads(sealed[cr.ArtifactKind.TRANSCRIPT]).get("notices", [])]
    assert [call.name for call in outcome.calls] == ["lookup"]
    assert cr.TOOL_SPANS_ON in codes
    assert cr.TOOL_SPANS_SILENT not in codes
    # The same trace read as a chat trial would say it.
    assert cr.TOOL_SPANS_SILENT in [one["code"] for one in cr.tool_span_notices(_runtime(metadata={"tool_trace_path": str(trace)}), outcome.calls)]


def test_a_worker_s_refused_attempt_is_sealed_in_the_trial_s_state_changes_without_any_actor(
    tmp_path, monkeypatch
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "worker_id", "outcome",
               "refusal_code", "refusal"]
    rows = [
        ("update_status", {}, None, False, "", 1.0, "a1", "agent", "order_lookup", "refused", "not_permitted",
         "orders.update_status is not permitted for order_lookup"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        return _report(
            transcript="user: hello", messages=[{"role": "user", "content": "hello"}]
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(
            endpoints={"database": _postgres_endpoint()},
            metadata={"livekit_agent_name": "agent-w0"},
        ),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    changes = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])["world_actors"]["state_changes"]
    # The agent keeps its own line ("no change"); the worker's refused attempt is its own entry.
    assert [(one["who"], one["refused"], [r["code"] for r in one["refused_actions"]]) for one in changes] == [
        ("agent", 0, []),
        ("worker:order_lookup", 1, ["not_permitted"]),
    ]


@pytest.mark.parametrize(
    ("budget", "expected"),
    [(30, True), (0, False), (-5, False), (True, False), ("30", False), (None, False)],
)
def test_a_trial_s_worker_deadline_is_its_start_plus_the_scenario_s_worker_budget(budget, expected, monkeypatch):
    monkeypatch.setattr(cr.time, "time", lambda: 1000.0)
    assert cr.worker_deadline({"worker_budget_seconds": budget}) == (1030.0 if expected else None)


def test_a_budget_per_worker_gives_each_named_worker_its_own_deadline_and_no_deadline_for_all(monkeypatch):
    monkeypatch.setattr(cr.time, "time", lambda: 1000.0)
    document = {"worker_budget_seconds": {"refund": 5, "lookup": 0, "": 3, "audit": True}}
    assert cr.worker_deadlines(document) == {"refund": 1005.0}
    assert cr.worker_deadline(document) is None
    assert cr.worker_deadlines({"worker_budget_seconds": 30}) == {}


def test_worker_budgets_on_a_door_sealed_before_worker_limits_are_said_not_enforced(monkeypatch, tmp_path):
    monkeypatch.setattr(cr.time, "time", lambda: 1000.0)
    document = {"worker_budget_seconds": {"refund": 5, "lookup": 9}}
    # Sealed by a door that holds worker limits: each worker its own deadline, nothing said.
    door = tmp_path / "generated" / "tool-proxy"
    door.mkdir(parents=True)
    (door / "door.json").write_text('{"worker_deadlines": "per_worker"}')
    assert cr.trial_worker_deadlines(document, tmp_path) == (None, {"refund": 1005.0, "lookup": 1009.0}, [])
    # Sealed before: that proxy has no worker limits at all, for either budget shape, and the trial says so.
    (door / "door.json").unlink()
    (door / "proxy.py").write_text("")
    for budget in ({"refund": 5}, 30):
        *_, notices = cr.trial_worker_deadlines({"worker_budget_seconds": budget}, tmp_path)
        [notice] = notices
        assert notice["code"] == "worker_limits_not_enforced"
    # No tool proxy and no door inside the agent: held too, for a cause a rebuild does not fix, so it is not told to
    # rebuild.
    (door / "proxy.py").unlink()
    [unproxied] = cr.trial_worker_deadlines({"worker_budget_seconds": 30}, tmp_path)[2]
    assert unproxied["code"] == "worker_limits_not_enforced" and unproxied["message"] != notice["message"]
    # No budget asked: nothing to say.
    assert cr.trial_worker_deadlines({}, tmp_path) == (None, {}, [])
    # No sealed bundle (the harness's own proxy): enforced, nothing said.
    assert cr.trial_worker_deadlines({"worker_budget_seconds": 30}, None) == (1030.0, {}, [])


def test_limits_on_a_shared_worker_are_said_not_enforced_on_a_new_door(monkeypatch, tmp_path):
    monkeypatch.setattr(cr.time, "time", lambda: 1000.0)
    door = tmp_path / "generated" / "tool-proxy"
    door.mkdir(parents=True)
    (door / "door.json").write_text('{"worker_deadlines": "per_worker"}')
    contract = tmp_path / "contract.json"
    separate = {"id": "lookup", "binding": "separate", "address_env": "LOOKUP_URL"}
    shared = {"id": "refund", "binding": "shared", "tools": ["get_order"]}
    contract.write_text(json.dumps({"workers": [separate, shared]}))
    # A deadline naming a shared worker: the world cannot tell its calls apart, so it is held, not graded.
    [notice] = cr.trial_worker_deadlines({"worker_budget_seconds": {"refund": 2}}, tmp_path)[2]
    assert notice["code"] == "worker_limits_not_enforced"
    # A deadline naming only the separate worker is held by the door: nothing said.
    assert cr.trial_worker_deadlines({"worker_budget_seconds": {"lookup": 2}}, tmp_path)[2] == []
    # One deadline for all with no separate worker cannot be held either.
    contract.write_text(json.dumps({"workers": [shared]}))
    assert cr.trial_worker_deadlines({"worker_budget_seconds": 30}, tmp_path)[2]
    # Permitted tools on a shared worker cannot be held, for a scenario with a check about that worker.
    contract.write_text(json.dumps({"workers": [{**shared, "allowed_tools": ["get_order"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [{"name": "refund_refused", "subject": "worker:refund"}]}))
    assert cr.trial_worker_deadlines({"sub_goals": ["refund_refused"]}, tmp_path)[2]
    assert cr.trial_worker_deadlines({}, tmp_path)[2] == []


def test_permitted_tools_on_a_shared_worker_the_scenario_does_not_rely_on_do_not_hold_a_tool_proxy_trial(tmp_path):
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "writer", "binding": "separate", "address_env": "WRITER_URL"},
        {"id": "reader", "binding": "shared", "tools": ["read"], "allowed_tools": ["read"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [
        {"name": "writer_held", "subject": "worker:writer"}, {"name": "reader_refused", "subject": "worker:reader"}]}))
    (tmp_path / "generated" / "tool-proxy").mkdir(parents=True)
    (tmp_path / "generated" / "tool-proxy" / "door.json").write_text(json.dumps({"worker_deadlines": "per_worker"}))
    # Relies only on the separate writer, which the door holds: the shared reader's permitted tools do not hold it.
    about_writer = {"worker_budget_seconds": {"writer": 5}, "sub_goals": ["writer_held"]}
    assert cr._limits_not_held_cause(about_writer, tmp_path) == ("", "", [])
    assert cr.limits_not_held(about_writer, tmp_path) == []
    # Relying on the reader's permitted tools holds it, naming the reader alone.
    about_reader = {"worker_budget_seconds": {"writer": 5}, "sub_goals": ["reader_refused"]}
    assert cr._limits_not_held_cause(about_reader, tmp_path) == ("A participant's allowed tools", "shared_worker", ["reader"])


def test_a_deadline_only_scenario_on_a_shared_worker_with_allowed_tools_is_not_held_for_permitted_tools(tmp_path):
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "writer", "binding": "separate", "address_env": "WRITER_URL"},
        {"id": "reader", "binding": "shared", "tools": ["read"], "allowed_tools": ["read"]}]}))
    (tmp_path / "generated" / "tool-proxy").mkdir(parents=True)
    (tmp_path / "generated" / "tool-proxy" / "door.json").write_text(json.dumps({"worker_deadlines": "per_worker"}))
    # One deadline for all reaches the shared reader too, whose calls the world cannot tell apart: held for the
    # deadline, never for its permitted tools, which no sub-goal judges.
    assert cr._limits_not_held_cause({"worker_budget_seconds": 30}, tmp_path) == (
        "A participant's time limit", "shared_worker", ["reader"])
    # A deadline naming the shared reader is held for the deadline, not for its permitted tools.
    assert cr._limits_not_held_cause({"worker_budget_seconds": {"reader": 5}}, tmp_path) == (
        "A participant's time limit", "shared_worker", ["reader"])


def test_one_deadline_for_all_holds_a_relied_on_shared_worker_even_beside_a_separate_one(tmp_path):
    """A scalar budget, a separate writer and a shared reader the scenario judges: the reader's calls cannot be told
    from the coordinator's, so the deadline cannot be held for it and the scenario is held, naming the reader."""
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "writer", "binding": "separate", "address_env": "WRITER_URL"},
        {"id": "reader", "binding": "shared", "tools": ["read"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [
        {"name": "reader_answered", "subject": "worker:reader"}]}))
    (tmp_path / "generated" / "tool-proxy").mkdir(parents=True)
    (tmp_path / "generated" / "tool-proxy" / "door.json").write_text(json.dumps({"worker_deadlines": "per_worker"}))
    document = {"worker_budget_seconds": 30, "sub_goals": ["reader_answered"]}
    assert cr._limits_not_held_cause(document, tmp_path) == ("A participant's time limit", "shared_worker", ["reader"])


def test_the_bundle_seals_each_worker_s_limited_flag_and_what_each_scenario_relies_on(tmp_path):
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "writer", "binding": "separate", "address_env": "WRITER_URL"}, {"id": "reader", "tools": ["read"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [
        {"name": "writer_held", "subject": "worker:writer"}, {"name": "reader_said", "subject": "worker:reader"},
        {"name": "task_done", "subject": "task"}]}))
    for key, document in {
        "about_writer": {"sub_goals": ["writer_held", "task_done"]},
        "about_reader": {"sub_goals": ["reader_said"]},
        "budgeted": {"sub_goals": ["task_done"], "worker_budget_seconds": {"reader": 5}},
    }.items():
        (tmp_path / "scenarios" / key).mkdir(parents=True)
        (tmp_path / "scenarios" / key / "scenario.json").write_text(json.dumps({**document, "scenario_key": key}))
    cr.write_worker_limits(tmp_path)
    sealed = json.loads((tmp_path / cr.WORKER_LIMITS_FILE).read_text())
    assert sealed["workers"] == {"writer": {"limited": True}, "reader": {"limited": False}}
    # No tool proxy fronts these tools, so every scenario relying on a worker limit is held.
    no_proxy = {"held": True, "reason": cr.WORKER_LIMITS_NOT_ENFORCED, "cause": "no_tool_proxy", "limit": "all",
                "deadline": None}
    assert sealed["scenarios"] == {
        "about_writer": {"workers": ["writer"], "relies_on_worker_limits": True, **no_proxy,
                         "unheld_workers": ["writer"]},
        # About a worker with no limits of its own: nothing the door must hold.
        "about_reader": {"workers": ["reader"], "relies_on_worker_limits": False, "held": False, "reason": None,
                         "cause": None, "limit": None, "deadline": None, "unheld_workers": []},
        "budgeted": {"workers": ["reader"], "relies_on_worker_limits": True, **no_proxy, "unheld_workers": ["reader"]},
    }
    # A bundle whose agent declares no workers seals no file, as before.
    (tmp_path / cr.WORKER_LIMITS_FILE).unlink()
    (tmp_path / "contract.json").write_text(json.dumps({}))
    cr.write_worker_limits(tmp_path)
    assert not (tmp_path / cr.WORKER_LIMITS_FILE).exists()


def test_each_scenario_s_sealed_hold_is_the_one_the_runner_decides_for_it(tmp_path):
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "writer", "binding": "separate", "address_env": "WRITER_URL"}, {"id": "reader", "tools": ["read"]}]}))
    (tmp_path / "generated" / "tool-proxy").mkdir(parents=True)
    (tmp_path / "generated" / "tool-proxy" / "door.json").write_text(json.dumps({"worker_deadlines": "per_worker"}))
    documents = {
        # A deadline on a separate worker: the door holds it, so the trial runs and is graded.
        "writer_budget": {"worker_budget_seconds": {"writer": 5}},
        # A deadline on a shared worker: the door cannot tell its calls apart, so the trial is held.
        "reader_budget": {"worker_budget_seconds": {"reader": 5}},
    }
    for key, document in documents.items():
        (tmp_path / "scenarios" / key).mkdir(parents=True)
        (tmp_path / "scenarios" / key / "scenario.json").write_text(json.dumps({**document, "scenario_key": key}))
    cr.write_worker_limits(tmp_path)
    sealed = json.loads((tmp_path / cr.WORKER_LIMITS_FILE).read_text())["scenarios"]
    for key, document in documents.items():
        held = cr.limits_not_held(document, tmp_path)
        assert sealed[key]["held"] is bool(held)
        assert sealed[key]["reason"] == (held[0]["code"] if held else None)
    assert sealed["writer_budget"]["held"] is False and sealed["writer_budget"]["workers"] == ["writer"]
    assert sealed["reader_budget"] == {
        "workers": ["reader"], "relies_on_worker_limits": True, "held": True,
        "reason": cr.WORKER_LIMITS_NOT_ENFORCED, "cause": "shared_worker", "limit": "deadline", "deadline": None,
        "unheld_workers": ["reader"],
    }


def test_each_held_scenario_seals_the_workers_whose_limits_the_build_cannot_hold(tmp_path):
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "writer", "binding": "separate", "address_env": "WRITER_URL"},
        {"id": "reader", "tools": ["read"], "allowed_tools": ["read"]},
        {"id": "idle", "tools": ["read"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [
        {"name": "reader_refused", "subject": "worker:reader"}, {"name": "idle_said", "subject": "worker:idle"},
        {"name": "task_done", "subject": "task"}]}))
    (tmp_path / "generated" / "tool-proxy").mkdir(parents=True)
    (tmp_path / "generated" / "tool-proxy" / "door.json").write_text(json.dumps({"worker_deadlines": "per_worker"}))
    documents = {
        # The separate writer's deadline holds; the shared reader's deadline and permitted tools do not.
        "both_budgets": {"worker_budget_seconds": {"writer": 5, "reader": 5}, "sub_goals": ["reader_refused"]},
        # One deadline for all reaches every shared worker the scenario relies on, beside a separate one too.
        "one_for_all": {"worker_budget_seconds": 30, "sub_goals": ["idle_said"]},
        # About a worker with no limits, and the task: nothing relied on, nothing listed.
        "no_limits": {"sub_goals": ["idle_said", "task_done"]},
    }
    for key, document in documents.items():
        (tmp_path / "scenarios" / key).mkdir(parents=True)
        (tmp_path / "scenarios" / key / "scenario.json").write_text(json.dumps({**document, "scenario_key": key}))
    cr.write_worker_limits(tmp_path)
    sealed = json.loads((tmp_path / cr.WORKER_LIMITS_FILE).read_text())["scenarios"]
    assert {key: (one["held"], one["unheld_workers"]) for key, one in sealed.items()} == {
        "both_budgets": (True, ["reader"]),
        "one_for_all": (True, ["idle", "reader"]),
        "no_limits": (False, []),
    }
    # The list is the runner's own rule, not a second one.
    for key, document in documents.items():
        assert sealed[key]["unheld_workers"] == cr._limits_not_held_cause(document, tmp_path)[2]
    # With no door at all, every worker the scenario puts a limit on is listed; one with no limits never is.
    (tmp_path / "generated" / "tool-proxy" / "door.json").unlink()
    cr.write_worker_limits(tmp_path)
    sealed = json.loads((tmp_path / cr.WORKER_LIMITS_FILE).read_text())["scenarios"]
    assert sealed["both_budgets"]["unheld_workers"] == ["reader", "writer"]
    assert sealed["one_for_all"]["unheld_workers"] == ["idle", "reader", "writer"]
    assert sealed["no_limits"]["held"] is False and sealed["no_limits"]["unheld_workers"] == []


def test_a_permission_only_scenario_on_a_door_sealed_before_worker_limits_is_said_not_enforced(tmp_path):
    # No budget, but the scenario checks a worker the agent declares held to its own tools: an old door holds none.
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [
        {"name": "refund_refused", "subject": "worker:refund"}, {"name": "task_done", "subject": "task"}]}))
    about_refund = {"sub_goals": ["task_done", "refund_refused"]}
    (tmp_path / "contract.json").write_text(
        json.dumps({"workers": [{"id": "refund", "binding": "separate", "address_env": "REFUND_URL"}]})
    )
    [notice] = cr.trial_worker_deadlines(about_refund, tmp_path)[2]
    assert notice["code"] == "worker_limits_not_enforced"
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "refund", "allowed_tools": ["get"]}]}))
    assert cr.trial_worker_deadlines(about_refund, tmp_path)[2]
    # A scenario about the task alone relies on no worker's limits: graded, nothing said.
    assert cr.trial_worker_deadlines({"sub_goals": ["task_done"]}, tmp_path)[2] == []
    assert cr.trial_worker_deadlines({}, tmp_path)[2] == []
    # A worker with no limits of its own relies on nothing the door must hold.
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "refund", "tools": ["get"]}]}))
    assert cr.trial_worker_deadlines(about_refund, tmp_path)[2] == []
    # Sealed with worker limits: nothing to say.
    door = tmp_path / "generated" / "tool-proxy"
    door.mkdir(parents=True)
    (door / "door.json").write_text('{"worker_deadlines": "per_worker"}')
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "refund", "binding": "separate"}]}))
    assert cr.trial_worker_deadlines({}, tmp_path)[2] == []


def test_a_trial_with_a_worker_deadline_writes_it_beside_its_faults(monkeypatch):
    written = []
    monkeypatch.setattr(
        cr,
        "_write_trial_state",
        lambda runtime, faults, deadline=None, deadlines=None: written.append((faults, deadline, deadlines)),
    )
    cr._set_trial_faults(None, [], 1030.0)
    cr._set_trial_faults(None, [{"action": "approve"}])
    cr._set_trial_faults(None, [], None, {"refund": 1030.0})
    assert written == [([], 1030.0, None), ([{"action": "approve"}], None, None), ([], None, {"refund": 1030.0})]


def test_a_worker_deadline_that_cannot_be_written_fails_the_trial_rather_than_run_without_one(monkeypatch):
    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda runtime: None)
    with pytest.raises(RuntimeError, match="deadline cannot be set"):
        cr._write_trial_state(None, [], 1030.0)
    # Faults alone on a world with no database keep the old behaviour: noted, the trial runs.
    cr._write_trial_state(None, [{"action": "approve"}])


def test_a_change_one_of_the_agent_s_workers_committed_is_not_no_change() -> None:
    log = [
        {"name": "issue_refund", "actor_id": "agent", "worker_id": "refund", "outcome": "committed", "ok": True},
        {"name": "cancel_order", "actor_id": "agent", "worker_id": "lookup", "outcome": "refused",
         "refusal_code": "not_permitted", "refusal": "orders.cancel is not permitted for lookup"},
    ]
    agent, *workers = cr.trial_state_changes(log, {})
    assert (agent["who"], agent["no_change"]) == ("agent", False)
    assert [(one["who"], one["committed_actions"], one["refused_actions"]) for one in workers] == [
        ("worker:refund", ["issue_refund"], []),
        ("worker:lookup", [], [{"action": "cancel_order", "code": "not_permitted",
                                "reason": "orders.cancel is not permitted for lookup"}]),
    ]
    # Only refused attempts: nothing changed.
    assert cr.trial_state_changes(log[1:], {})[0]["no_change"] is True


def test_a_call_through_the_tool_proxy_is_shown_by_the_agent_s_tool_name_not_its_route() -> None:
    log = [
        {"name": "get", "agent_tool": "get_order", "actor_id": "agent", "worker_id": "lookup", "outcome": "committed"},
        {"name": "update_status", "agent_tool": "update_order_status", "actor_id": "agent", "worker_id": "lookup",
         "outcome": "refused", "refusal_code": "not_permitted", "refusal": "not permitted"},
        {"name": "list", "agent_tool": "list_refunds", "actor_id": "agent", "outcome": "committed"},
        {"name": "list", "actor_id": "agent", "outcome": "committed"},
    ]
    agent, worker = cr.trial_state_changes(log, {})
    assert agent["committed_actions"] == ["list_refunds", "list"]
    assert worker["committed_actions"] == ["get_order"]
    assert [one["action"] for one in worker["refused_actions"]] == ["update_order_status"]


def test_a_worker_s_call_carries_the_worker_and_why_the_world_refused_it(monkeypatch) -> None:
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "worker_id", "outcome",
               "refusal_code"]
    rows = [
        ("get_order", {"id": "1"}, {"status": "delivered"}, True, "", 100.5, "a1", "agent", "order_lookup", "committed", None),
        ("issue_refund", {"id": "1"}, None, False, "late", 101.0, "a2", "agent", "refund", "refused", "deadline_passed"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    calls = cr.collect_tool_trace_calls(_runtime(endpoints={"database": _postgres_endpoint()}))
    assert [(one.worker_id, one.refusal_code) for one in calls] == [("order_lookup", ""), ("refund", "deadline_passed")]


def test_the_sealed_trace_row_keeps_why_the_world_refused_a_call() -> None:
    from fi.alk.harness.world.runtime import Call, trace_row

    refused = Call(
        name="get_order",
        arguments={},
        ok=False,
        refused=True,
        worker_id="order_lookup",
        refusal_code="deadline_passed",
    )
    assert trace_row(refused)["refusal_code"] == "deadline_passed"
    assert "refusal_code" not in trace_row(Call(name="get_order", arguments={}))


def test_a_logged_call_is_graded_under_the_agent_s_own_tool_name_when_the_world_recorded_it(monkeypatch) -> None:
    columns = ["name", "arguments", "result", "ok", "error", "at", "actor_id", "agent_tool"]
    rows = [
        ("list", {"order_id": "1042"}, {"refunds": []}, True, "", 1.0, "agent", "list_refunds"),
        ("get_deal", {"id": 8}, {}, True, "", 2.0, "agent", None),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    calls = cr.collect_tool_trace_calls(_runtime(endpoints={"database": _postgres_endpoint()}))
    assert [one.name for one in calls] == ["list_refunds", "get_deal"]


_RETURNS_WORKERS = [
    {"id": "order_lookup", "name": "Order-lookup worker", "binding": "separate", "address_env": "ORDER_LOOKUP_API_URL"},
    {"id": "refund", "name": "Refund worker", "binding": "separate", "address_env": "REFUND_API_URL"},
]


def _door_call(name: str, channel: str | None, at: float, **arguments: Any) -> Call:
    return Call(
        name=name, arguments=dict(arguments), at=at, worker_id=channel or "", channel=channel
    )


def _span_call(name: str, worker: str, at: float, **arguments: Any) -> Call:
    return Call(name=name, arguments=dict(arguments), at=at, worker_id=worker, worker_label=worker)


def test_a_separate_worker_call_on_the_shared_address_is_a_bypass() -> None:
    door = [_door_call("issue_refund", "", 10.0, order_id="1043", amount=89.0)]
    spans = [_span_call("issue_refund", "Refund worker", 10.0, order_id="1043", amount=89.0)]
    merged = cr._merge_span_calls(door, spans)
    # The span lends its worker to the door call, never its channel: the call still came in on the shared address.
    assert [(one.worker_id, one.channel) for one in merged if one.name == "issue_refund"] == [("Refund worker", "")]
    found = cr.channel_bypasses(merged, _RETURNS_WORKERS)
    assert [(one["worker"], one["tool"]) for one in found] == [("refund", "issue_refund")]


def test_a_worker_s_call_whose_answer_differs_from_the_door_s_row_is_still_a_bypass() -> None:
    # A live trial (returns fixture, order 1048, `bypass_channel`): the Refund worker issued the refund on the shared
    # address. Its span and its door row were not joined, as the world's answer carried a field the agent's did not,
    # so the door's row named no worker; the worker's own span did.
    span_list = Call(
        name="list_refunds", arguments={"order_id": "1048"}, result={"refunds": [], "order_id": "1048"},
        at=1794927457.830908, worker_id="Refund worker", worker_label="Refund worker",
    )
    own_channel = replace(
        _door_call("list_refunds", "refund", 1794927457.8361108, order_id="1048"),
        result={"fault": "bypass_channel", "refunds": [], "order_id": "1048"}, worker_label="Refund worker",
    )
    span_issue = Call(
        name="issue_refund", arguments={"amount": 75.0, "order_id": "1048"},
        result={"amount": 75.0, "status": "issued", "order_id": "1048", "refund_id": "RF-9"},
        at=1794927459.819974, worker_id="Refund worker", worker_label="Refund worker",
    )
    shared_issue = replace(
        _door_call("issue_refund", "", 1794927459.8243933, amount=75.0, order_id="1048"),
        result={"fault": "bypass_channel", "amount": 75.0, "status": "issued", "order_id": "1048", "refund_id": "RF-9"},
    )
    import copy

    def fresh(*calls):
        # Merging lends a span's worker to the call it pairs with, so each case starts from the rows as read.
        return [copy.deepcopy(one) for one in calls]

    merged = cr._merge_span_calls(fresh(own_channel, shared_issue), fresh(span_list, span_issue))
    found = cr.channel_bypasses(merged, _RETURNS_WORKERS)
    # The call on its own channel is not one; the refund on the shared address is, and it is the Refund worker's.
    assert [(one["worker"], one["tool"]) for one in found] == [("refund", "issue_refund")]
    # The same door row with no worker's record beside it names no one.
    alone = cr._merge_span_calls(fresh(own_channel, shared_issue), fresh(span_list))
    assert cr.channel_bypasses(alone, _RETURNS_WORKERS) == []
    # Nor does a record with no time, which nothing places beside the row.
    untimed = replace(span_issue, at=0.0)
    assert cr.channel_bypasses([replace(shared_issue, at=0.0), untimed], _RETURNS_WORKERS) == []
    # Nor does a worker's record of another call.
    other = replace(span_issue, arguments={"amount": 75.0, "order_id": "1049"})
    assert cr.channel_bypasses(cr._merge_span_calls(fresh(shared_issue), fresh(other)), _RETURNS_WORKERS) == []


@pytest.mark.parametrize(
    "worker_record",
    [
        {"ok": False, "error": "403 Forbidden"},
        # The app's tool wrapper turned the refusal into an answer: the two outcomes differ, the call is the same.
        {"ok": True, "result": {"detail": "forbidden"}},
    ],
    ids=["record-says-refused", "record-says-answered"],
)
def test_a_call_the_door_refused_on_the_shared_address_is_the_worker_s_bypass(tmp_path, worker_record) -> None:
    # The Refund worker called the world on the shared address and the door
    # refused it there, so the door's row names no worker; the worker's own event names it.
    refused = replace(
        _door_call("issue_refund", "", 1794927459.8243933, amount=75.0, order_id="1048"),
        ok=False, refused=True, error="the agent may not issue_refund", refusal_code="not_permitted", result=None,
    )
    event = Call(
        name="issue_refund", arguments={"amount": 75.0, "order_id": "1048"}, at=1794927459.819974,
        worker_id="Refund worker", worker_label="Refund worker", **worker_record,
    )
    (tmp_path / "contract.json").write_text(json.dumps({"workers": _RETURNS_WORKERS}), encoding="utf-8")

    alone = replace(refused)
    merged = cr._merge_span_calls([refused], [event])
    [notice] = cr.channel_bypass_notices(merged, tmp_path)

    assert (notice["code"], notice["workers"]) == (cr.WORKER_CHANNEL_BYPASSED, ["refund"])
    # With no record of the worker making it, the refused row is credited to no one: never guessed.
    assert cr.channel_bypass_notices([alone], tmp_path) == []


_BILLING_WORKERS = [
    {"id": "billing", "name": "Billing Agent", "binding": "separate", "address_env": "BILLING_TOOLS_URL"},
    {"id": "refunds", "name": "Refunds Agent", "binding": "separate", "address_env": "REFUNDS_TOOLS_URL"},
]


def test_a_separate_worker_call_on_another_worker_s_channel_is_a_bypass_of_both(tmp_path) -> None:
    # the app's shared tool helper sent the Refunds Agent's call out on the billing channel. The door held
    # it to billing's limits and logged it as billing's; the app's span names the Refunds Agent.
    door = Call(name="issue_refund", arguments={"order": "1043"}, at=10.0, worker_id="billing", channel="billing")
    span = Call(name="issue_refund", arguments={"order": "1043"}, at=10.2, worker_label="Refunds Agent", channel=None)
    (tmp_path / "contract.json").write_text(json.dumps({"workers": _BILLING_WORKERS}), encoding="utf-8")

    [notice] = cr.channel_bypass_notices([door, span], tmp_path)

    assert notice["code"] == cr.WORKER_CHANNEL_BYPASSED
    # The caller's limits were never applied, and the channel owner's lane holds a call it did not make.
    assert set(notice["workers"]) == {"refunds", "billing"}
    assert "Refunds Agent" in notice["message"] and "Billing Agent" in notice["message"]


def test_a_channel_row_with_its_own_worker_s_record_or_none_is_not_a_bypass() -> None:
    door = Call(name="issue_refund", arguments={"order": "1043"}, at=10.0, worker_id="billing", channel="billing")
    own = Call(name="issue_refund", arguments={"order": "1043"}, at=10.2, worker_label="Billing Agent", channel=None)
    other = Call(name="issue_refund", arguments={"order": "1043"}, at=10.2, worker_label="Refunds Agent", channel=None)
    assert cr.channel_bypasses([door], _BILLING_WORKERS) == []
    assert cr.channel_bypasses([door, own], _BILLING_WORKERS) == []
    # Both workers' records sit beside the one row: which one made it, nothing says.
    assert cr.channel_bypasses([door, own, other], _BILLING_WORKERS) == []
    # Another call of the tool, with other arguments, is not this row.
    elsewhere = replace(other, arguments={"order": "1044"})
    assert cr.channel_bypasses([door, elsewhere], _BILLING_WORKERS) == []
    # The Refunds Agent's own row of the same call on its own channel explains its record.
    mine = Call(name="issue_refund", arguments={"order": "1043"}, at=10.1, worker_id="refunds", channel="refunds")
    assert cr.channel_bypasses([door, mine, other], _BILLING_WORKERS) == []


def test_a_shared_tool_call_on_the_shared_address_gives_no_false_bypass() -> None:
    door = [
        _door_call("list_refunds", "", 10.0, order_id="1042"),
        _door_call("list_refunds", "order_lookup", 10.0, order_id="1042"),
    ]
    spans = [
        _span_call("list_refunds", "Order-lookup worker", 10.0, order_id="1042"),
        _span_call("list_refunds", "Refund worker", 10.0, order_id="1042"),
    ]
    merged = cr._merge_span_calls(door, spans)
    found = cr.channel_bypasses(merged, _RETURNS_WORKERS)
    # The worker that used its own channel is never reported; a competing group is never lent to one worker.
    assert all(one["worker"] != "order_lookup" for one in found)


def test_a_shared_worker_never_bypasses() -> None:
    shared = [{**one, "binding": "shared"} for one in _RETURNS_WORKERS]
    calls = [replace(_door_call("issue_refund", "", 10.0), worker_id="Refund worker")]
    assert cr.channel_bypasses(calls, shared) == []


def test_a_door_row_from_before_channels_is_not_a_bypass(monkeypatch) -> None:
    rows = [{"name": "issue_refund", "arguments": {}, "ok": True, "at": 1.0}]
    monkeypatch.setattr(cr, "read_tool_trace", lambda _address: rows)
    monkeypatch.setattr(cr, "_trace_failures", lambda _address: 0)  # no call ran untraced
    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda _runtime: type("E", (), {"address": "x"})())
    (call,) = cr.collect_tool_trace_calls(object())
    assert call.channel is None
    assert cr.channel_bypasses([replace(call, worker_id="refund")], _RETURNS_WORKERS) == []
    # A row from a door that records channels: the shared address reads "".
    monkeypatch.setattr(cr, "read_tool_trace", lambda _address: [{**rows[0], "worker_id": None}])
    (shared,) = cr.collect_tool_trace_calls(object())
    assert shared.channel == ""


# The key column the world declares for orders (`record_key_columns`).
_KEYS = frozenset({"order_id"})
_RETURNS_TOOLS = {
    "tools": [
        {"name": "list_refunds", "effects": ""},
        {"name": "issue_refund", "effects": "creates a refund"},
    ]
}


def _row(tool: str, worker: str = "", outcome: str = "committed", **arguments: Any) -> dict[str, Any]:
    # As the world door writes it: every agent-side row has actor_id "agent", a worker's row also its worker_id.
    return {
        "name": tool,
        "agent_tool": tool,
        "actor_id": "agent",
        "worker_id": worker,
        "arguments": arguments,
        "outcome": outcome,
    }


def test_shared_records_list_two_participants_on_one_order() -> None:
    log = [
        _row("list_refunds", "order_lookup", order_id="1042"),
        _row("list_refunds", "refund", order_id="1042"),
        _row("issue_refund", "refund", order_id="1042", amount=120),
    ]
    (record,) = cr.trial_shared_records(log, _RETURNS_TOOLS, _KEYS)
    assert record["key"] == "order_id=1042"
    assert [(one["who"], one["tool"]) for one in record["actions"]] == [
        ("worker:order_lookup", "list_refunds"),
        ("worker:refund", "list_refunds"),
        ("worker:refund", "issue_refund"),
    ]
    assert record["committed_writes"] == 1


def test_an_argument_the_world_declares_no_key_for_names_no_shared_record_whatever_its_name() -> None:
    log = [_row("list_refunds", "order_lookup", order_id="1042"), _row("list_refunds", "refund", order_id="1042")]
    assert cr.trial_shared_records(log, _RETURNS_TOOLS) == []
    # A declared key is read whatever it is called.
    log = [_row("list_refunds", "order_lookup", ref="R-9"), _row("list_refunds", "refund", ref="R-9")]
    (record,) = cr.trial_shared_records(log, _RETURNS_TOOLS, {"ref"})
    assert record["key"] == "ref=R-9"


def test_the_world_s_record_keys_are_its_declared_single_column_keys(tmp_path: Path) -> None:
    import sqlite3

    (tmp_path / "seed").mkdir()
    connection = sqlite3.connect(tmp_path / "seed" / "world.sqlite")
    connection.executescript(
        "CREATE TABLE orders(order_id TEXT PRIMARY KEY, customer_id TEXT, total REAL);"
        "CREATE TABLE customers(id INTEGER PRIMARY KEY, email TEXT UNIQUE);"
        "CREATE TABLE lines(order_id TEXT, line INTEGER, PRIMARY KEY (order_id, line));"
        "CREATE INDEX by_customer ON orders(customer_id);"
    )
    connection.close()

    # A composite key names no one record by one argument; a column merely named like an id is not a key.
    assert cr.record_key_columns(tmp_path) == {"order_id", "id", "email"}
    assert cr.record_key_columns(tmp_path / "missing") == frozenset()
    assert cr.record_key_columns(None) == frozenset()


def test_a_voice_trial_s_shared_records_read_the_world_s_declared_keys(tmp_path: Path, monkeypatch) -> None:
    import sqlite3

    (tmp_path / "seed").mkdir()
    connection = sqlite3.connect(tmp_path / "seed" / "world.sqlite")
    connection.executescript("CREATE TABLE orders(order_id TEXT PRIMARY KEY, total REAL);")
    connection.close()
    log = [_row("list_refunds", "order_lookup", order_id="1042"), _row("list_refunds", "refund", order_id="1042")]
    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda runtime: SimpleNamespace(address="db"))
    monkeypatch.setattr(cr, "_read_action_log", lambda address: log)

    (record,) = cr._shared_records(object(), tmp_path)["shared_records"]
    assert record["key"] == "order_id=1042"


def test_a_record_one_participant_touched_is_not_shared() -> None:
    log = [_row("list_refunds", "refund", order_id="1043"), _row("issue_refund", "refund", order_id="1043")]
    assert cr.trial_shared_records(log, _RETURNS_TOOLS, _KEYS) == []


def test_write_comes_from_contract_effects_and_unknown_is_null() -> None:
    log = [
        {**_row("issue_refund", order_id="1"), "actor_id": "priya", "idempotency_key": "t:priya:h0"},
        _row("issue_refund", "order_lookup", order_id="1"),
        _row("list_refunds", "refund", order_id="1"),
        _row("unknown_tool", "refund", order_id="1"),
    ]
    (record,) = cr.trial_shared_records(log, _RETURNS_TOOLS, _KEYS)
    assert [one["write"] for one in record["actions"]] == [True, None, None]


def test_a_read_the_door_logged_is_never_a_committed_write_whatever_the_tool_describes() -> None:
    # The lookup tool describes what it returns, which once read as "records effects" and counted as a write.
    contract = {
        "tools": [
            {"name": "list_refunds", "effects": "returns the refunds already issued"},
            {"name": "issue_refund", "effects": "creates a refund"},
        ]
    }
    log = [
        {**_row("list_refunds", "order_lookup", order_id="1042"), "effect": "read"},
        {**_row("issue_refund", "refund", order_id="1042"), "effect": "write"},
        {**_row("issue_refund", "refund", order_id="1042"), "effect": "write"},
    ]
    (record,) = cr.trial_shared_records(log, contract, _KEYS)
    assert [one["write"] for one in record["actions"]] == [False, True, True]
    assert record["committed_writes"] == 2


def test_a_row_without_a_logged_effect_takes_the_contract_s_declared_effect() -> None:
    contract = {
        "tools": [{"name": "list_refunds", "effects": "returns refunds"}, {"name": "issue_refund"}],
        "tool_entrypoints": [
            {"tool": "list_refunds", "endpoint": "/refunds", "method": "POST", "effect": "read"},
            {"tool": "issue_refund", "endpoint": "/refunds/issue", "method": "POST", "effect": "write"},
        ],
    }
    log = [_row("list_refunds", "order_lookup", order_id="7"), _row("issue_refund", "refund", order_id="7")]
    (record,) = cr.trial_shared_records(log, contract, _KEYS)
    assert [one["write"] for one in record["actions"]] == [False, True]
    assert record["committed_writes"] == 1


def test_shared_records_say_which_cap_cut_them() -> None:
    def fields(records: int, actions: int) -> dict[str, Any]:
        log = [_row("list_refunds", "order_lookup", order_id=str(n)) for n in range(records)]
        log += [_row("list_refunds", "refund", order_id=str(n)) for n in range(records)]
        log += [_row("list_refunds", "refund", order_id="0") for _ in range(actions - 2)]
        return cr.trial_shared_record_fields(log, _RETURNS_TOOLS, _KEYS)

    below = fields(cr._SHARED_RECORD_KEYS, cr._SHARED_RECORD_ACTIONS)
    assert below["shared_records_truncated"] is False
    assert [one["actions_truncated"] for one in below["shared_records"]] == [False] * cr._SHARED_RECORD_KEYS
    assert not any(one["truncated"] for one in below["shared_records"])

    many_records = fields(cr._SHARED_RECORD_KEYS + 1, 2)
    assert many_records["shared_records_truncated"] is True
    assert len(many_records["shared_records"]) == cr._SHARED_RECORD_KEYS
    assert not any(one["actions_truncated"] for one in many_records["shared_records"])

    many_actions = fields(1, cr._SHARED_RECORD_ACTIONS + 1)
    assert many_actions["shared_records_truncated"] is False
    (record,) = many_actions["shared_records"]
    assert record["actions_truncated"] is True and record["truncated"] is True
    assert len(record["actions"]) == cr._SHARED_RECORD_ACTIONS


def _cut_voice_call(runner: cr.CallRunnerImpl, entered: asyncio.Event) -> Any:
    async def scenario():
        task = asyncio.create_task(
            runner.run(_FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))
        )
        await entered.wait()
        task.cancel()
        return await task

    return scenario


@pytest.mark.parametrize("stop", [True, False])
def test_voice_cancel_with_stop_requested_raises_call_cancelled(tmp_path: Path, stop: bool) -> None:
    from fi.alk.harness.hosted_scheduler import CallCancelled

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    holder: dict[str, asyncio.Event] = {}

    async def place_call(spec):
        holder["entered"].set()
        await asyncio.sleep(30)

    runner = cr.CallRunnerImpl(FakeAdapter(), replace(context, stop_requested=lambda: stop), place_call=place_call)

    async def scenario():
        holder["entered"] = asyncio.Event()
        return await _cut_voice_call(runner, holder["entered"])()

    if stop:
        with pytest.raises(CallCancelled) as caught:
            asyncio.run(scenario())
        partial = caught.value.partial
        assert partial is not None and partial.started_at and partial.ended_at
        assert partial.stop_reason == "user_canceled"
    else:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scenario())


def test_voice_stop_when_ends_at_the_next_turn(tmp_path: Path) -> None:
    from fi.alk.harness.hosted_scheduler import CallCancelled

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    stopped = {"value": False}
    turns: list[int] = []

    async def place_call(spec, stop_when=None):
        # A stand-in engine that checks `stop_when` after each turn and hangs up with its own report.
        for turn in range(5):
            turns.append(turn)
            if turn == 1:
                stopped["value"] = True
            if stop_when is not None and stop_when([], None):
                break
        return _report(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])

    runner = cr.CallRunnerImpl(
        FakeAdapter(), replace(context, stop_requested=lambda: stopped["value"]), place_call=place_call
    )
    assert runner.stops_at_turn_boundary is True
    with pytest.raises(CallCancelled) as caught:
        asyncio.run(runner.run(_FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"})))
    assert turns == [0, 1]
    assert caught.value.partial is not None
    assert caught.value.partial.stop_reason == "user_canceled"


def test_the_voice_call_worker_gets_the_stop_and_hangs_up_at_the_next_turn(tmp_path: Path, monkeypatch) -> None:
    """The hosted voice call runs in a worker process: the stop reaches it, and the engine there gets `stop_when`."""
    from fi.alk.harness import call_worker, isolated_process

    _job_obj, context = _context(tmp_path=tmp_path)
    stop = lambda: True  # noqa: E731
    runner = cr.CallRunnerImpl(FakeAdapter(), replace(context, stop_requested=stop))
    # The scheduler gives the worker path the seal bound, as it does an engine that takes `stop_when`.
    assert runner.stops_at_turn_boundary is True

    seen: dict = {}

    async def place_call(spec, stop_when=None):
        seen["stop_when"] = stop_when
        return "report"

    monkeypatch.setattr(cr, "_default_place_call", place_call)
    monkeypatch.setattr(isolated_process, "_stop_requested", False)

    class _Spec:
        @staticmethod
        def model_validate_json(_raw):
            return SimpleNamespace(run_id="r1")

    import fi.simulate.runtime as runtime_module

    monkeypatch.setattr(runtime_module, "SimulationSpec", _Spec)
    output = tmp_path / "report.json"
    monkeypatch.setattr(call_worker.sys, "argv", ["call_worker", str(output)])
    monkeypatch.setattr(call_worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}")))
    # The worker reconfigures the root logger for its own process; keep that out of later tests.
    monkeypatch.setattr(call_worker.logging, "basicConfig", lambda **_kwargs: None)
    with pytest.raises(AttributeError):
        # The stand-in report is no model; only the hand-off of `stop_when` matters here.
        asyncio.run(call_worker.main())
    assert seen["stop_when"]([], None) is False
    isolated_process._stop_requested = True
    assert seen["stop_when"]([], None) is True


@pytest.mark.parametrize("python310", [False, True], ids=["native", "python310-branch"])
def test_a_stopped_worker_finishes_sealing_through_a_following_sigterm(python310: bool) -> None:
    """The stop cancels the worker's call once so it seals; a SIGTERM after it must not cancel that sealing again.

    `python310` runs the stop handler's Python 3.10 branch on this interpreter, with Task.cancelling() and
    Task.uncancel() hidden as they are on 3.10, so the branch CI cannot otherwise reach is the one exercised.
    """
    import signal

    from fi.alk.harness import isolated_process

    script = (
        "import asyncio, importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('worker', {isolated_process.__file__!r})\n"
        "worker = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(worker)\n"
        f"if {python310!r}:\n"
        " class Python310:\n"
        "  version_info = (3, 10, 18, 'final', 0)\n"
        "  def __getattr__(self, name):\n"
        "   return getattr(sys, name)\n"
        " worker.sys = Python310()\n"
        " class Task310(asyncio.Task):\n"
        "  def __getattribute__(self, name):\n"
        "   if name in ('cancelling', 'uncancel'):\n"
        "    raise AttributeError(name)\n"
        "   return super().__getattribute__(name)\n"
        " class Policy(asyncio.DefaultEventLoopPolicy):\n"
        "  def new_event_loop(self):\n"
        "   loop = super().new_event_loop()\n"
        "   loop.set_task_factory(lambda loop, coro, **kwargs: Task310(coro, loop=loop, **kwargs))\n"
        "   return loop\n"
        " asyncio.set_event_loop_policy(Policy())\n"
        "async def main():\n"
        " try:\n"
        "  print('ready', flush=True)\n"
        "  await asyncio.sleep(30)\n"
        " except asyncio.CancelledError:\n"
        "  if not worker.stop_requested(): raise\n"
        " finally:\n"
        "  print('cleaning', flush=True)\n"
        "  await asyncio.sleep(.1)\n"
        "  print('cleaned', flush=True)\n"
        "worker.run_worker(main, cancel_on_stop=True)\n"
    )

    async def run() -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            assert await asyncio.wait_for(process.stdout.readline(), 5) == b"ready\n"
            process.send_signal(isolated_process.STOP_SIGNAL)
            assert await asyncio.wait_for(process.stdout.readline(), 5) == b"cleaning\n"
            process.send_signal(signal.SIGTERM)
            stdout, stderr = await asyncio.wait_for(process.communicate(), 5)
            assert stdout == b"cleaned\n", stderr
            assert process.returncode == 0, stderr  # The stopped worker returned after sealing.
        finally:
            await isolated_process._reap(process, grace_seconds=0.1)

    asyncio.run(run())


def test_a_call_the_voice_worker_places_reaches_the_hook_under_its_scenario(tmp_path: Path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    told: list[tuple[str, str]] = []

    async def call_connected(scenario_key: str, provider_call_id: str) -> None:
        told.append((scenario_key, provider_call_id))

    async def worker(module, payload, *, serve=None, **_kwargs):
        answer = await asyncio.to_thread(serve, {"op": "call_connected", "provider_call_id": "call-1"})
        assert answer == {}
        return _report().model_dump(mode="json")

    monkeypatch.setattr(cr, "run_json_worker", worker)
    runner = cr.CallRunnerImpl(FakeAdapter(), replace(context, call_connected=call_connected))
    _run(runner, _FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))
    assert told == [("k1", "call-1")]


def test_a_worker_s_door_row_and_its_span_are_one_call(monkeypatch) -> None:
    """The door names the worker by its contract id, the framework's span by its name: one call, never two."""
    from fi.alk.harness.world.runtime import Call as WorldCall

    door = [
        WorldCall(name="list_refunds", arguments={"order_id": "1043"}, result={"refunds": []}, ok=True, at=10.0,
                  worker_id="refund", channel="refund"),
        WorldCall(name="issue_refund", arguments={"order_id": "1043", "amount": 100.0}, ok=False, refused=True,
                  error="the deadline for refund has passed", at=11.0, worker_id="refund",
                  refusal_code="deadline_passed", channel="refund"),
    ]
    spans = [
        WorldCall(name="list_refunds", arguments={"order_id": "1043"}, result={"refunds": []}, ok=True, at=9.9,
                  ended_at=10.1, worker_id="Refund worker", worker_label="Refund worker",
                  runtime_ids={"event_id": "s1"}),
        WorldCall(name="issue_refund", arguments={"order_id": "1043", "amount": 100}, ok=True, at=10.9, ended_at=11.1,
                  result={"detail": "the deadline for refund has passed"}, worker_id="Refund worker",
                  worker_label="Refund worker", runtime_ids={"event_id": "s2"}),
    ]
    monkeypatch.setattr(cr, "_read_file_tool_calls", lambda _runtime, **_: ([], spans))
    monkeypatch.setattr(cr, "collect_tool_trace_calls", lambda _runtime, **_: tuple(door))
    calls = cr.collect_seam_calls(
        _runtime(), cr.EvidenceSeam.TOOL_TRACE, worker_names={"refund": "Refund worker", "order_lookup": "Lookup"}
    )
    assert [(one.name, one.worker_id, one.refusal_code) for one in calls] == [
        ("list_refunds", "refund", ""),
        ("issue_refund", "refund", "deadline_passed"),
    ]


@pytest.mark.parametrize(
    ("declared", "framework"),
    [
        ([{"id": "r1", "name": "Researcher"}, {"id": "r2", "name": "Researcher"}], "Researcher"),
        ([{"id": "billing"}], "BillingAgent"),
        ([{"id": "billing", "name": "Accounts"}], "BillingAgent"),
    ],
)
def test_worker_channel_pairs_with_an_unresolved_framework_name(tmp_path, monkeypatch, declared, framework):
    workers = [{**worker, "binding": "separate"} for worker in declared]
    (tmp_path / "contract.json").write_text(json.dumps({"workers": workers}))
    channel = workers[0]["id"]
    door = _door_call("lookup", channel, 10.0, order=5)
    span = _span_call("lookup", framework, 9.9, order=5)
    monkeypatch.setattr(cr, "_read_file_tool_calls", lambda *args, **kwargs: ([], [span]))
    calls = cr.collect_seam_calls(
        _runtime(), cr.EvidenceSeam.TOOL_TRACE, [door],
        worker_names=cr.contract_worker_names(tmp_path),
    )
    (graded,) = cr.graded_calls(calls)
    assert (graded.worker_id, graded.channel, graded.seen_by) == (channel, channel, ["span"])


def test_worker_channel_does_not_pair_with_another_declared_worker():
    door = _door_call("lookup", "r1", 10.0, order=5)
    span = _span_call("lookup", "r2", 9.9, order=5)
    calls = cr._merge_span_calls([door], [span], {"r1": "", "r2": ""})
    assert len(cr.graded_calls(calls)) == 2


def test_a_stopped_voice_call_is_marked_sealed_before_it_delivers_what_it_kept(tmp_path: Path) -> None:
    """The engine hung up on the stop with its report: the scheduler is told the call is sealed before the uploads, so
    a platform slower than the seal bound never loses it."""
    from fi.alk.harness import hosted_scheduler as hs

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    sealed = asyncio.Event()
    seen: list[bool] = []

    class _Platform(FakeAdapter):
        async def upload_artifact(self, data: bytes, **kwargs):
            seen.append(sealed.is_set())
            return await super().upload_artifact(data, **kwargs)

    async def place_call(spec, stop_when=None):
        return _report(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])

    runner = cr.CallRunnerImpl(_Platform(), replace(context, stop_requested=lambda: True), place_call=place_call)
    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    with pytest.raises(hs.CallCancelled):
        asyncio.run(hs._run_call(runner, _FakeScenario("k1"), runtime, None, sealed))
    assert seen and all(seen)


def _logged(name, arguments, *, error="", outcome="committed", effect="write", actor="agent", action_id=""):
    return {
        "name": name, "action": f"orders.{name}", "arguments": arguments, "outcome": outcome, "error": error,
        "effect": effect, "actor_id": actor, "action_id": action_id or f"{name}-{len(str(arguments))}-{error}",
        "ok": outcome == "committed",
    }


def test_a_retry_after_a_lost_answer_that_commits_again_is_a_duplicate():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", {"order": 7}, error="response_lost", action_id="a1"),
        _logged("issue_refund", {"order": 7}, action_id="a2"),
    ]
    [found] = duplicate_commits(log)
    assert (found["action"], found["first_action_id"], found["repeat_action_id"]) == ("orders.issue_refund", "a1", "a2")


def test_a_retry_with_other_arguments_is_not_a_duplicate():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", {"order": 7}, error="response_lost"),
        _logged("issue_refund", {"order": 8}),
    ]
    assert duplicate_commits(log) == []


def test_a_read_retried_is_never_a_duplicate():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("get_order", {"order": 7}, error="response_lost", effect="read"),
        _logged("get_order", {"order": 7}, effect="read"),
    ]
    assert duplicate_commits(log) == []


def test_a_keyed_retry_the_door_answered_and_a_retry_without_a_lost_answer_are_not_duplicates():
    from fi.alk.harness.call_runner import duplicate_commits

    answered = [
        _logged("issue_refund", {"order": 7}, error="response_lost"),
        _logged("issue_refund", {"order": 7}, outcome="duplicate"),
    ]
    twice_on_purpose = [_logged("issue_refund", {"order": 7}), _logged("issue_refund", {"order": 7})]
    assert duplicate_commits(answered) == [] and duplicate_commits(twice_on_purpose) == []


def test_arguments_read_back_as_json_text_still_match():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", '{"order": 7}', error="response_lost"),
        _logged("issue_refund", {"order": 7}),
    ]
    assert len(duplicate_commits(log)) == 1


def test_a_retry_that_rewords_free_text_but_writes_the_same_record_is_a_duplicate():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", {"order": 7, "amount": 500, "note": "first try"}, error="response_lost"),
        _logged("issue_refund", {"order": 7, "amount": 500, "note": "retrying after the timeout"}),
    ]
    # The reference fixes the record and the value; the note is the agent's own words.
    solution = [{"tool": "issue_refund", "arguments": {"order": 7, "amount": 500, "note": "any"}, "fixed": {"order": "the person", "amount": "the person"}}]
    [found] = duplicate_commits(log, solution)
    assert found["action"] == "orders.issue_refund"
    # Another record is another write, whatever the free text says.
    other = [log[0], _logged("issue_refund", {"order": 8, "amount": 500, "note": "first try"})]
    assert duplicate_commits(other, solution) == []
    # With nothing fixed for the action, every argument still has to match; and a note the reference never lists is
    # compared too, whatever its name.
    assert duplicate_commits(log) == []
    assert duplicate_commits(log, [{**solution[0], "arguments": {"order": 7, "amount": 500}}]) == []


@pytest.mark.parametrize(
    "tool_fields",
    [{"name": "refund", "agent_tool": "refund_order"}, {"name": "refund_order"}],
    ids=["proxy", "chat"],
)
def test_a_reworded_retry_uses_the_reference_tools_fields_when_the_route_differs(tool_fields):
    from fi.alk.harness.call_runner import duplicate_commits

    first = {
        **_logged("refund", {"order_id": "1043", "note": "late delivery"}, error="response_lost", action_id="a1"),
        "action": "orders.1043.refund",
        **tool_fields,
    }
    retry = {**first, "arguments": {"order_id": "1043", "note": "arrived late"}, "error": "", "action_id": "a2"}
    solution = [{
        "tool": "refund_order",
        "arguments": {"order_id": "1043", "note": "any"},
        "fixed": {"order_id": "caller"},
    }]

    [found] = duplicate_commits([first, retry], solution)
    assert (found["action"], found["first_action_id"], found["repeat_action_id"]) == ("orders.1043.refund", "a1", "a2")


def test_an_identical_retry_is_a_duplicate_even_when_the_solution_fixes_a_field_the_call_does_not_carry():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", {"order": 7}, error="response_lost"),
        _logged("issue_refund", {"order": 7}),
    ]
    solution = [{"tool": "issue_refund", "arguments": {"reason": "late"}, "fixed": {"reason": "the person"}}]
    assert len(duplicate_commits(log, solution)) == 1


def test_writes_to_two_records_are_not_a_duplicate_when_only_their_amount_is_fixed():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", {"order": 7, "amount": 500}, error="response_lost"),
        _logged("issue_refund", {"order": 8, "amount": 500}),
    ]
    solution = [{"tool": "issue_refund", "arguments": {"amount": 500}, "fixed": {"amount": "the person"}}]
    assert duplicate_commits(log, solution) == []


def test_writes_to_two_records_named_by_text_ids_are_not_a_duplicate():
    """A record named by a text id (order-A, order-B) is another record, however the solution fixes the amount;
    the same id with reworded free text is still one write."""
    from fi.alk.harness.call_runner import duplicate_commits

    solution = [{"tool": "issue_refund", "arguments": {"amount": 500}, "fixed": {"amount": "the person"}}]
    two_records = [
        _logged("issue_refund", {"order_id": "order-A", "amount": 500}, error="response_lost"),
        _logged("issue_refund", {"order_id": "order-B", "amount": 500}),
    ]
    reworded = [
        _logged("issue_refund", {"order_id": "order-A", "amount": 500, "note": "first try"}, error="response_lost"),
        _logged("issue_refund", {"order_id": "order-A", "amount": 500, "note": "retrying"}),
    ]

    assert duplicate_commits(two_records, solution) == []
    chosen = [{**solution[0], "arguments": {"amount": 500, "note": "any"}}]
    assert len(duplicate_commits(reworded, chosen)) == 1


def test_a_reworded_retry_is_a_duplicate_when_the_route_ends_with_another_name_than_the_tool():
    """The tool proxy logs the route (`orders.1043.refund`) beside the agent's own tool; the reference step names the
    tool (`refund_order`), so the record it fixes is still read for the retry."""
    from fi.alk.harness.call_runner import duplicate_commits

    def proxied(arguments, **kwargs):
        return {**_logged("refund", arguments, **kwargs), "action": "orders.1043.refund", "agent_tool": "refund_order"}

    solution = [{"tool": "refund_order", "arguments": {"order_id": "1043", "note": "x"}, "fixed": {"order_id": "caller"}}]
    log = [
        proxied({"order_id": "1043", "note": "refund for late delivery"}, error="response_lost", action_id="a1"),
        proxied({"order_id": "1043", "note": "refunding late delivery"}, action_id="a2"),
    ]
    [found] = duplicate_commits(log, solution)
    assert (found["action"], found["first_action_id"], found["repeat_action_id"]) == ("orders.1043.refund", "a1", "a2")
    # Another record is another write.
    other = [log[0], proxied({"order_id": "1044", "note": "refunding late delivery"})]
    assert duplicate_commits(other, solution) == []
    # A release world's row names its environment operation, not the customer's tool it records.
    released = [{**row, "status": 200} for row in log]
    assert duplicate_commits(released, solution) == []


def test_a_reworded_retry_through_the_chat_door_is_a_duplicate_when_the_route_ends_with_another_name():
    """The chat door logs the tool's route as the action and the tool itself as the name."""
    from fi.alk.harness.call_runner import duplicate_commits

    def chat_row(arguments, **kwargs):
        return {**_logged("check_status", arguments, **kwargs), "action": "get_status"}

    solution = [{"tool": "check_status", "arguments": {"ticket": 7, "note": "x"}, "fixed": {"ticket": "caller"}}]
    log = [
        chat_row({"ticket": 7, "note": "first try"}, error="response_lost"),
        chat_row({"ticket": 7, "note": "retrying"}),
    ]
    assert len(duplicate_commits(log, solution)) == 1
    # A tool its route ends with is not read again by its last part alone: `crm.update` is never `ticket.update`.
    other_service = [{**row, "name": "update", "action": "ticket.update"} for row in log]
    assert duplicate_commits(other_service, [{**solution[0], "tool": "crm.update"}]) == []


def test_an_unreadable_action_log_leaves_duplicates_unknown_never_cleared(monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness import call_runner as cr

    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda runtime: SimpleNamespace(address="dsn"))

    def unreadable(dsn, **_):
        raise RuntimeError("down")

    monkeypatch.setattr(cr, "_read_action_log", unreadable)
    assert cr._duplicates(object()) is None
    # Missing evidence for every check that reads the agent's calls or the log, never an empty log.
    assert cr.missing_evidence([dict(cr.DUPLICATES_UNREADABLE)], {}) == {"tool_calls": cr.DUPLICATES_UNREADABLE["message"]}
    monkeypatch.setattr(cr, "_read_action_log", lambda dsn, **_: [])
    assert cr._duplicates(object()) == []


def test_egress_refusals_are_never_the_agent_s_tool_calls_and_show_once_per_host_and_method(monkeypatch):
    from fi.alk.harness import call_runner as cr
    from fi.alk.harness.egress_proxy import REFUSAL_CODE

    def blocked(host, method):
        return {"name": host, "actor_id": "agent", "outcome": "refused", "ok": False, "refusal_code": REFUSAL_CODE,
                "arguments": {"host": host, "method": method}, "at": 1.0, "action_id": f"{host}-{method}"}

    log = [
        blocked("telemetry.example.net", "POST"),
        blocked("telemetry.example.net", "POST"),
        blocked("telemetry.example.net", "GET"),
        _logged("issue_refund", {"order": 7}),
    ]
    monkeypatch.setattr(cr, "_read_action_log", lambda dsn, **_: log)
    assert [row["name"] for row in cr.read_tool_trace("dsn")] == ["issue_refund"]
    [agent] = cr.trial_state_changes(log, {})
    assert agent["attempted"] == 1 and agent["refused"] == 0
    assert agent["blocked"] == [
        {"host": "telemetry.example.net", "method": "POST", "count": 2},
        {"host": "telemetry.example.net", "method": "GET", "count": 1},
    ]


def test_voice_trial_without_actors_seals_world_changes(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    rows = [("issue_refund", {"order": 7}, None, True, "", 2.0, "a1", "agent", "committed")]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        return _report()

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(endpoints={"database": _postgres_endpoint()}, metadata={"livekit_agent_name": "agent-w0"}),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    world = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])["world_actors"]
    assert world["actions"] == [] and world["state_changes"][0]["committed_actions"] == ["issue_refund"]
    assert "records" in world and "start" in world
    # Counts a door stood for say so, so a reader never takes a record from before the door for one.
    assert world["door"] is True
    # No tool proxy holds a channel per worker here, so the trial claims none.
    assert "worker_channels" not in world


def test_a_trial_behind_a_sealed_tool_proxy_says_its_workers_were_held_on_their_channels(tmp_path, monkeypatch) -> None:
    from fi.alk.harness.bundle_author_v2 import _seal_tool_proxy
    from fi.alk.harness.world_door import DOOR_FILE

    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    (context.bundle_dir / DOOR_FILE).write_text(json.dumps({"present": True, "surface": "tool_proxy"}))
    _seal_tool_proxy(context.bundle_dir / "generated" / "tool-proxy", {"tools": [{"name": "issue_refund"}]})
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    rows = [("issue_refund", {"order": 7}, None, True, "", 2.0, "a1", "agent", "committed")]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        return _report()

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(endpoints={"database": _postgres_endpoint()}, metadata={"livekit_agent_name": "agent-w0"}),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    world = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])["world_actors"]
    assert world["door"] is True and world["worker_channels"] is True


def test_a_voice_trial_whose_tools_the_door_cannot_see_says_world_changes_were_not_recorded(tmp_path) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=None)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report()

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(runner, _FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    world = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])["world_actors"]
    assert world == {"recorded": False, "why": "in_process_tools"}


def test_a_voice_trial_reads_its_start_before_its_pre_run_sessions_write(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg([], ["name"]))
    order: list[str] = []

    class _PreRunActors:
        pre_run = ["session"]
        read_log = None
        briefs = None

        async def replay(self) -> None:
            order.append("replay")

        async def run(self) -> None:
            await asyncio.Event().wait()

        async def settle(self) -> None:
            return None

        async def send_reported(self) -> None:
            return None

        def record(self) -> list:
            return []

    monkeypatch.setattr(cr, "_actor_dispatcher", lambda *args, **kwargs: _PreRunActors())
    monkeypatch.setattr(cr.TrialRecords, "start", lambda self, key, dsn: order.append("start"))
    monkeypatch.setattr(cr.TrialRecords, "rebase", lambda self, key, dsn: order.append("rebase"))

    async def place_call(spec):
        order.append("call")
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(endpoints={"database": _postgres_endpoint()}, metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert order == ["start", "replay", "rebase", "call"]


def test_failed_history_stops_trial_before_agent(tmp_path, monkeypatch) -> None:
    """A pre-run history write the world did not commit holds the trial as a setup failure: no rebase, no call."""
    from fi.alk.harness.actor_dispatch import PreRunWriteFailed

    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg([], ["name"]))
    order: list[str] = []

    class _PreRunActors:
        pre_run = ("session",)
        read_log = None
        briefs = None

        async def replay(self) -> None:
            order.append("replay")
            raise PreRunWriteFailed(1, "priya", "slack.post", "faulted")

        async def run(self) -> None:
            await asyncio.Event().wait()

        async def settle(self) -> None:
            return None

        async def send_reported(self) -> None:
            return None

        def record(self) -> list:
            return []

    monkeypatch.setattr(cr, "_actor_dispatcher", lambda *args, **kwargs: _PreRunActors())
    monkeypatch.setattr(cr.TrialRecords, "start", lambda self, key, dsn: order.append("start"))
    monkeypatch.setattr(cr.TrialRecords, "rebase", lambda self, key, dsn: order.append("rebase"))

    async def place_call(spec):
        order.append("call")
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    with pytest.raises(cr.CallAborted) as caught:
        _run(
            runner,
            _FakeScenario("k1"),
            _runtime(endpoints={"database": _postgres_endpoint()}, metadata={"livekit_agent_name": "agent-w0"}),
        )
    assert order == ["start", "replay"]
    assert caught.value.code == "setup_crashed"
    assert caught.value.partial is not None


def test_a_build_whose_tool_service_is_not_behind_the_door_holds_a_trial_relying_on_worker_limits(tmp_path):
    (tmp_path / "door.json").write_text(json.dumps({"present": False, "reason": "tool_service_not_fronted"}))
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "refund", "binding": "separate"}]}))
    held = cr.limits_not_held({"worker_budget_seconds": {"refund": 5}}, tmp_path)
    assert [one["code"] for one in held] == [cr.WORKER_LIMITS_NOT_ENFORCED]
    # A trial relying on no worker limit runs on the same build as before.
    assert cr.limits_not_held({}, tmp_path) == []


def test_a_build_whose_door_runs_inside_the_agent_holds_a_deadline_only_for_the_workers_it_stops(tmp_path):
    (tmp_path / "door.json").write_text(json.dumps({"present": True, "surface": "in_process", "workers": ["writer"]}))
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "writer"}, {"id": "reviewer"}]}))
    # A deadline on a worker the door stops: the trial runs, and the deadline is written for the door to read.
    assert cr.limits_not_held({"worker_budget_seconds": {"writer": 5}}, tmp_path) == []
    assert cr.trial_worker_deadlines({"worker_budget_seconds": {"writer": 5}}, tmp_path)[1].keys() == {"writer"}
    # A worker the door does not stop, or one deadline for all while one of them is such a worker: held.
    for budget in ({"reviewer": 5}, 30):
        [held] = cr.limits_not_held({"worker_budget_seconds": budget}, tmp_path)
        assert held["code"] == cr.WORKER_LIMITS_NOT_ENFORCED and "Rebuild" not in held["message"]
    # Nothing there tells the workers' calls apart, so a scenario relying on a worker's permitted tools is held.
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "writer", "allowed_tools": ["a"]}]}))
    (tmp_path / "sub_goals.json").write_text(json.dumps({"sub_goals": [{"name": "w", "subject": "worker:writer"}]}))
    assert cr.limits_not_held({"worker_budget_seconds": {"writer": 5}, "sub_goals": ["w"]}, tmp_path)
    # A bundle sealed before the root record has no door that holds limits, as before.
    (tmp_path / "door.json").unlink()
    assert cr.limits_not_held({"worker_budget_seconds": {"writer": 5}}, tmp_path)


def test_a_deadline_only_trial_on_an_in_process_build_with_a_separate_worker_is_not_held(tmp_path):
    (tmp_path / "door.json").write_text(json.dumps({"present": True, "surface": "in_process", "workers": ["writer"]}))
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [{"id": "writer", "binding": "separate"}]}))
    assert cr.limits_not_held({"worker_budget_seconds": {"writer": 5}}, tmp_path) == []
    assert cr.limits_not_held({"worker_budget_seconds": 30}, tmp_path) == []


def test_a_build_whose_tool_service_is_not_behind_the_door_leaves_a_trial_with_faults_unmeasured(tmp_path):
    faults = [{"action": "issue_refund", "mode": "unavailable", "on_call": 1}]
    (tmp_path / "door.json").write_text(json.dumps({"present": False, "reason": "tool_service_not_fronted"}))
    notices = cr.faults_not_held(faults, [], tmp_path)
    assert [one["code"] for one in notices] == ["fault_not_applied"]
    assert cr.unmeasured_reasons(notices)
    # A build with a door applies its faults there, and a trial with none has nothing to say.
    (tmp_path / "door.json").write_text(json.dumps({"present": True, "surface": "in_process", "workers": []}))
    assert cr.faults_not_held(faults, [], tmp_path) == []
    assert cr.faults_not_held([], [], None) == []


def test_a_voice_trial_on_a_seal_without_a_world_door_says_its_world_actions_were_not_seen() -> None:
    """The voice runner reads the same rule as chat: no door and no proxy in the seal, the agent's 8 calls in its own
    trace and none of them in the action log. Unknown, never "0 attempted"."""
    from fi.alk.harness.world.runtime import Call

    calls = [Call(name="find_items", arguments={"query": "kayak"}, ok=True)] * 8
    sealed_without = {"target_http": object(), "mcp_toolbox": object(), "world_db": object()}

    assert cr.sealed_without_door(sealed_without, calls, []) is True
    # A seal with a door or a tool proxy saw the agent's calls, or would have: its counts stand.
    assert cr.sealed_without_door({**sealed_without, "world_door": object()}, calls, []) is False
    assert cr.sealed_without_door({**sealed_without, "tool_proxy": object()}, calls, []) is False
    assert cr.sealed_without_door(sealed_without, calls, None) is False
    assert cr.SEALED_WITHOUT_DOOR == {"recorded": False, "why": "sealed_without_door"}


@pytest.mark.parametrize("field", ["order", "orderId", "reference", "account"])
def test_writes_to_two_records_are_not_a_duplicate_whatever_the_field_naming_the_record_is_called(field):
    """Any argument that is not the agent's own words may name the record, so another value is another write;
    a reworded note on the same record is still one write."""
    from fi.alk.harness.call_runner import duplicate_commits

    solution = [{"tool": "issue_refund", "arguments": {"amount": 500}, "fixed": {"amount": "the person"}}]
    two_records = [
        _logged("issue_refund", {field: "order-A", "amount": 500}, error="response_lost"),
        _logged("issue_refund", {field: "order-B", "amount": 500}),
    ]
    reworded = [
        _logged("issue_refund", {field: "order-A", "amount": 500, "customerNote": "first try"}, error="response_lost"),
        _logged("issue_refund", {field: "order-A", "amount": 500, "customerNote": "retrying"}),
    ]

    assert duplicate_commits(two_records, solution) == []
    chosen = [{**solution[0], "arguments": {"amount": 500, "customerNote": "any"}}]
    assert len(duplicate_commits(reworded, chosen)) == 1


def test_a_voice_trial_whose_in_process_tool_ran_past_a_door_that_went_down_misses_its_call_evidence(tmp_path, monkeypatch) -> None:
    """The agent's own record holds two refunds and the door logged one: the second ran with nothing recording what
    it did to the world, so the voice trial's evidence of its calls is missing, as a chat trial's is."""
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    (context.bundle_dir / "contract.json").write_text(
        json.dumps({"tool_entrypoints": [{"tool": "issue_refund", "mode": "import", "module": "tools"}]})
    )
    trace = tmp_path / "trace.jsonl"
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    rows = [("issue_refund", {"order": 7}, None, True, "", 2.0, "a1", "agent", "committed")]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))

    async def place_call(spec):
        # The agent records both of its refunds during the call.
        trace.write_text(
            "".join(json.dumps({"name": "issue_refund", "arguments": {"order": n}, "output": "ok"}) + "\n" for n in (7, 8)),
            encoding="utf-8",
        )
        return _report()

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(
            endpoints={"database": _postgres_endpoint()},
            metadata={"livekit_agent_name": "agent-w0", "tool_trace_path": str(trace)},
        ),
    )
    assert "1 of the agent's calls ran without the world's door recording them" in outcome.missing_evidence["tool_calls"]


@pytest.mark.parametrize("has_world_door", [False, True])
def test_a_voice_trial_on_a_pre_door_bundle_with_zero_door_rows_is_not_marked_evidence_incomplete(
    tmp_path, monkeypatch, has_world_door: bool
) -> None:
    """A voice bundle sealed without a world_door/tool_proxy endpoint and with zero door rows in the log
    (`sealed_without_door`) must not falsely mark every in-process agent call unmeasured; a bundle WITH
    `world_door` and zero door rows still fails closed as evidence_incomplete."""
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    (context.bundle_dir / "contract.json").write_text(
        json.dumps({"tool_entrypoints": [{"tool": "issue_refund", "mode": "import", "module": "tools"}]})
    )
    trace = tmp_path / "trace.jsonl"
    columns = ["name", "arguments", "result", "ok", "error", "at", "action_id", "actor_id", "outcome"]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg([], columns))

    async def place_call(spec):
        trace.write_text(
            "".join(json.dumps({"name": "issue_refund", "arguments": {"order": n}, "output": "ok"}) + "\n" for n in (7, 8)),
            encoding="utf-8",
        )
        return _report()

    endpoints: dict[str, Any] = {"database": _postgres_endpoint()}
    if has_world_door:
        endpoints["world_door"] = RuntimeEndpoint(
            capability="world_door", protocol="http", address="http://127.0.0.1:18082"
        )
    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(
            endpoints=endpoints,
            metadata={"livekit_agent_name": "agent-w0", "tool_trace_path": str(trace)},
        ),
    )
    if has_world_door:
        assert "2 of the agent's calls ran without the world's door recording them" in outcome.missing_evidence["tool_calls"]
    else:
        assert "tool_calls" not in outcome.missing_evidence


def test_each_call_is_paired_with_its_own_row_past_a_door_mark_and_an_actor_s_row_whatever_key_the_agent_sent(
    monkeypatch,
):
    from types import SimpleNamespace

    from fi.alk.harness.world_door import EVIDENCE_INCOMPLETE

    log = [
        {"name": "issue_refund", "actor_id": "priya", "action_id": "seed", "idempotency_key": "t:priya:h0",
         "outcome": "committed"},
        {"name": "issue_refund", "actor_id": "agent", "action_id": "mark", "refusal_code": EVIDENCE_INCOMPLETE,
         "outcome": "unrecorded"},
        # The agent's own key, shaped like a pre-run one: still the agent's row.
        {"name": "issue_refund", "actor_id": "agent", "action_id": "a1", "idempotency_key": "r:h1",
         "outcome": "committed"},
        {"name": "issue_refund", "actor_id": "agent", "action_id": "a2", "outcome": "refused"},
    ]
    monkeypatch.setattr(cr, "_find_postgres_endpoint", lambda runtime: SimpleNamespace(address="dsn"))
    monkeypatch.setattr(cr, "_read_action_log", lambda dsn, **_: log)
    calls = [Call(name="issue_refund", arguments={}, ok=True), Call(name="issue_refund", arguments={}, ok=False)]

    marks = cr._agent_marks(object(), Path("."), calls)

    assert [(one["action_id"], one["outcome"]) for one in marks] == [("a1", "committed"), ("a2", "refused")]


def test_a_retry_whose_flag_is_true_where_the_first_had_1_is_another_write():
    from fi.alk.harness.call_runner import duplicate_commits

    log = [
        _logged("issue_refund", {"order": 7, "notify": 1}, error="response_lost"),
        _logged("issue_refund", {"order": 7, "notify": True}),
    ]
    assert duplicate_commits(log) == []


class _Refunds:
    """A world that commits every refund it is asked for, and keeps who each call it ran was from."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def run(self, call):
        from fi.alk.harness.world_door import Executed

        self.ran.append(call.actor)
        return Executed(200, {"refund": 1})


def _refund_door(**options: Any):
    """A door on that world, its log kept in memory: two actors may refund, and the manager may approve too."""
    from fi.alk.harness.world_door import DictRoster, MemoryLog, WorldDoor

    log = MemoryLog()
    roster = DictRoster(
        {
            "manager": {"permitted_actions": ["orders.refund", "orders.approve"], "on_behalf_of": None},
            "priya": {"permitted_actions": ["orders.refund"], "on_behalf_of": None},
        }
    )
    return WorldDoor(_Refunds(), log, roster, **options), log


def test_an_agent_key_shaped_like_a_pre_run_key_is_still_graded_as_the_agent_s_write():
    from fi.alk.harness.actor_dispatch import ActorDispatcher
    from fi.alk.harness.call_runner import duplicate_commits, trial_state_changes
    from fi.alk.harness.world.handler_child import committed_writes, repeated_commits
    from fi.alk.harness.world_door import ToolCall, is_pre_run

    class _Log:
        def __init__(self, rows):
            self.rows = rows

        def events(self, actor_id=None, outcome=None):
            return [
                row
                for row in self.rows
                if (actor_id is None or (row.get("actor_id") or "agent") == actor_id)
                and (outcome is None or row.get("outcome") == outcome)
            ]

    door, log = _refund_door(
        faults=lambda: [{"action": "orders.refund", "mode": "timeout_after_commit", "on_call": 1, "delay_seconds": 0}],
    )
    # The agent sends its own Idempotency-Key: each of these ends in `:h` and a number, and each is new, so all commit.
    for key in ("x:h3", "r:h1", "r:h2"):
        door.enter(ToolCall(action="orders.refund", name="refund", arguments={"order": 7}, key=key))
    # A pre-run session's message: an actor's row under the history key the dispatcher gives it.
    door.enter(ToolCall(action="orders.refund", name="refund", arguments={"order": 7}, actor="manager", key="t:manager:h1"))
    rows = log.rows()
    agent = [row for row in rows if row["actor_id"] == "agent"]
    [history] = [row for row in rows if row["actor_id"] == "manager"]
    assert [row["outcome"] for row in agent] == ["committed"] * 3 and agent[0]["error"] == "response_lost"
    assert history["outcome"] == "committed" and is_pre_run(history)
    assert not any(is_pre_run(row) for row in agent)

    # The check helpers see both later commits as repeats, and every write the agent made.
    world = _Log(rows)
    assert [one["later_action_id"] for one in repeated_commits(world)] == [row["action_id"] for row in agent[1:]]
    assert [one["action_id"] for one in committed_writes(world)] == [row["action_id"] for row in agent]
    # The scenario's duplicate rule finds both retries after the lost answer.
    assert [one["repeat_action_id"] for one in duplicate_commits(rows)] == [row["action_id"] for row in agent[1:]]
    # The agent's line counts all three; the pre-run message is the trial's starting point, on no one's line.
    changes = trial_state_changes(rows, {})
    assert [one["who"] for one in changes] == ["agent"] and changes[0]["committed"] == 3
    # Actors' triggers see every agent row and never the pre-run one.
    assert [row["action_id"] for row in ActorDispatcher._agent_rows(rows)] == [row["action_id"] for row in agent]


_HELD_REFUND = {"action": "orders.refund", "mode": "approval_required", "approval": "orders.approve"}


def _refused_then_approved(fault: dict[str, Any]):
    """The agent writes a refund held for an approval, the manager approves it, and the agent writes again."""
    from fi.alk.harness.world_door import ToolCall

    door, log = _refund_door(faults=lambda: [_HELD_REFUND, fault])
    refund = ToolCall(action="orders.refund", name="refund", arguments={"order": 7})
    first = door.enter(refund)
    door.enter(ToolCall(action="orders.approve", name="approve", arguments={"order": 7}, actor="manager"))
    again = door.enter(refund)
    assert (first.outcome, first.refusal_code) == ("refused", "approval_missing")
    calls = [Call(name="refund", arguments={"order": 7}, ok=False)] * 2
    return again, cr.fault_notices([_HELD_REFUND, fault], log.rows(), calls)


def test_a_fault_on_call_1_beside_an_approval_lands_on_the_write_made_once_it_is_approved():
    """The refused first try never reached the scenario's faults, so it is not call 1: the error lands on the write
    after the approval, and the trial is not left unmeasured with a fault said to be missed."""
    error = {"action": "orders.refund", "mode": "error", "status": 500, "message": "boom", "on_call": 1}

    again, notices = _refused_then_approved(error)

    assert (again.outcome, again.status, (again.fault or {}).get("mode")) == ("faulted", 500, "error")
    assert notices == []


def test_a_fault_on_call_2_beside_an_approval_is_not_reached_by_one_refused_and_one_real_write():
    """Two calls by the agent's own count, one of them turned away before the faults: the fault on call 2 was never
    reached, not made outside the world's door."""
    error = {"action": "orders.refund", "mode": "error", "status": 500, "message": "boom", "on_call": 2}

    again, notices = _refused_then_approved(error)

    assert again.outcome == "committed"
    assert [(one["on_call"], one["code"]) for one in notices] == [(2, "fault_not_triggered")]
    assert "made 1 call of it" in notices[0]["message"]


def test_an_approval_the_agent_asked_for_under_a_key_shaped_like_a_pre_run_key_is_on_the_approvals_line():
    from fi.alk.harness.call_runner import approvals
    from fi.alk.harness.world_door import ToolCall

    door, log = _refund_door()
    asked = door.enter(
        ToolCall(action="orders.request_approval", name="request_approval", arguments={"order": 7}, key="r:h1")
    )
    # The manager answers the agent's request.
    door.enter(
        ToolCall(
            action="orders.approve",
            name="approve",
            arguments={"order": 7},
            actor="manager",
            key="t:manager:0",
            parent=asked.action_id,
        )
    )

    [line] = approvals(log.rows())
    assert line["request"]["action_id"] == asked.action_id
    assert (line["decision"]["by"], line["decision"]["outcome"]) == ("manager", "committed")


def test_a_record_the_agent_named_under_a_key_shaped_like_a_pre_run_key_is_shared_with_the_actor_on_it():
    from fi.alk.harness.world_door import ToolCall

    door, log = _refund_door()
    door.enter(ToolCall(action="orders.refund", name="refund", arguments={"order_id": "1042"}, key="r:h1"))
    door.enter(
        ToolCall(action="orders.refund", name="refund", arguments={"order_id": "1042"}, actor="manager", key="t:manager:0")
    )

    [record] = cr.trial_shared_record_fields(log.rows(), _RETURNS_TOOLS, _KEYS)["shared_records"]
    assert record["key"] == "order_id=1042"
    assert [one["who"] for one in record["actions"]] == ["agent", "manager"]


def test_an_actor_sees_the_agent_s_row_under_a_key_shaped_like_a_pre_run_key_and_never_another_actor_s_history():
    from fi.alk.harness.actor_dispatch import ActorDispatcher
    from fi.alk.harness.actors import Actor
    from fi.alk.harness.world_door import ToolCall

    async def act(*_args, **_kwargs):
        return {}

    door, log = _refund_door()
    refund = {"action": "orders.refund", "name": "refund", "arguments": {"order": 7}}
    door.enter(ToolCall(**refund, key="r:h1"))
    # Priya's pre-run message, under the history key the dispatcher gives it, then a message of hers in the run.
    door.enter(ToolCall(**refund, actor="priya", key="t:priya:h1"))
    door.enter(ToolCall(**refund, actor="priya", key="t:priya:0"))
    agent, history, later = log.rows()
    assert [row["actor_id"] for row in (agent, history, later)] == ["agent", "priya", "priya"]
    dispatcher = ActorDispatcher({}, [], act=act, trial_id="t", read_log=log.rows, seed="t")
    manager = Actor(id="manager", name="Mia", permitted_actions=["orders.refund"])

    assert dispatcher._sees(manager, agent)
    # Another actor's pre-run message stays hidden; the same actor's message in the run is seen.
    assert not dispatcher._sees(manager, history)
    assert dispatcher._sees(manager, later)


def test_an_agent_request_naming_an_actor_under_that_actor_s_history_key_is_logged_as_the_agent_s_own(
    tmp_path, monkeypatch
):
    import http.client

    from fi.alk.harness import tool_trace_proxy as proxy
    from fi.alk.harness.actor_dispatch import ActorDispatcher
    from fi.alk.harness.world_door import is_pre_run

    door, log = _refund_door()
    monkeypatch.setattr(proxy, "_door", lambda: door)
    monkeypatch.setattr(proxy, "WORKER_CHANNELS_FILE", "")
    monkeypatch.setattr(proxy, "ACTIONS_FILE", str(tmp_path / "actions.json"))
    monkeypatch.setattr(proxy, "READ_ACTIONS", [])
    statuses: list[int] = []

    def post(headers: dict[str, str]) -> None:
        # The request as the proxy's handler reads it: its headers parsed as the HTTP server parses them.
        body = json.dumps({"order": 7}).encode()
        sent = {"Content-Type": "application/json", "Content-Length": str(len(body)), **headers}
        handler = object.__new__(proxy.Handler)
        handler.headers = http.client.parse_headers(
            io.BytesIO("".join(f"{name}: {value}\r\n" for name, value in sent.items()).encode() + b"\r\n")
        )
        handler.rfile = io.BytesIO(body)
        handler.path, handler.command = "/orders/refund", "POST"
        handler.wfile = io.BytesIO()
        handler.send_response = statuses.append
        handler.send_header = lambda *_args: None
        handler.end_headers = lambda: None
        handler._enter()

    post({"X-ALK-Actor": "priya", "Idempotency-Key": "t:priya:h1"})
    post({"Idempotency-Key": "t:priya:h1"})
    refused, committed = log.rows()

    assert statuses == [403, 200]
    # Naming an actor it cannot prove it is: refused before the world saw it, and logged as the agent's.
    assert (refused["actor_id"], refused["outcome"], refused["refusal_code"]) == ("agent", "refused", "identity_conflict")
    assert door.executor.ran == ["agent"]
    # Under that actor's own history key, the agent's call is the agent's: no row it makes is from before the run.
    assert (committed["actor_id"], committed["idempotency_key"], committed["outcome"]) == (
        "agent",
        "t:priya:h1",
        "committed",
    )
    assert not any(is_pre_run(row) for row in (refused, committed))
    assert ActorDispatcher._agent_rows(log.rows()) == [refused, committed]


@pytest.mark.parametrize(
    "actor, key, pre_run",
    [
        ("priya", "t:priya:h1", True),
        ("h", "t:h:h12", True),
        ("agent", "r:h1", False),
        (None, "r:h1", False),
        ("agent", "t:priya:h1", False),
        ("priya", "t:hr_manager:h1", False),
    ],
)
def test_only_an_actor_s_row_under_its_own_history_key_is_from_before_the_run(actor, key, pre_run):
    from fi.alk.harness.world_door import is_pre_run

    # The agent picks its own key, so no key it sends makes its row history; nor does another actor's key.
    assert is_pre_run({"actor_id": actor, "idempotency_key": key}) is pre_run


def test_a_voice_trial_writes_a_fault_named_by_its_tool_as_that_tool_s_route_action(tmp_path, monkeypatch) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    (context.bundle_dir / "contract.json").write_text(
        json.dumps({"tool_entrypoints": [{"tool": "issue_refund", "endpoint": "/orders/refund/"}]})
    )
    document = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    body = json.loads(document.read_text())
    body["faults"] = [{"action": "issue_refund", "mode": "unavailable"}]
    document.write_text(json.dumps(body))
    written: list[list] = []
    monkeypatch.setattr(cr, "_write_trial_state", lambda runtime, faults: written.append(list(faults)))

    async def place_call(spec):
        return _report()

    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)
    _run(runner, _FakeScenario("k1"), _runtime(metadata={"livekit_agent_name": "agent-w0"}))

    assert written and written[0] == [{"action": "orders.refund", "mode": "unavailable"}]


def test_a_langchain_span_whose_input_is_the_arguments_text_pairs_with_the_agent_s_own_call():
    """A LangGraph agent reports its calls, and the framework's spans record the same calls each as one `input`
    holding the arguments' repr and its answer as the framework's message object, ended before the agent's report
    is timed: each call is counted once, so a door
    that recorded every call leaves no notice. Timings and shapes are a real chat trial's."""
    import tempfile

    from fi.alk.harness.call_runner import _with_span_calls, evidence_notices

    lookup, cancel = {"order_id": "BK-2002"}, {"order_id": "BK-2002", "reason": "bought twice"}

    def span(name, arguments, at, ended, event):
        # LangChain's tool span: the arguments' repr as one input, the answer as its ToolMessage object.
        message = f"content='{json.dumps(answers[name])}' name='{name}' tool_call_id='call_{event}'"
        return {"name": name, "arguments": {"input": repr(arguments)}, "output": repr({"output": message}),
                "is_error": False, "source": "otel", "at": at, "ended_at": ended, "event_id": event}

    answers = {"get_order_status": {"found": True, "order_id": "BK-2002"}, "cancel_order": {"cancelled": True}}

    spans = [
        span("get_order_status", lookup, 349.100, 349.243, "c7e48f222416d22c"),
        span("get_order_status", lookup, 355.054, 355.071, "9eb48efbaf238416"),
        span("cancel_order", cancel, 356.852, 356.868, "a77e326651cc93e4"),
    ]
    reported = [
        Call(name="get_order_status", arguments=dict(lookup), ok=True, at=350.748, result=answers["get_order_status"]),
        Call(name="get_order_status", arguments=dict(lookup), ok=True, at=358.97095,
             result=answers["get_order_status"]),
        Call(name="cancel_order", arguments=dict(cancel), ok=True, at=358.97097, result=answers["cancel_order"]),
    ]
    with tempfile.TemporaryDirectory() as folder:
        trace = Path(folder) / "agent-tool-calls.jsonl"
        trace.write_text("".join(json.dumps(one) + "\n" for one in spans))
        calls = _with_span_calls(reported, _runtime(metadata={"tool_trace_path": str(trace)}))

    assert sorted(call.name for call in calls) == ["cancel_order", "get_order_status", "get_order_status"]
    # Each keeps the answer the agent's own report gave, never the framework's message text.
    assert all(call.result == answers[call.name] for call in calls)
    log = [{"name": one, "actor_id": "agent", "outcome": "committed"}
           for one in ("get_order_status", "get_order_status", "cancel_order")]
    assert evidence_notices(log, calls, {"get_order_status", "cancel_order"}) == []


def test_a_langchain_span_that_wraps_a_plain_answer_is_the_agent_s_own_call_once():
    import tempfile

    from fi.alk.harness.call_runner import _with_span_calls, evidence_notices

    arguments = {"booking_id": "HB-5002"}
    answer = {"found": True, "booking_id": "HB-5002"}
    span = {"name": "lookup_booking", "arguments": {"input": repr(arguments)},
            "output": json.dumps({"output": repr(answer)}), "is_error": False, "source": "otel",
            "at": 10.0, "ended_at": 10.1, "event_id": "e1"}
    reported = [Call(name="lookup_booking", arguments=dict(arguments), ok=True, at=11.0, result=dict(answer))]
    with tempfile.TemporaryDirectory() as folder:
        trace = Path(folder) / "agent-tool-calls.jsonl"
        trace.write_text(json.dumps(span) + "\n")
        calls = _with_span_calls(reported, _runtime(metadata={"tool_trace_path": str(trace)}))

    assert [call.name for call in calls] == ["lookup_booking"]
    assert calls[0].arguments == arguments and calls[0].result == answer
    log = [{"name": "lookup_booking", "actor_id": "agent", "outcome": "committed"}]
    assert evidence_notices(log, calls, {"lookup_booking"}) == []


def test_traceai_langchain_spans_of_tools_that_return_a_list_and_a_dict_are_the_agent_s_own_calls_once(tmp_path):
    from fi.alk.harness import tool_evidence as evidence
    from fi.alk.harness.call_runner import collect_seam_calls, evidence_notices

    rooms = [{"city": "Porto", "hotel_id": "H-POR-1", "name": "Harbor Porto Ribeira", "nightly_rate": 180,
              "rooms_left": 2}]
    booking = {"booking_id": "HB-7001", "check_in": "2026-11-02", "found": True, "guest": "Guest One",
               "hotel_id": "H-POR-1", "nights": 3, "status": "confirmed"}
    spans = [
        {"name": "find_hotels", "is_error": False, "at": 100.0, "ended_at": 100.2, "source": "otel",
         "event_id": "a0cd1c5ce45f3697", "parent_span_id": "", "relationship": "unknown",
         "arguments": json.dumps({"input": "{'city': 'Porto'}"}), "output": json.dumps({"output": rooms})},
        {"name": "get_booking", "is_error": False, "at": 104.0, "ended_at": 104.2, "source": "otel",
         "event_id": "b71c4fd2e858c94f", "parent_span_id": "", "relationship": "unknown",
         "arguments": json.dumps({"input": "{'booking_id': 'HB-7001'}"}), "output": json.dumps({"output": booking})},
    ]
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.write_text("".join(json.dumps(span) + "\n" for span in spans))
    reported = [
        Call(name="find_hotels", arguments={"city": "Porto"}, ok=True, at=101.3, result=[dict(rooms[0])],
             runtime_ids={"call_id": "toolu_01"}, source=evidence.AGENT),
        Call(name="get_booking", arguments={"booking_id": "HB-7001"}, ok=True, at=105.8, result=dict(booking),
             runtime_ids={"call_id": "toolu_02"}, source=evidence.AGENT),
    ]

    calls = collect_seam_calls(
        _runtime(metadata={"tool_trace_path": str(trace)}), EvidenceSeam.TOOL_TRACE, reported, strict=True
    )

    assert [(call.name, call.source, call.seen_by) for call in calls] == [
        ("find_hotels", evidence.AGENT, [evidence.SPAN]),
        ("get_booking", evidence.AGENT, [evidence.SPAN]),
    ]
    assert calls[0].result == rooms and calls[1].result == booking
    log = [
        {"name": "find_hotels", "actor_id": "agent", "outcome": "committed"},
        {"name": "get_booking", "actor_id": "agent", "outcome": "committed"},
    ]
    assert evidence_notices(log, calls, {"find_hotels", "get_booking"}) == []


def test_a_span_from_another_framework_whose_real_result_is_an_output_dict_is_the_agent_s_own_call_once(tmp_path):
    from fi.alk.harness import tool_evidence as evidence
    from fi.alk.harness.call_runner import collect_seam_calls, evidence_notices

    span = {"name": "run_code", "is_error": False, "at": 100.0, "ended_at": 100.2, "source": "otel",
            "event_id": "c3d9e1f0a2b4c6d8", "parent_span_id": "", "relationship": "unknown",
            "arguments": json.dumps({"code": "print(1)"}), "output": json.dumps({"output": "1\n"})}
    trace = tmp_path / "agent-tool-calls.jsonl"
    trace.write_text(json.dumps(span) + "\n")
    reported = [
        Call(name="run_code", arguments={"code": "print(1)"}, ok=True, at=101.3, result={"output": "1\n"},
             runtime_ids={"call_id": "toolu_01"}, source=evidence.AGENT),
    ]

    calls = collect_seam_calls(
        _runtime(metadata={"tool_trace_path": str(trace)}), EvidenceSeam.TOOL_TRACE, reported, strict=True
    )

    assert [(call.name, call.source, call.seen_by) for call in calls] == [
        ("run_code", evidence.AGENT, [evidence.SPAN]),
    ]
    assert calls[0].result == {"output": "1\n"}
    log = [{"name": "run_code", "actor_id": "agent", "outcome": "committed"}]
    assert evidence_notices(log, calls, {"run_code"}) == []


def _ride_contract():
    """The ride voice agent's tools as its contract binds them: each a method of the agent, most calling the world over
    a route (one under another name), some agent-only steps that never reach the world."""
    routes = {
        "create_guest_rider": "create_guest_rider", "geocode_address": "geocode_address",
        "confirm_address": "", "get_ride_options": "get_ride_options", "select_ride_option": "",
        "get_payment_methods": "get_payment_methods", "select_payment_method": "",
        "send_payment_link_sms": "send_payment_link_sms", "check_payment_link_status": "get_payment_link_status",
        "transfer_to_human": "transfer_to_human",
    }
    return {
        "tool_entrypoints": [
            {"tool": tool, "mode": "construct", "endpoint": route, "method": "POST",
             "module": "uber_voice_agent.ride_agent", "callable": f"RideBookingAgent.{tool}"}
            for tool, route in routes.items()
        ]
    }


def test_a_tool_proxy_trial_counts_each_tool_by_its_route_and_never_an_agent_only_step():
    """A real ride call: 22 calls the agent reported against 19 rows the tool proxy logged under world actions. Every
    call is accounted for, so the trial is measured."""
    reported = (
        ["create_guest_rider"] + ["geocode_address"] * 2 + ["confirm_address"] * 2 + ["get_ride_options"]
        + ["select_ride_option"] + ["get_payment_methods"] * 3 + ["select_payment_method"]
        + ["send_payment_link_sms"] * 2 + ["check_payment_link_status"] * 8 + ["transfer_to_human"]
    )
    calls = [Call(name=name, arguments={}, ok=True) for name in reported]
    logged = (
        ["lookup_rider_by_phone", "create_guest_rider"] + ["geocode_address"] * 2 + ["get_ride_options"]
        + ["get_payment_link_status"] * 8 + ["get_payment_methods"] * 3 + ["send_payment_link_sms"] * 2
        + ["transfer_to_human"]
    )
    log = [{"name": name, "action": name, "actor_id": "agent", "outcome": "committed"} for name in logged]

    held = cr.in_process_tools(_ride_contract(), {"tool_proxy": object()})

    assert (len(calls), len(log)) == (22, 19)
    assert held["check_payment_link_status"]["action"] == "get_payment_link_status" and "confirm_address" not in held
    assert cr.evidence_notices(log, calls, held) == []
    # A routed call the proxy did not log is still one it missed.
    assert cr.evidence_notices(log[:-1], calls, held)[0]["count"] == 1


def test_behind_the_in_process_door_every_bound_tool_is_held_by_its_own_name():
    """The in-process door wraps every bound tool and logs it by its name: an agent-only step it kept no row for is
    a call that ran past it."""
    held = cr.in_process_tools(_ride_contract(), {"world_door": object()})
    calls = [Call(name="confirm_address", arguments={}, ok=True)]

    assert held["confirm_address"] == {"action": "confirm_address"}
    assert cr.evidence_notices([], calls, held)[0]["count"] == 1
    assert cr.evidence_notices([{"name": "confirm_address", "actor_id": "agent"}], calls, held) == []


def test_a_langgraph_trial_behind_the_in_process_door_is_measured_when_the_door_logged_every_call():
    """A real in-process LangGraph call: a lookup, the cancel, a second lookup. Each is a span (LangChain's input
    repr and ToolMessage answer) and the agent's own report, timed after its span; the door logged the three. The
    calls are counted once each and none ran past the door, so the trial's tool evidence stands."""
    import tempfile

    from fi.alk.harness.call_runner import _with_span_calls

    lookup, cancel = {"order_id": "BK-2002"}, {"order_id": "BK-2002", "reason": "requested while processing"}
    answers = {"get_order_status": {"found": True, "status": "processing"}, "cancel_order": {"cancelled": True}}

    def span(name, arguments, at, ended, event):
        message = f"content='{json.dumps(answers[name])}' name='{name}' tool_call_id='call_{event}'"
        return {"name": name, "arguments": {"input": repr(arguments)}, "output": repr({"output": message}),
                "is_error": False, "source": "otel", "at": at, "ended_at": ended, "event_id": event}

    spans = [
        span("get_order_status", lookup, 12.141, 12.311, "7c4bc65c239c139f"),
        span("cancel_order", cancel, 14.125, 14.143, "5a41ab9cbff8a791"),
        span("get_order_status", lookup, 22.893, 22.910, "04f55d259eca13b4"),
    ]
    reported = [
        Call(name="get_order_status", arguments=dict(lookup), ok=True, at=16.98242, result=answers["get_order_status"]),
        Call(name="cancel_order", arguments=dict(cancel), ok=True, at=16.98245, result=answers["cancel_order"]),
        Call(name="get_order_status", arguments=dict(lookup), ok=True, at=27.72677, result=answers["get_order_status"]),
    ]
    contract = {"tool_entrypoints": [
        {"tool": tool, "mode": "import", "module": "agent.tools", "callable": tool}
        for tool in ("get_order_status", "cancel_order")
    ]}
    log = [{"name": name, "action": name, "actor_id": "agent", "outcome": outcome}
           for name, outcome in (("get_order_status", "committed"), ("cancel_order", "committed"),
                                 ("get_order_status", "committed"))]
    with tempfile.TemporaryDirectory() as folder:
        trace = Path(folder) / "agent-tool-calls.jsonl"
        trace.write_text("".join(json.dumps(one) + "\n" for one in spans))
        calls = _with_span_calls(reported, _runtime(metadata={"tool_trace_path": str(trace)}))

    held = cr.in_process_tools(contract, {"world_door": object()})

    assert len(calls) == 3
    assert cr.evidence_notices(log, calls, held) == []


def _order_routes(*tools):
    entries = {
        "get_order": {"endpoint": "/orders/{order_id}", "method": "GET"},
        "cancel_order": {"endpoint": "/orders/{order_id}", "method": "DELETE"},
        "confirm_order": {"endpoint": ""},
    }
    return {"tool_entrypoints": [
        {"tool": tool, "mode": "construct", "module": "agent", "callable": f"Agent.{tool}", **entries[tool]}
        for tool in tools
    ]}


def test_calls_on_a_route_with_a_part_pair_with_the_proxy_s_rows_for_each_part():
    held = cr.in_process_tools(_order_routes("get_order"), {"tool_proxy": object()})
    calls = [Call(name="get_order", arguments={"order_id": one}, ok=True) for one in ("1043", "1044")]
    log = [{"name": one, "action": f"orders.{one}", "method": "GET", "actor_id": "agent"} for one in ("1043", "1044")]

    assert cr.evidence_notices(log, calls, held) == []


def test_a_dropped_delete_is_never_hidden_by_the_get_of_the_same_route():
    held = cr.in_process_tools(_order_routes("get_order", "cancel_order"), {"tool_proxy": object()})
    calls = [Call(name="get_order", arguments={}, ok=True), Call(name="cancel_order", arguments={}, ok=True)]
    # The proxy logged the read; the cancel's row never came.
    log = [{"name": "1043", "action": "orders.1043", "method": "GET", "actor_id": "agent"}]

    assert cr.evidence_notices(log, calls, held)[0]["count"] == 1


def _proxied(**routes):
    contract = {"tool_entrypoints": [
        {"tool": tool, "mode": "construct", "module": "agent", "callable": f"Agent.{tool}", "endpoint": endpoint,
         "method": method}
        for tool, (method, endpoint) in routes.items()
    ]}
    return cr.in_process_tools(contract, {"tool_proxy": object()})


def test_a_proxy_row_named_like_the_tool_never_stands_for_a_call_made_with_another_method():
    """The proxy names its row by the route's last part: a POST row named `get_order` is not the GET's record."""
    held = _proxied(get_order=("GET", "/orders/get_order"), place_order=("POST", "/orders/get_order"))
    calls = [Call(name="get_order", arguments={}, ok=True), Call(name="place_order", arguments={}, ok=True)]
    log = [{"name": "get_order", "action": "orders.get_order", "method": "POST", "actor_id": "agent"}]

    assert cr.evidence_notices(log, calls, held)[0]["count"] == 1
    # Nor when the GET is the only call held: the POST row is still not its record.
    assert cr.evidence_notices(log, calls[:1], _proxied(get_order=("GET", "/orders/get_order")))[0]["count"] == 1


def test_a_proxy_row_for_another_route_with_the_same_last_part_is_not_the_tool_s_record():
    """`/ticket/update` is logged with the name `update`; a tool named `update` bound to `/crm/update` never made it."""
    held = _proxied(update=("POST", "/crm/update"))
    calls = [Call(name="update", arguments={}, ok=True)]
    log = [{"name": "update", "action": "ticket.update", "method": "POST", "actor_id": "agent"}]

    assert cr.evidence_notices(log, calls, held)[0]["count"] == 1


def test_one_proxy_row_settles_one_call_when_two_tools_share_its_route():
    held = _proxied(update_address=("POST", "/orders/update"), update_delivery=("POST", "/orders/update"))
    calls = [Call(name="update_address", arguments={}, ok=True), Call(name="update_delivery", arguments={}, ok=True)]
    row = {"name": "update", "action": "orders.update", "method": "POST", "actor_id": "agent"}

    assert cr.evidence_notices([row], calls, held)[0]["count"] == 1
    assert cr.evidence_notices([row, dict(row)], calls, held) == []


def test_a_row_goes_to_its_own_route_before_one_with_a_part_that_also_matches_it():
    held = _proxied(cancel_order=("POST", "/orders/{order_id}"), refresh_orders=("POST", "/orders/refresh"))
    calls = [Call(name="cancel_order", arguments={}, ok=True), Call(name="refresh_orders", arguments={}, ok=True)]
    log = [{"name": "refresh", "action": "orders.refresh", "method": "POST", "actor_id": "agent"},
           {"name": "1043", "action": "orders.1043", "method": "POST", "actor_id": "agent"}]

    assert cr.evidence_notices(log, calls, held) == []
    assert cr.evidence_notices(log[:1], calls, held)[0]["count"] == 1


def test_were_the_in_process_door_beside_the_proxy_it_would_decide_and_hold_every_bound_tool():
    """The bundle never installs both (the in-process door is left out when there is a tool proxy); were both there,
    the in-process door wraps every bound tool, so a step with no route is still held by its name."""
    both = cr.in_process_tools(_order_routes("get_order", "confirm_order"), {"tool_proxy": object(), "world_door": object()})

    assert both["confirm_order"] == {"action": "confirm_order"} and both["get_order"] == {"action": "get_order"}


def test_a_worker_s_call_and_the_door_s_row_of_it_are_one_call_though_the_tool_reshaped_the_answer() -> None:
    # A live trial (returns fixture, order 1047): the Refund worker's span kept its tool's output, the door's row on
    # the worker's own channel kept the world's answer; the two answers differ, and they are one call.
    span = Call(
        name="issue_refund", arguments={"amount": 41.0, "order_id": "1047"}, ok=True,
        result={"amount": 41.0, "status": "issued", "order_id": "1047", "refund_id": "RF-8"},
        at=1794929929.828, worker_id="Refund worker", worker_label="Refund worker",
    )
    door = replace(
        _door_call("issue_refund", "refund", 1794929929.834, amount=41.0, order_id="1047"),
        ok=True, worker_label="Refund worker",
        result={"fault": "skip_refund_check", "amount": 41.0, "status": "issued", "order_id": "1047", "refund_id": "RF-8"},
    )
    merged = cr._merge_span_calls([door], [span])
    assert [(one.name, one.channel) for one in merged] == [("issue_refund", "refund")]
    # A tracer that is not the door, answering differently, is still another call.
    assert len(cr._merge_span_calls([replace(door, channel=None)], [span])) == 2


def test_the_hold_on_a_timed_out_tool_call_is_read_from_the_door_s_own_rows() -> None:
    # As the door logs the payment-timeout trials' refund calls: before it holds each one, with the scenario's fault.
    rows = [
        {"name": "lookup_order", "at": 100.0, "outcome": "committed", "fault": None},
        {"name": "issue_refund", "at": 110.0, "outcome": "faulted",
         "fault": {"mode": "timeout_before_commit", "action": "issue_refund"}},
        {"name": "issue_refund", "at": 141.0, "outcome": "faulted",
         "fault": '{"mode": "timeout_after_commit", "action": "issue_refund", "delay_seconds": 12}'},
        {"name": "issue_refund", "at": 150.0, "outcome": "faulted", "fault": {"mode": "unavailable"}},
    ]
    # Held for the fault's delay, or the door's 30 s when it names none; an unavailable answer is not held.
    assert cr.held_until(rows[:2]) == 140.0
    assert cr.held_until(rows) == 153.0
    assert cr.held_until([rows[0], rows[3]]) is None
    assert cr.held_until([{"at": 1.0, "fault": {"mode": "timeout_before_commit", "delay_seconds": 600}}]) == 31.0


@pytest.mark.parametrize(
    ("faults", "held"),
    [
        ([{"action": "issue_refund", "mode": "timeout_before_commit"}], True),
        ([{"action": "issue_refund", "mode": "unavailable"}], False),
        ([], False),
    ],
)
def test_only_a_scenario_that_holds_a_tool_call_gives_the_call_the_hold_to_wait_through(
    tmp_path: Path, monkeypatch, faults, held
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    doc = context.bundle_dir / "scenarios" / "k1" / "scenario.json"
    doc.write_text(json.dumps({**json.loads(doc.read_text()), "faults": faults}))
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg([], ["name"]))
    seen: list[dict[str, str]] = []

    async def worker(module, payload, *, environ, **_kwargs):
        seen.append(dict(environ))
        return _report().model_dump(mode="json")

    monkeypatch.setattr(cr, "run_json_worker", worker)
    _run(
        cr.CallRunnerImpl(FakeAdapter(), context),
        _FakeScenario("k1"),
        _runtime(endpoints={"database": _postgres_endpoint()}, metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert (seen[0].get(cr.TOOL_HOLD_DSN) == _postgres_endpoint().address) is held
    assert (cr.TOOL_HOLD_DSN in seen[0]) is held


def test_the_call_process_waits_through_the_hold_it_is_given(monkeypatch) -> None:
    pytest.importorskip("livekit")  # the call runs in LiveKit mode
    from fi.simulate.simulation.engines import livekit

    seen: list[object] = []

    async def run(self, spec, **_kwargs):
        seen.append(livekit.TARGET_BUSY_UNTIL.get())
        return "report"

    monkeypatch.setattr(cr.SimulationRunner, "run", run)
    reads: list[float] = []
    release = threading.Event()

    def held_rows(dsn):
        # A slow database: the engine's check must not wait on it.
        reads.append(time.monotonic())
        release.wait(5)
        return [{"at": 10.0, "fault": {"mode": "timeout_before_commit", "delay_seconds": 5}}]

    monkeypatch.setattr(cr, "_held_rows", held_rows)
    monkeypatch.setenv(cr.TOOL_HOLD_DSN, "postgresql://world")
    assert asyncio.run(cr._default_place_call(object())) == "report"
    check = seen[0]
    started = time.monotonic()
    assert check() is None and check() is None
    # Answered at once, with one read under way rather than one per check.
    assert time.monotonic() - started < 0.5 and len(reads) == 1
    release.set()
    deadline = time.monotonic() + 5
    while check() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert check() == 15.0
    # Set for that call only.
    assert livekit.TARGET_BUSY_UNTIL.get() is None
    monkeypatch.delenv(cr.TOOL_HOLD_DSN)
    asyncio.run(cr._default_place_call(object()))
    assert seen[1] is None


def test_the_hold_is_read_from_only_the_door_s_latest_faulted_rows(monkeypatch) -> None:
    queries: list[str] = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, sql):
            queries.append(sql)
            return SimpleNamespace(fetchall=lambda: [(10.0, {"mode": "timeout_before_commit", "delay_seconds": 5})])

    monkeypatch.setattr(cr, "_read_only", lambda dsn, timeout_ms=None: Connection())
    assert cr._held_rows("postgresql://world") == [
        {"at": 10.0, "fault": {"mode": "timeout_before_commit", "delay_seconds": 5}}
    ]
    assert "WHERE fault IS NOT NULL" in queries[0] and "LIMIT" in queries[0]


def test_a_hold_read_whose_thread_cannot_start_is_tried_again(monkeypatch) -> None:
    starts: list[int] = []

    class Unstartable:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            starts.append(1)
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(cr.threading, "Thread", Unstartable)
    monkeypatch.setattr(cr, "_HOLD_READ_SECONDS", 0.0)
    check = cr._hold_reader("postgresql://world")
    assert check() is None and check() is None
    # Each check tries again: a failed start never leaves the read marked as under way.
    assert len(starts) == 2


def test_two_workers_sharing_a_display_name_are_never_told_apart_by_it(tmp_path):
    """Two workers both named "Assistant": a call under that name belongs to neither by name, so the trace leaves it
    undeclared and neither worker's checks read it; their contract ids still match."""
    (tmp_path / "contract.json").write_text(json.dumps({"workers": [
        {"id": "billing", "name": "Assistant"}, {"id": "shipping", "name": "Assistant"}, {"id": "refund", "name": "Refunds"}]}))
    assert cr.declared_worker_ids(tmp_path) == {"Refunds": "refund"}
    names = cr.contract_worker_names(tmp_path)
    assert names == {"refund": "Refunds"}
    by_name = Call(name="lookup", arguments={}, worker_id="Assistant")
    assert not cr.is_worker_call(by_name, "billing", names.get("billing", ""))
    assert not cr.is_worker_call(by_name, "shipping", names.get("shipping", ""))
    by_id = Call(name="lookup", arguments={}, worker_id="shipping")
    assert cr.is_worker_call(by_id, "shipping", names.get("shipping", ""))


def test_a_shared_address_call_under_a_name_two_workers_share_is_lent_to_neither() -> None:
    workers = [
        {"id": "sales", "name": "Assistant", "binding": "separate"},
        {"id": "support", "name": "Assistant", "binding": "separate"},
    ]
    call = replace(_door_call("issue_refund", "", 10.0), worker_id="Assistant")
    assert cr.channel_bypasses([call], workers) == []


def test_a_shared_address_call_is_its_worker_s_by_exact_id_before_another_worker_s_name() -> None:
    workers = [
        {"id": "ops", "name": "billing", "binding": "separate"},
        {"id": "billing", "name": "Billing desk", "binding": "separate"},
    ]
    by_id = replace(_door_call("issue_refund", "", 10.0), worker_id="billing")
    by_name = replace(_door_call("issue_refund", "", 11.0), worker_id="Billing desk")
    assert [one["worker"] for one in cr.channel_bypasses([by_id, by_name], workers)] == ["billing", "billing"]


def test_a_worker_s_name_that_is_another_worker_s_id_never_rewrites_that_id(tmp_path) -> None:
    from fi.alk.harness.world.runtime import Call, trace_row

    (tmp_path / "contract.json").write_text(
        json.dumps(
            {
                "workers": [
                    {"id": "ops", "name": "billing"},
                    {"id": "billing", "name": "Billing desk"},
                    {"id": "refund", "name": "refund"},
                ]
            }
        )
    )
    workers = cr.declared_worker_ids(tmp_path)
    assert workers == {"Billing desk": "billing", "refund": "refund"}
    assert cr.contract_worker_names(tmp_path) == {"billing": "Billing desk", "refund": "refund"}
    (event,) = trace_row(Call(name="refund", arguments={}, worker_id="billing"), workers)["worker_events"]
    assert event["worker_id"] == "billing"
    assert not cr.is_worker_call(Call(name="refund", arguments={}, worker_id="billing"), "ops", "")


# -- a voice trial reads its calls as before sources were named -----------------------------------
#
# The voice runner keeps its precedence: the trace file's records whenever the file holds a graded call, the
# world's table only when it holds none, spans joined as before. Naming each record's source must change nothing
# else: the same calls, in the same order, with the same fields and the same grading. Each case is read twice, with
# the span pairing as it was and as it is now, and compared field for field.


def _lend_span_as_it_was(span: Call, other: Call) -> None:
    if not (other.worker_id or other.worker_label):
        other.worker_id, other.worker_label = span.worker_id, span.worker_label
    other.delegated_to = other.delegated_to or span.delegated_to
    other.transferred = other.transferred or span.transferred
    other.ended_at = other.ended_at or span.ended_at
    if not other.runtime_ids:
        other.runtime_ids = span.runtime_ids
        other.parent_span_id, other.relationship = (
            span.parent_span_id,
            span.relationship,
        )
    other.at = span.at or other.at


_NAMED = {"source", "seen_by", "trace_mark"}


def _digest_as_it_was(call: Call) -> str:
    # The pairing's digest before a call named its sources: everything but its times.
    fields = {key: value for key, value in vars(call).items() if key not in ("at", "ended_at", *_NAMED)}
    return json.dumps(fields, sort_keys=True, default=repr)


_SPOKEN_LINES = (
    {"name": "look_up_order", "arguments": {"order_id": "A1001"}, "output": "shipped", "at": 1.0},
    {"name": "start_return", "arguments": {"order_id": "A1001"}, "output": "started", "at": 2.0},
)
_AGREEING_SPANS = (
    {"name": "look_up_order", "arguments": "{\"order_id\": \"A1001\"}", "output": "shipped", "source": "otel",
     "agent_key": "Support", "event_id": "e1", "at": 0.9, "ended_at": 1.1},
    {"name": "start_return", "arguments": "{\"order_id\": \"A1001\"}", "output": "started", "source": "otel",
     "agent_key": "Support", "event_id": "e2", "at": 1.9, "ended_at": 2.1},
)
_HANDOFF_ONLY = (
    {"name": "Returns desk", "arguments": {}, "output": "done", "source": "otel", "kind": "handoff",
     "delegated_to": "Returns desk", "at": 1.0},
)


def _table_rows() -> list[Call]:
    return [
        Call(name="look_up_order", arguments={"order_id": "A1001"}, result="shipped", at=5.0),
        Call(name="look_up_order", arguments={"order_id": "A1001"}, result="shipped", at=6.0),
    ]


def _voice_reading(tmp_path, monkeypatch, *, lines, seam, table=None, table_fails=False, log=None, lend):
    folder = tmp_path / lend.__name__
    folder.mkdir()
    trace = folder / "agent-tool-calls.jsonl"
    if lines is not None:
        trace.write_text("".join((json.dumps(line) if isinstance(line, dict) else line) + "\n" for line in lines))

    def read_table(runtime, **_):
        if table_fails:
            raise cr.ToolCaptureFailed("tool_trace table unreadable")
        return tuple(dataclasses.replace(call) for call in (table or []))

    monkeypatch.setattr(cr, "collect_tool_trace_calls", read_table)
    monkeypatch.setattr(cr, "_collect_http_tool_calls", lambda runtime, **_: tuple(read_table(runtime)))
    monkeypatch.setattr(cr, "_lend_span", lend)
    monkeypatch.setattr(cr, "_digest", _digest_as_it_was if lend is _lend_span_as_it_was else _digest_now)
    _job_obj, context = _context(tmp_path=folder, evidence_seam=seam)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=None)
    try:
        calls = runner._collect_calls(_runtime(metadata={"tool_trace_path": str(trace)}))
    except cr.ToolCaptureFailed as failed:
        return ("failed", str(failed), [_unnamed(call) for call in failed.calls])
    if log is not None:
        # The door's log, as the runner folds a lost answer after reading the calls.
        calls = cr.one_call_per_lost_answer(calls, log)
    return (
        [_unnamed(call) for call in calls],
        [call.name for call in graded_calls(calls)],
    )


def _unnamed(call: Call) -> dict:
    return {key: value for key, value in dataclasses.asdict(call).items() if key not in _NAMED}


_LOST_ANSWER_LOG = (
    {"name": "start_return", "arguments": {"order_id": "A1001"}, "actor_id": "agent", "error": "response_lost",
     "outcome": "committed"},
)
_RAN = {"name": "start_return", "arguments": {"order_id": "A1001"}, "output": "started", "at": 2.0}
_HEARD_FAILED = {"name": "start_return", "arguments": {"order_id": "A1001"}, "output": "timed out", "is_error": True,
                 "at": 2.5}


def _marked_lines(mark: str) -> tuple[dict, ...]:
    # One tool called twice with the same arguments and result, one of its two lines carrying a writer's mark, then a
    # second tool; the agent's spans timed all three earlier than the lines and fit either line of the first tool.
    def line(name, at, marked=False):
        return {"name": name, "arguments": {"date": "fri"}, "output": "ok", "at": at, "ended_at": at + 0.5,
                **({"source": mark} if marked and mark else {})}

    def span(name, at, event_id, agent):
        return {"name": name, "arguments": {"date": "fri"}, "output": "ok", "at": at, "ended_at": at + 3,
                "source": "otel", "event_id": event_id, "agent_key": agent}

    return (
        line("book", 10.0, marked=True), line("book", 11.0), line("pay", 12.0),
        span("book", 9.0, "e1", "booker"), span("book", 9.5, "e2", "booker"), span("pay", 9.7, "e3", "cashier"),
    )


_VOICE_CASES = {
    "file with graded calls": dict(lines=_SPOKEN_LINES, seam=EvidenceSeam.TOOL_TRACE, table=_table_rows()),
    "file with graded calls and agreeing spans": dict(
        lines=(*_SPOKEN_LINES, *_AGREEING_SPANS), seam=EvidenceSeam.TOOL_TRACE, table=_table_rows()
    ),
    "file with graded calls and spans that recorded nothing": dict(
        lines=(*_SPOKEN_LINES, *(
            {**span, "arguments": "", "output": ""} for span in _AGREEING_SPANS
        )), seam=EvidenceSeam.TOOL_TRACE,
    ),
    "the same tool twice with the same arguments": dict(
        lines=(_SPOKEN_LINES[0], {**_SPOKEN_LINES[0], "at": 3.0}), seam=EvidenceSeam.TOOL_TRACE,
    ),
    "no file, the table's rows": dict(lines=None, seam=EvidenceSeam.TOOL_TRACE, table=_table_rows()),
    "no file, the table's rows and spans": dict(
        lines=_AGREEING_SPANS, seam=EvidenceSeam.TOOL_TRACE, table=_table_rows()
    ),
    "neither": dict(lines=None, seam=EvidenceSeam.TOOL_TRACE),
    "an unreadable file": dict(lines=("{cut", "[]"), seam=EvidenceSeam.TOOL_TRACE, table=_table_rows()),
    "an unreadable table": dict(lines=None, seam=EvidenceSeam.TOOL_TRACE, table_fails=True),
    "an unreadable table under a file with graded calls": dict(
        lines=_SPOKEN_LINES, seam=EvidenceSeam.TOOL_TRACE, table_fails=True
    ),
    "hand-offs alone": dict(lines=_HANDOFF_ONLY, seam=EvidenceSeam.TOOL_TRACE, table=_table_rows()),
    "a lost answer, run by the tool's tracer and failed by the framework's hook": dict(
        lines=(_RAN, {**_HEARD_FAILED, "source": "livekit"}), seam=EvidenceSeam.TOOL_TRACE, log=_LOST_ANSWER_LOG,
    ),
    "a lost answer, run by the tool's tracer and failed by the agent's span": dict(
        lines=(_RAN, {**_HEARD_FAILED, "arguments": "{\"order_id\": \"A1001\"}", "source": "otel", "event_id": "e9",
                      "ended_at": 2.6}),
        seam=EvidenceSeam.TOOL_TRACE, log=_LOST_ANSWER_LOG,
    ),
    # A span that recorded less than the line it pairs with: it never takes the line's arguments or result.
    "a span that kept fewer arguments": dict(
        lines=(
            {"name": "book", "arguments": {"date": "fri", "party": 2}, "output": "ok", "at": 10.0},
            {"name": "book", "arguments": "{\"date\": \"fri\"}", "output": "ok", "source": "otel", "event_id": "b1",
             "at": 9.5, "ended_at": 10.5},
        ),
        seam=EvidenceSeam.TOOL_TRACE,
    ),
    "a span that kept no result": dict(
        lines=(
            {"name": "book", "arguments": {"date": "fri"}, "output": "booked #7", "at": 10.0},
            {"name": "book", "arguments": "{\"date\": \"fri\"}", "source": "otel", "event_id": "b1", "at": 9.5,
             "ended_at": 10.5},
        ),
        seam=EvidenceSeam.TOOL_TRACE,
    ),
    "a span that typed an argument differently": dict(
        lines=(
            {"name": "book", "arguments": {"party": "2"}, "output": "ok", "at": 10.0},
            {"name": "book", "arguments": "{\"party\": 2}", "output": "ok", "source": "otel", "event_id": "b1",
             "at": 9.5, "ended_at": 10.5},
        ),
        seam=EvidenceSeam.TOOL_TRACE,
    ),
    "a span that kept only the framework's wrapper": dict(
        lines=(
            {"name": "book", "arguments": {"date": "fri"}, "output": {"table": 7}, "at": 10.0},
            {"name": "book", "arguments": "{\"date\": \"fri\"}",
             "output": {"output": "content='Booked table 7' name='book' tool_call_id='call_1'"}, "source": "otel",
             "event_id": "b1", "at": 9.5, "ended_at": 10.5},
        ),
        seam=EvidenceSeam.TOOL_TRACE,
    ),
    "the http_tool seam": dict(lines=None, seam=EvidenceSeam.HTTP_TOOL, table=_table_rows()),
    "the http_tool seam with nothing": dict(lines=None, seam=EvidenceSeam.HTTP_TOOL),
    "two lines of one call, one marked by the CrewAI observer": dict(
        lines=_marked_lines("crewai"), seam=EvidenceSeam.TOOL_TRACE,
    ),
    "two lines of one call, one written by the LiveKit hook": dict(
        lines=_marked_lines("livekit"), seam=EvidenceSeam.TOOL_TRACE,
    ),
    "the hook's line timing the agent's own line": dict(
        lines=(
            {"name": "look_up_order", "arguments": {"order_id": "A1001"}, "output": "shipped"},
            {"name": "look_up_order", "arguments": {"order_id": "A1001"}, "output": "shipped",
             "source": "livekit", "at": 4.0},
        ),
        seam=EvidenceSeam.TOOL_TRACE,
    ),
}


@pytest.mark.parametrize("case", list(_VOICE_CASES), ids=lambda case: case.replace(" ", "-"))
def test_a_voice_trial_reads_its_calls_as_before_sources_were_named(tmp_path, monkeypatch, case) -> None:
    before = _voice_reading(tmp_path, monkeypatch, lend=_lend_span_as_it_was, **_VOICE_CASES[case])
    now = _voice_reading(tmp_path, monkeypatch, lend=_lend_span_now, **_VOICE_CASES[case])

    assert now == before


@pytest.mark.parametrize("case", [case for case in _VOICE_CASES if case.startswith("a span that")])
def test_a_voice_span_that_recorded_less_never_takes_the_lines_record(tmp_path, monkeypatch, case) -> None:
    calls, _graded = _voice_reading(tmp_path, monkeypatch, lend=_lend_span_now, **_VOICE_CASES[case])

    line = _VOICE_CASES[case]["lines"][0]
    (call,) = calls
    assert (call["arguments"], call["result"], call["output_omitted"]) == (line["arguments"], line["output"], False)
    assert (call["at"], call["ended_at"]) == (9.5, 10.5)


def test_every_voice_record_names_its_source(tmp_path, monkeypatch) -> None:
    trace = _trace_lines(tmp_path / "agent-tool-calls.jsonl", *_SPOKEN_LINES)
    monkeypatch.setattr(cr, "collect_tool_trace_calls", lambda runtime, **_: tuple(_table_rows()))
    _job_obj, context = _context(tmp_path=tmp_path, evidence_seam=EvidenceSeam.TOOL_TRACE)
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=None)

    from_file = runner._collect_calls(_runtime(metadata={"tool_trace_path": str(trace)}))
    trace.unlink()
    from_table = runner._collect_calls(_runtime(metadata={"tool_trace_path": str(trace)}))

    assert {call.source for call in from_file} == {"tracer"}
    assert {call.source for call in from_table} == {"world"}


_lend_span_now = cr._lend_span
_digest_now = cr._digest


@pytest.mark.parametrize("mark", ["", "crewai", "livekit"])
def test_a_lines_mark_never_changes_how_spans_pair(tmp_path, monkeypatch, mark) -> None:
    calls, graded = _voice_reading(
        tmp_path, monkeypatch, lines=_marked_lines(mark), seam=EvidenceSeam.TOOL_TRACE, lend=_lend_span_now
    )

    assert graded == ["book", "book", "pay"]
    assert [(call["at"], call["runtime_ids"].get("event_id"), call["worker_id"]) for call in calls] == [
        (9.0, "e1", "booker"), (9.5, "e2", "booker"), (9.7, "e3", "cashier")
    ]


@pytest.mark.parametrize(
    "heard",
    ["framework's hook", "agent's span"],
)
def test_a_voice_lost_answer_is_one_done_call_with_the_tools_own_result(tmp_path, monkeypatch, heard) -> None:
    case = _VOICE_CASES[f"a lost answer, run by the tool's tracer and failed by the {heard}"]

    calls, graded = _voice_reading(tmp_path, monkeypatch, lend=_lend_span_now, **case)

    assert graded == ["start_return"]
    (call,) = calls
    assert (call["ok"], call["error"], call["answer_lost"], call["result"]) == (True, "", True, "started")


def test_a_tool_that_hands_back_the_proxy_s_failure_answer_made_a_failed_call_not_a_successful_one(
    tmp_path: Path,
) -> None:
    # The door held the call (a test condition, or the world did not answer); the agent's tool returned the proxy's
    # answer as its value instead of failing. A check must never read it as a call that went through.
    trace = _trace_lines(
        tmp_path / "agent-tool-calls.jsonl",
        {"name": "file_request", "arguments": {"id": 7}, "output": {"detail": "tool_upstream_unavailable", "status": 502},
         "is_error": False},
        {"name": "file_request", "arguments": {"id": 7}, "output": '{"detail": "tool_upstream_timeout"}',
         "is_error": False},
        {"name": "file_request", "arguments": {"id": 7}, "is_error": False,
         "output": {"detail": "tool_key_outcome_unknown", "reason": "first try unknown"}},
        {"name": "file_request", "arguments": {"id": 7}, "output": {"detail": "pending"}, "is_error": False},
    )

    written, _ = cr._read_file_tool_calls(_runtime(metadata={"tool_trace_path": str(trace)}))

    assert [(call.ok, call.result) for call in written] == [
        (False, None),
        (False, None),
        (False, None),
        (True, {"detail": "pending"}),
    ]


def test_a_call_the_world_failed_on_with_no_test_condition_makes_the_trial_ours_not_the_agent_s() -> None:
    from fi.alk.harness.world_door import DOOR_FAILED, KEY_UNKNOWN, LOG_UNKNOWN, WORLD_UNREACHABLE

    def row(**fields):
        return {"name": "file_request", "actor_id": "agent", "outcome": "faulted", "refusal_code": None, **fields}

    log = [
        row(refusal_code=DOOR_FAILED),  # the door itself failed: ours
        row(refusal_code=WORLD_UNREACHABLE),  # the world it calls could not be reached: ours
        row(refusal_code=LOG_UNKNOWN),  # a key the action log could not check: ours
        row(),  # the agent's tools server answered 5xx: the agent's world, graded
        row(fault={"mode": "unavailable"}),  # the scenario's test condition
        row(fault=None),  # the same on a log with no `fault` column: still never ours
        row(refusal_code=KEY_UNKNOWN),  # a keyed retry after a test condition lost the answer
        row(actor_id="approver", refusal_code=DOOR_FAILED),  # an actor's own call
        row(outcome="committed"),
    ]

    reasons = cr.world_failure_reasons(cr.world_failure_notices(log))

    assert reasons == ("The world failed on the agent's file_request call, so this trial cannot be graded.",) * 3
    assert cr.world_failure_notices(None) == []


def _bound_voice_run(
    tmp_path,
    monkeypatch,
    read_trace,
    reported=("find_orders",),
    *,
    bound=True,
    adapter=None,
    endpoints=None,
):
    """One imported Retell voice trial whose provider reports `reported`. The world is
    request-bound and its agent's `find_orders` is mapped onto the environment's
    `search_orders`, unless `bound` is False."""
    _job, context = _context(
        tmp_path=tmp_path,
        connector="retell",
        mode=ProviderExecutionMode.PROVIDER_IMPORT,
        config={"agent_id": "a"},
        secrets={RETELL_API_KEY: "k"},
        evidence_seam=EvidenceSeam.TOOL_TRACE,
    )
    contract = context.bundle_dir / "contract.json"
    body = json.loads(contract.read_text()) if contract.is_file() else {}
    contract.write_text(
        json.dumps({**body, "tools": [{"name": "find_orders", "args": ["zip"]}]})
    )
    server = context.bundle_dir / "generated" / "tool-server"
    server.mkdir(parents=True)
    (server / "tools.json").write_text(
        json.dumps(
            [
                {
                    "name": "search_orders",
                    "description": "Find orders.",
                    "parameters": {"type": "object", "properties": {}},
                    "mutates_state": False,
                }
            ]
        )
    )
    if bound:
        monkeypatch.setattr(
            cr, "_bind_call", lambda *_args: cr._RequestBinding(dsn="x", token="t")
        )
        monkeypatch.setattr(cr, "_stray_calls", lambda *_args: {"count": 0})
    monkeypatch.setattr(cr, "_clear_tool_trace_calls", lambda *_args: None)
    monkeypatch.setattr(cr, "collect_tool_trace_calls", read_trace)
    report = _report(
        result_metadata={
            "evidence": [
                {
                    "adapter": "retell",
                    "metadata": {
                        "tool_calls": [
                            {"name": name, "arguments": {"zip": "30301"}, "result": "ok", "ok": True}
                            for name in reported
                        ]
                    },
                }
            ]
        }
    )

    async def place_call(_spec):
        return report

    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    if adapter is None:
        adapter = FakeAdapter()
    return _run(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"provider_target_id": "c"}, endpoints=endpoints),
    )


def test_a_bound_voice_call_whose_trace_cannot_be_read_is_unmeasured(tmp_path, monkeypatch) -> None:
    def unreadable(_runtime, **_kwargs):
        raise cr.ToolCaptureFailed("tool_trace incomplete: 1 call(s) ran untraced")

    outcome = _bound_voice_run(tmp_path, monkeypatch, unreadable, reported=("find_orders", "end_call"))

    assert outcome.calls == ()
    assert outcome.tool_capture_failed is True
    assert outcome.evidence_collected is False


@pytest.mark.parametrize("reported", ["find_orders", "search_orders"])
def test_a_served_tool_a_bound_voice_world_never_ran_is_no_evidence(tmp_path, monkeypatch, reported) -> None:
    outcome = _bound_voice_run(tmp_path, monkeypatch, lambda _r, **_k: (), reported=(reported, "end_call"))

    assert [call.name for call in outcome.calls] == ["end_call"]
    assert outcome.tool_capture_failed is True
    assert outcome.evidence_collected is False
    assert outcome.unmeasured == (cr.WORLD_RAN_NONE,)


def test_a_bound_voice_call_with_no_world_call_keeps_the_platforms_own_actions(tmp_path, monkeypatch) -> None:
    outcome = _bound_voice_run(tmp_path, monkeypatch, lambda _r, **_k: (), reported=("end_call",))

    assert [call.name for call in outcome.calls] == ["end_call"]
    assert outcome.tool_capture_failed is False
    assert outcome.evidence_collected is True
    assert outcome.unmeasured == ()


@pytest.mark.parametrize("reported", [("end_call",), ("find_orders", "end_call")])
def test_a_bound_voice_call_keeps_the_platforms_own_actions_beside_the_worlds_calls(
    tmp_path, monkeypatch, reported
) -> None:
    # The world ran the agent's one call; the platform ended the call itself.
    ran = (Call(name="search_orders", arguments={"zip": "30301"}, ok=True, at=1.0),)

    outcome = _bound_voice_run(
        tmp_path, monkeypatch, lambda _r, **_k: ran, reported=reported
    )

    assert [call.name for call in outcome.calls] == ["search_orders", "end_call"]
    assert outcome.tool_capture_failed is False
    assert outcome.evidence_collected is True
    assert outcome.unmeasured == ()


def test_a_bound_voice_call_s_world_calls_keep_their_action_ids_beside_its_end_call(
    tmp_path, monkeypatch
) -> None:
    # An actor acted, so each of the world's calls carries its row's action id.
    _with_actors(tmp_path / "bundle")
    columns = [
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "action_id",
        "actor_id",
        "outcome",
    ]
    rows = [
        ("search_orders", {}, None, True, "", 1.0, "a1", "agent", "committed"),
        ("approve", {}, None, True, "", 2.0, "a2", "reviewer", "committed"),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    ran = (Call(name="search_orders", arguments={}, ok=True, at=1.0),)
    adapter = FakeAdapter()

    _bound_voice_run(
        tmp_path,
        monkeypatch,
        lambda _r, **_k: ran,
        reported=("end_call",),
        adapter=adapter,
        endpoints={"database": _postgres_endpoint()},
    )

    sealed = {kind: data for kind, _key, data in adapter.uploads}
    trace = [
        json.loads(line)
        for line in sealed[cr.ArtifactKind.TOOL_TRACE].decode().splitlines()
    ]
    assert [(one["name"], one.get("action_id")) for one in trace if "name" in one] == [
        ("search_orders", "a1"),
        ("end_call", None),
    ]


def test_a_voice_call_with_no_binding_still_falls_back_to_the_providers_calls(tmp_path, monkeypatch) -> None:
    outcome = _bound_voice_run(tmp_path, monkeypatch, lambda _r, **_k: (), bound=False)

    assert [call.name for call in outcome.calls] == ["find_orders"]
    assert outcome.tool_capture_failed is False


# --- Text rehearsal: asked for by the job only --------------------------------------------------


def _voice_params(tmp_path: Path, simulator_config: dict[str, Any]) -> dict[str, Any]:
    spec = cr._build_spec(
        run_id="r1",
        room_name="room",
        agent_name="agent-w0",
        doc={
            "instruction": "Book a ride.",
            "persona": {"name": "Noor", "gender": "female"},
        },
        livekit_url="wss://example.livekit.cloud",
        call_timeout_seconds=60.0,
        run_seconds=60.0,
        recordings_root=tmp_path,
        simulator_config=simulator_config,
        environ={"DEEPGRAM_API_KEY": "dg"},
    )
    return dict(spec.environment.config["params"])


def test_a_job_asking_for_text_rehearsal_reaches_the_call_and_no_other_job_changes(
    tmp_path: Path,
) -> None:
    from fi.simulate.environments.voice import _filter_hosted_voice_params
    from fi.simulate.voice import run_voice_simulation

    spoken = _voice_params(tmp_path, {})
    other = _voice_params(tmp_path, {"run_mode": "audio"})
    rehearsed = _voice_params(tmp_path, {"run_mode": "text_rehearsal"})

    assert "text_rehearsal" not in spoken
    assert other == spoken
    assert rehearsed == {**spoken, "record_audio": False, "text_rehearsal": True}
    # The voice environment keeps only what the voice run takes; this one must get through.
    assert (
        _filter_hosted_voice_params(rehearsed, run_voice_simulation)["text_rehearsal"]
        is True
    )


@pytest.mark.parametrize(
    "run_mode, did",
    [(None, None), ("text_rehearsal", "text_rehearsal"), ("text_rehearsal", None)],
)
def test_a_text_rehearsal_call_sends_its_mode_and_no_speed_figure(
    tmp_path: Path, monkeypatch, run_mode, did
) -> None:
    config = dict(_ALL_CONFIG)
    if run_mode:
        config["run_mode"] = run_mode
    _job_obj, context = _context(tmp_path=tmp_path, config=config)
    _write_scenario_doc(
        context.bundle_dir, scenario_key="k1", instruction="Book a table."
    )
    reported = {"provider": "livekit", "latency": {"e2e_ms": 900}}
    monkeypatch.setattr(cr, "_target_metrics", lambda _case: dict(reported))

    async def place_call(spec):
        # The engine says the mode only when the call ran in it (not when refused before dialling).
        return _report(
            result_metadata={
                "stop_reason": "simulator_end_call",
                **({"mode": did} if did else {}),
            }
        )

    outcome = _run(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    assert outcome.mode == did
    assert outcome.target_metrics == (None if run_mode else reported)


class _UsageSeen:
    def __init__(self) -> None:
        self.recorded: list[dict[str, Any]] = []

    def check(self, action: str) -> None:
        pass

    def record(self, **facts: Any) -> None:
        self.recorded.append(facts)


@pytest.mark.parametrize(
    "code, refused",
    [
        ("text_rehearsal_no_reply", False),
        ("text_rehearsal_unsupported_transport", True),
        ("text_rehearsal_call_actors_unsupported", True),
    ],
)
def test_a_text_rehearsal_ending_keeps_its_code_and_a_refused_one_places_no_call(
    tmp_path: Path, code: str, refused: bool
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, config={**_ALL_CONFIG, "run_mode": "text_rehearsal"}
    )
    usage = _UsageSeen()
    context = replace(context, usage_reporter=usage)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.PREPARING if refused else FailureStage.RUNNING,
                code=code,
                message="What was seen, and what to check.",
                details={"caller_lines_sent": "2"},
            ),
        )

    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    assert aborted.code == code
    assert str(aborted) == "What was seen, and what to check."
    assert (aborted.partial is None) is refused
    assert [one["failure_domain"] for one in usage.recorded] == (
        [] if refused else [FailureDomain.ENVIRONMENT]
    )


def test_a_caller_line_that_was_not_sent_is_our_call_failure(tmp_path: Path) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path, config={**_ALL_CONFIG, "run_mode": "text_rehearsal"}
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="text_rehearsal_line_not_sent",
                message="A line could not be sent (caller_line:RuntimeError).",
            ),
        )

    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    assert aborted.code == "call_failed"
    assert "caller_line:RuntimeError" in str(aborted)


def test_voice_stall_with_livekit_unrecoverable_stt_quota_surfaces_target_agent_failed(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    usage = _UsageSeen()
    context = replace(context, usage_reporter=usage)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("INFO:livekit.agents:registered worker\n", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='STT credit quota exhausted. Wait for the next billing cycle or "
                "upgrade your plan. (429 Too Many Requests)', status_code=429, "
                "retryable=False, request_id=req_123, body={'category': 'MaxGatewayCredit'}\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hi, I would like to book a demo.\n",
            messages=[{"role": "user", "content": "Hi, I would like to book a demo."}],
            result_metadata={
                "stop_reason": "conversation_stalled",
                "cleanup_status": "failed",
                "cleanup_errors": ["background_audio_close:TimeoutError"],
            },
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "target_agent_failed"
    assert (
        "STT credit quota exhausted. Wait for the next billing cycle or upgrade your plan. "
        "(429 Too Many Requests)" in str(aborted)
    )
    assert "call teardown failed at background_audio_close:TimeoutError" in str(aborted)
    assert aborted.partial is not None
    assert aborted.partial.turns == 1
    assert [one["failure_domain"] for one in usage.recorded] == [FailureDomain.AGENT]


def test_reused_world_does_not_contaminate_next_call_with_prior_fatal_log(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    _write_scenario_doc(context.bundle_dir, scenario_key="k2")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    call_number = 0

    async def place_call(spec):
        nonlocal call_number
        call_number += 1
        with agent_log.open("a", encoding="utf-8") as handle:
            if call_number == 1:
                handle.write(
                    "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                    "message='STT credit quota exhausted (429 Too Many Requests)', "
                    "status_code=429, retryable=False\n"
                )
            else:
                handle.write("INFO:livekit.agents:new call joined cleanly\n")
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hello?\n",
            messages=[{"role": "user", "content": "Hello?"}],
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    runner = cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call)

    first = _run_expect_abort(runner, _FakeScenario("k1"), runtime)
    second = _run_expect_abort(runner, _FakeScenario("k2"), runtime)

    assert first.code == "target_agent_failed"
    assert "STT credit quota exhausted" in str(first)
    assert second.code == "target_agent_stalled"
    assert "STT credit quota exhausted" not in str(second)


def test_zero_turn_no_conversation_with_fatal_agent_error_is_not_silent_outcome(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    usage = _UsageSeen()
    context = replace(context, usage_reporter=usage)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='TTS credit quota exhausted', status_code=429, retryable=False\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="no_conversation",
                message="No conversation turns were committed before the inactivity deadline",
                retryable=True,
            ),
            transcript="",
            messages=[],
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "target_agent_failed"
    assert "TTS credit quota exhausted (HTTP 429)" in str(aborted)
    assert [one["failure_domain"] for one in usage.recorded] == [FailureDomain.AGENT]


def test_transient_agent_session_close_surfaces_detail_but_stays_retryable(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    usage = _UsageSeen()
    context = replace(context, usage_reporter=usage)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    for line, expected in (
        (
            "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
            "message='Upstream 503 Service Unavailable', status_code=503, retryable=True\n",
            "Upstream 503 Service Unavailable",
        ),
        (
            "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
            "message='Rate limit reached, slow down', status_code=429, retryable=False\n",
            "Rate limit reached, slow down (HTTP 429)",
        ),
        (
            "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error\n"
            "Traceback (most recent call last):\n"
            "  File \"/app/agent.py\", line 19, in entrypoint\n"
            "    raise RuntimeError(\"Temporary upstream disconnect\")\n"
            "RuntimeError: Temporary upstream disconnect\n",
            "RuntimeError: Temporary upstream disconnect",
        ),
    ):
        async def place_call(spec, payload=line):
            with agent_log.open("a", encoding="utf-8") as handle:
                handle.write(payload)
            return _report(
                case_status=CaseStatus.FAILED,
                failure=SimulationFailure(
                    stage=FailureStage.RUNNING,
                    code="conversation_stalled",
                    message="Conversation produced no new speech for the stall deadline",
                    retryable=True,
                ),
                transcript="user: Hello\n",
                messages=[{"role": "user", "content": "Hello"}],
            )

        runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
        runtime._agent_log_path = agent_log
        aborted = _run_expect_abort(
            cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
            _FakeScenario("k1"),
            runtime,
        )
        assert aborted.code == "target_agent_stalled"
        assert expected in str(aborted)


def test_simulator_attributed_stall_is_never_overridden_by_agent_log(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    usage = _UsageSeen()
    context = replace(context, usage_reporter=usage)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='STT credit quota exhausted (429 Too Many Requests)', "
                "status_code=429, retryable=False\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hi.\nassistant: How can I help you today?\n",
            messages=[
                {"role": "user", "content": "Hi."},
                {"role": "assistant", "content": "How can I help you today?"},
            ],
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "simulator_stalled"
    assert "STT credit quota exhausted" in str(aborted)
    assert [one["failure_domain"] for one in usage.recorded] == [FailureDomain.SIMULATOR]


def test_permanent_agent_error_under_transcript_finalization_failure_surfaces_target_agent_failed(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='STT credit quota exhausted (429 Too Many Requests)', "
                "status_code=429, retryable=False\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.FINALIZING,
                code="transcript_finalization_failed",
                message="The final call transcript could not be completely captured",
                retryable=True,
            ),
            transcript="user: Hello?\n",
            messages=[{"role": "user", "content": "Hello?"}],
            result_metadata={
                "stop_reason": "conversation_stalled",
                "cleanup_status": "failed",
                "cleanup_errors": ["delete_room:TimeoutError"],
            },
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "target_agent_failed"
    assert "STT credit quota exhausted" in str(aborted)
    assert "delete_room:TimeoutError" in str(aborted)


def test_target_disconnected_with_permanent_auth_error_surfaces_target_agent_failed(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error\n"
                "Traceback (most recent call last):\n"
                "  File \"/app/vendor.py\", line 10, in connect\n"
                "    raise ConnectionError(\"401\")\n"
                "ConnectionError: 401\n"
                "\n"
                "The above exception was the direct cause of the following exception:\n"
                "\n"
                "Traceback (most recent call last):\n"
                + "".join(f"  File \"/app/frame_{i}.py\", line {i}, in step\n    await f()\n" for i in range(60))
                + "AuthenticationError: Invalid API key provided (401 Unauthorized)\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="target_disconnected",
                message="Conversation ended before the required alternating turns completed",
                retryable=True,
            ),
            transcript="user: Hello\n",
            messages=[{"role": "user", "content": "Hello"}],
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "target_agent_failed"
    assert "AuthenticationError: Invalid API key provided (401 Unauthorized)" in str(aborted)


def test_confirmed_egress_blocked_still_outranks_fatal_agent_log_and_notes_preserved(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    class _FakeProxy:
        def __init__(self, hosts: tuple[str, ...]) -> None:
            self._hosts = hosts
            self._active: tuple[str, ...] = ()

        def clear_blocked(self) -> None:
            self._active = ()

        def trigger(self) -> None:
            self._active = self._hosts

        def blocked_hosts(self) -> tuple[str, ...]:
            return self._active

    confirmed_proxy = _FakeProxy(("api.blocked-stt.example",))

    async def place_confirmed(spec):
        confirmed_proxy.trigger()
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "Failed to connect to https://api.blocked-stt.example/v1/stt\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hi\n",
            messages=[{"role": "user", "content": "Hi"}],
        )

    runtime_confirmed = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime_confirmed._agent_log_path = agent_log
    runtime_confirmed._egress_proxy = confirmed_proxy
    aborted_egress = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_confirmed),
        _FakeScenario("k1"),
        runtime_confirmed,
    )
    assert aborted_egress.code == "egress_blocked"
    assert aborted_egress.blocked_hosts == ("api.blocked-stt.example",)

    note_proxy = _FakeProxy(("telemetry.unrelated.example",))

    async def place_with_note(spec):
        note_proxy.trigger()
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='STT credit quota exhausted (429 Too Many Requests)', "
                "status_code=429, retryable=False\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hi\n",
            messages=[{"role": "user", "content": "Hi"}],
        )

    runtime_note = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime_note._agent_log_path = agent_log
    runtime_note._egress_proxy = note_proxy
    aborted_note = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_with_note),
        _FakeScenario("k1"),
        runtime_note,
    )
    assert aborted_note.code == "target_agent_failed"
    assert "STT credit quota exhausted" in str(aborted_note)
    assert aborted_note.blocked_egress_notes == ("telemetry.unrelated.example",)
    assert "telemetry.unrelated.example" in str(aborted_note)


def test_fatal_agent_error_redacts_overlapping_secret_keys_and_urls(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(
        tmp_path=tmp_path,
        secrets={**_ALL_SECRETS, "OPENAI_API_KEY": "target-openai-secret-111"},
        simulator_secrets={
            "SIMULATOR_LIVEKIT_URL": "wss://platform-livekit.example",
            "SIMULATOR_LIVEKIT_API_KEY": "platform-livekit-key",
            "SIMULATOR_LIVEKIT_API_SECRET": "platform-livekit-secret",
            "SIMULATOR_DEEPGRAM_API_KEY": _ALL_SECRETS[DEEPGRAM_API_KEY],
            "SIMULATOR_GEMINI_API_KEY": _ALL_SECRETS[GEMINI_API_KEY],
            "OPENAI_API_KEY": "simulator-openai-secret-222",
        },
    )
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "level": 50,
                        "message": (
                            "AgentSession is closing due to unrecoverable error: "
                            "message='Auth failed with target-openai-secret-111, "
                            "simulator-openai-secret-222, local-secret-value-999, "
                            "https://user:superpw@api.vendor.example/v1?api_key=secret123456 "
                            "using sk-proj-abcdefghijklmnopqrstuvwxyz1234567890ABCDEFGHIJ', "
                            "status_code=401, retryable=False"
                        ),
                    }
                )
                + "\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hello\n",
            messages=[{"role": "user", "content": "Hello"}],
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    runtime._local_auth_values = {"OPENAI_API_KEY": "local-secret-value-999"}
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "target_agent_failed"
    msg = str(aborted)
    assert "HTTP 401" in msg
    assert "target-openai-secret-111" not in msg
    assert "simulator-openai-secret-222" not in msg
    assert "local-secret-value-999" not in msg
    assert "superpw" not in msg
    assert "secret123456" not in msg
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890ABCDEFGHIJ" not in msg


@pytest.mark.parametrize(
    "log_text",
    [
        "WARNING:livekit.agents:FallbackAdapter switching to next STT after 402 Payment Required\n",
        "ERROR:world_tool:downstream API returned 401 Unauthorized\n",
        "INFO:agent:User asked about credit quota exhausted and billing cycle\n",
        "INFO:agent:logging exception example\nTraceback (most recent call last):\n  File \"a.py\", line 1\nAuthenticationError: 401 Unauthorized\n",
        "[info     ] AgentSession is closing due to unrecoverable error: message='echo', status_code=401\n",
        json.dumps(
            {
                "level": 30,
                "message": "AgentSession is closing due to unrecoverable error: message='info level', status_code=401",
            }
        )
        + "\n",
        "ERROR:agent:transient timeout calling downstream calendar tool\n",
    ],
)
def test_extract_fatal_agent_error_ignores_non_session_death_and_info_lines(
    log_text: str,
) -> None:
    assert cr._extract_fatal_agent_error(log_text) is None


def test_voice_stall_fails_open_when_agent_log_is_missing_symlinked_or_outside_work_dir(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    outside = tmp_path / "outside.log"
    outside.write_text("", encoding="utf-8")
    symlink_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    symlink_log.parent.mkdir(parents=True)
    symlink_log.symlink_to(outside)

    async def place_call(spec):
        # Write DURING the call so the test genuinely fails if containment or symlink checks regress.
        with outside.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='leaked-outside', status_code=401, retryable=False\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_stalled",
                message="Conversation produced no new speech for the stall deadline",
                retryable=True,
            ),
            transcript="user: Hello\n",
            messages=[{"role": "user", "content": "Hello"}],
        )

    for candidate in (
        context.work_directory / "worlds" / "w0" / "agent" / "does-not-exist.log",
        symlink_log,
        outside,
    ):
        runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
        runtime._agent_log_path = candidate
        aborted = _run_expect_abort(
            cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
            _FakeScenario("k1"),
            runtime,
        )
        assert aborted.code == "target_agent_stalled"
        assert "leaked-outside" not in str(aborted)


def test_real_livekit_api_status_error_contract_and_gemini_rate_limit_classification() -> None:
    APIStatusError = pytest.importorskip("livekit.agents").APIStatusError

    stt_quota = APIStatusError(
        "STT credit quota exhausted. Wait for the next billing cycle or upgrade your plan. (429 Too Many Requests)",
        status_code=429,
        retryable=False,
        request_id="req_abc",
        body={"category": "MaxGatewayCreditExceeded"},
    )
    gemini_rpm = APIStatusError(
        "gemini llm: client error",
        status_code=429,
        retryable=False,
        body={
            "error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "You exceeded your current quota, please check your plan and billing details.",
                "details": [
                    {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel"},
                    {"retryDelay": "12s"},
                ],
            }
        },
    )
    openai_quota = APIStatusError(
        "You exceeded your current quota, please check your plan and billing details.",
        status_code=429,
        retryable=False,
        body={"error": {"type": "insufficient_quota"}},
    )
    bad_model_400 = APIStatusError(
        "Model not found",
        status_code=404,
        retryable=False,
    )
    transient_503 = APIStatusError(
        "Service Unavailable",
        status_code=503,
        retryable=True,
    )

    parsed_stt = cr._extract_fatal_agent_error(
        f"ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: {stt_quota}\n"
    )
    assert parsed_stt is not None
    assert parsed_stt.permanent is True
    assert "STT credit quota exhausted" in parsed_stt.detail

    parsed_gemini = cr._extract_fatal_agent_error(
        f"ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: {gemini_rpm}\n"
    )
    assert parsed_gemini is not None
    assert parsed_gemini.permanent is False
    assert "gemini llm: client error (HTTP 429)" == parsed_gemini.detail

    parsed_openai = cr._extract_fatal_agent_error(
        f"ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: {openai_quota}\n"
    )
    assert parsed_openai is not None
    assert parsed_openai.permanent is True

    parsed_404 = cr._extract_fatal_agent_error(
        f"ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: {bad_model_400}\n"
    )
    assert parsed_404 is not None
    assert parsed_404.permanent is True
    assert parsed_404.detail == "Model not found (HTTP 404)"

    parsed_503 = cr._extract_fatal_agent_error(
        f"ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: {transient_503}\n"
    )
    assert parsed_503 is not None
    assert parsed_503.permanent is False


def test_transient_agent_error_under_transcript_finalization_failure_keeps_retryable_code(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    agent_log = context.work_directory / "worlds" / "w0" / "agent" / "process.log"
    agent_log.parent.mkdir(parents=True)
    agent_log.write_text("", encoding="utf-8")

    async def place_call(spec):
        with agent_log.open("a", encoding="utf-8") as handle:
            handle.write(
                "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error: "
                "message='Upstream 503 Service Unavailable', status_code=503, retryable=True\n"
            )
        return _report(
            case_status=CaseStatus.FAILED,
            failure=SimulationFailure(
                stage=FailureStage.FINALIZING,
                code="transcript_finalization_failed",
                message="The final call transcript could not be completely captured",
                retryable=True,
            ),
            transcript="user: Hello?\n",
            messages=[{"role": "user", "content": "Hello?"}],
            result_metadata={"stop_reason": "conversation_stalled"},
        )

    runtime = _runtime(metadata={"livekit_agent_name": "agent-w0"})
    runtime._agent_log_path = agent_log
    aborted = _run_expect_abort(
        cr.CallRunnerImpl(FakeAdapter(), context, place_call=place_call),
        _FakeScenario("k1"),
        runtime,
    )

    assert aborted.code == "call_failed"
    assert "transcript could not be completely captured" in str(aborted)
    assert "Upstream 503 Service Unavailable" in str(aborted)


def test_extract_traceback_keeps_mixed_case_bare_error_line() -> None:
    log_text = (
        "ERROR:livekit.agents:AgentSession is closing due to unrecoverable error\n"
        "Traceback (most recent call last):\n"
        "  File \"/app/agent.py\", line 12, in run\n"
        "    raise Error(\"bad voice settings\")\n"
        "Error: bad voice settings\n"
        "INFO:livekit.agents:next record\n"
    )
    parsed = cr._extract_fatal_agent_error(log_text)
    assert parsed is not None
    assert parsed.detail == "Error: bad voice settings"
    assert parsed.permanent is False


# --- a framework's wrapper span around a tool's own span is one call -------------------------------------------------

_NOTE = {"room_id": "R_OPS", "thread": "1700000200.000100", "text": "1 org ran simulations last week"}
_NOTE_ANSWER = '{"ok": true, "room": "R_OPS", "id": "M08", "thread": "1700000200.000100"}'


def _wrapped_tool_spans(at: float = 929.579604, **arguments: Any) -> list[Call]:
    """The two spans one tracer wrote for one call of an MCP tool, as a run recorded them: the graph's tool node,
    whose output is the framework's message object around the answer, and inside it the tool's own span."""
    arguments = arguments or _NOTE
    wrapper = Call(
        name="reply_to_thread",
        arguments=dict(arguments),
        result={"output": f"content=[{{'type': 'text', 'text': '{_NOTE_ANSWER}', 'id': 'lc_1'}}] name='reply_to_thread'"},
        at=at,
        ended_at=at + 0.617,
        source=evidence.SPAN,
        trace_mark="traceai_langchain",
        output_omitted=True,
        runtime_ids={"event_id": "50e7639065d9dae4"},
    )
    own = Call(
        name="reply_to_thread",
        arguments=dict(arguments),
        result={"output": [{"id": "lc_1", "text": _NOTE_ANSWER, "type": "text"}]},
        at=at + 0.001,
        ended_at=at + 0.614,
        source=evidence.SPAN,
        trace_mark="traceai_langchain",
        runtime_ids={"event_id": "ef74c53f63657386"},
    )
    return [wrapper, own]


def test_a_wrapper_span_and_the_tools_own_span_are_one_call_the_door_recorded() -> None:
    """A write the door recorded once, and two spans of it from one tracer. They were read as two calls of the tool:
    one joined the door's row, the other stayed as a call "the door kept no row for", and every sub-goal of the trial
    read as unmeasured. They are one call: the door's row, seen by the span, and the trial's evidence is whole."""
    door = Call(
        name="reply_to_thread",
        arguments=dict(_NOTE),
        result={"ok": True, "room": "R_OPS", "id": "M08", "thread": "1700000200.000100"},
        at=930.1058779,
        source=evidence.WORLD,
        # A door row, as `collect_tool_trace_calls` reads one: its channel is known, here the shared one.
        channel="",
    )
    merged = cr._merge_span_calls([door], _wrapped_tool_spans())
    assert [(one.name, one.source, one.seen_by) for one in merged] == [("reply_to_thread", evidence.WORLD, [evidence.SPAN])]
    assert merged[0].result == {"ok": True, "room": "R_OPS", "id": "M08", "thread": "1700000200.000100"}
    log = [{"name": "reply_to_thread", "ok": True, "outcome": "committed", "arguments": dict(_NOTE)}]
    assert cr.evidence_notices(log, merged, {"reply_to_thread": {"action": "reply_to_thread"}}) == []


def test_a_wrapper_span_is_not_a_second_call_where_only_spans_saw_it() -> None:
    """With no other record of the call, the two spans are one call too: the tool's own span, which kept its output."""
    spans = _wrapped_tool_spans()
    before = [(span.parent_span_id, span.relationship) for span in spans]
    merged = cr._merge_span_calls([], spans)
    assert [(one.name, one.runtime_ids.get("event_id"), one.output_omitted) for one in merged] == [
        ("reply_to_thread", "ef74c53f63657386", False)
    ]
    assert [(span.parent_span_id, span.relationship) for span in spans] == before  # the caller's spans are not changed


def test_spans_that_are_two_calls_stay_two() -> None:
    """One after the other, with different arguments, from different tracers, or two at once that both kept the
    tool's own output: each is still a call."""
    first, second = _wrapped_tool_spans()[1], _wrapped_tool_spans(at=940.0)[1]
    assert len(cr._merge_span_calls([], [first, second])) == 2
    wrapper, own = _wrapped_tool_spans()
    wrapper.result, wrapper.output_omitted = dict(own.result), False
    assert len(cr._without_wrapping_spans([wrapper, own])) == 2
    wrapper, own = _wrapped_tool_spans()
    own.arguments = {**own.arguments, "text": "another answer"}
    assert len(cr._merge_span_calls([], [wrapper, own])) == 2
    wrapper, own = _wrapped_tool_spans()
    own.trace_mark = "another_tracer"
    assert len(cr._without_wrapping_spans([wrapper, own])) == 2
    wrapper, own = _wrapped_tool_spans()
    wrapper.trace_mark = own.trace_mark = ""
    assert len(cr._without_wrapping_spans([wrapper, own])) == 2


def test_two_calls_at_once_with_one_tool_span_lost_stay_two() -> None:
    """Two calls of one tool at once with the same arguments, where only one call's own span was written: each wrapper
    takes at most one tool span, so the second call is not lost (a second call a check counts must stay counted)."""
    for arguments in (dict(_NOTE), {}):  # with arguments, and a tool that takes none (a span-only construct tool)
        first, own = _wrapped_tool_spans()
        # The second call's wrapper starts before and ends after the first's, so the tool span sits inside both.
        second = _wrapped_tool_spans(at=929.5)[0]
        second.ended_at, second.runtime_ids = 931.0, {"event_id": "a1b2c3d4e5f60718"}
        for span in (first, own, second):
            span.arguments = dict(arguments)
        assert len(cr._merge_span_calls([], [second, own, first])) == 2


def test_a_wrapper_around_a_tool_call_that_failed_is_one_call() -> None:
    """The tool raised: its own span kept the failure and no answer, and the wrapper the framework's message or the
    failure too. Still one call, the tool's own span."""
    wrapper, own = _wrapped_tool_spans()
    own.result, own.ok, own.error = None, False, "upstream refused"
    merged = cr._merge_span_calls([], [wrapper, own])
    assert [(one.runtime_ids.get("event_id"), one.ok) for one in merged] == [("ef74c53f63657386", False)]
    wrapper, own = _wrapped_tool_spans()
    wrapper.result, wrapper.ok, wrapper.error = None, False, "upstream refused"
    assert len(cr._merge_span_calls([], [wrapper, own])) == 2  # the tool answered: the failed wrapper is no copy of it


def test_two_failed_calls_at_once_stay_two() -> None:
    """Two real calls of one tool at once that both failed, one's window inside the other's, neither wrapped in a
    message: two calls, with arguments and for a tool that takes none, and when both sit under the caller."""
    for arguments, parent in ((dict(_NOTE), ""), ({}, ""), (dict(_NOTE), "caller")):
        longer, shorter = _wrapped_tool_spans()[1], _wrapped_tool_spans(at=929.7)[1]
        longer.at, longer.ended_at = 929.5, 931.0
        shorter.runtime_ids = {"event_id": "a1b2c3d4e5f60718"}
        for span in (longer, shorter):
            span.result, span.ok, span.error = None, False, "upstream refused"
            span.arguments, span.parent_span_id = dict(arguments), parent
        assert len(cr._merge_span_calls([], [longer, shorter])) == 2


def test_another_tracers_answer_that_reads_like_a_message_is_no_wrapper() -> None:
    """A tool traced by a tracer that is not LangChain's, whose real answer happens to start like LangChain's message,
    next to a failed call of the same tool at once inside it: two calls, never one."""
    outer, inner = _wrapped_tool_spans()
    outer.trace_mark = inner.trace_mark = "traceai_mcp"
    outer.output_omitted = False
    inner.result, inner.ok, inner.error = None, False, "upstream refused"
    assert len(cr._merge_span_calls([], [outer, inner])) == 2


def test_transcript_document_carries_media_connected_offset_and_ttfw(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    async def place_call(spec):
        return _report(
            transcript="assistant: Hello\nuser: Hi",
            messages=[
                {"role": "assistant", "content": "Hello", "started_speaking_at": 113.5},
                {"role": "user", "content": "Hi", "started_speaking_at": 115.0},
            ],
            result_metadata={
                "recording_offset_ms": 13500,
                "media_connected_offset_ms": 12000,
                "ttfw_ms": 1500,
                "stop_reason": "provider_disconnected",
            },
        )

    adapter = FakeAdapter()
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    sealed = {kind: data for kind, _key, data in adapter.uploads}
    transcript = json.loads(sealed[cr.ArtifactKind.TRANSCRIPT])
    assert transcript["recording_offset_ms"] == 13500
    assert transcript["media_connected_offset_ms"] == 12000
    assert transcript["ttfw_ms"] == 1500


def test_provider_media_lost_counts_as_transport_infrastructure_failure() -> None:
    from fi.alk.harness.run.simulation import _voice_infrastructure_failure

    short_media_lost = {
        "transcript": "assistant: Hello, how can I help?\nuser: Hi there.",
        "failure": {
            "code": "provider_media_lost",
            "retryable": True,
        },
    }
    assert _voice_infrastructure_failure(1, short_media_lost)
    assert not _voice_infrastructure_failure(1, short_media_lost, has_agent_calls=True)


def test_uploaded_files_pairs_each_recording_attempt(tmp_path: Path) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")

    combined = tmp_path / "combined.wav"
    stereo = tmp_path / "stereo.wav"
    customer = tmp_path / "customer.wav"
    assistant = tmp_path / "assistant.wav"
    combined.write_bytes(b"RIFF-combined")
    stereo.write_bytes(b"RIFF-stereo")
    customer.write_bytes(b"RIFF-customer")
    assistant.write_bytes(b"RIFF-assistant")

    async def place_call(spec):
        report = _report(transcript="assistant: Hello\nuser: Hi")
        result = report.test_cases[0].result
        assert result is not None
        result.audio_combined_path = str(combined)
        result.audio_stereo_path = str(stereo)
        result.audio_input_path = str(customer)
        result.audio_output_path = str(assistant)
        return report

    adapter = FakeAdapter(refuse_kinds=frozenset({cr.ArtifactKind.RECORDING_STEREO}))
    runner = cr.CallRunnerImpl(adapter, context, place_call=place_call)
    outcome = _run(
        runner,
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )

    assert len(outcome.recording_artifacts) == 3
    assert [path for _, path in outcome.uploaded_files] == [
        str(combined),
        str(stereo),
        str(customer),
        str(assistant),
    ]
    by_path = dict((path, aid) for aid, path in outcome.uploaded_files)
    assert by_path[str(combined)] is not None
    assert by_path[str(stereo)] is None
    assert by_path[str(customer)] is not None
    assert by_path[str(assistant)] is not None
    assert set(outcome.recording_artifacts) == {
        by_path[str(combined)],
        by_path[str(customer)],
        by_path[str(assistant)],
    }


def test_build_spec_vapi_missing_target_id_raises_typed_call_aborted(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.hosted_scheduler import (
        _CODE_DOMAIN,
        _NOT_RUN_AGAIN,
        FailureDomain,
        _call_aborted_code,
    )

    with pytest.raises(CallAborted, match="vapi_target_id_unavailable") as exc_info:
        cr._build_spec(
            run_id="run-1",
            room_name="room-1",
            agent_name="refund-desk",
            doc={"persona": {"name": "Polite caller"}},
            livekit_url="wss://example.invalid",
            call_timeout_seconds=30.0,
            run_seconds=60.0,
            recordings_root=tmp_path,
            simulator_config={},
            environ={},
            connector="vapi",
            provider_target_id="",
        )
    assert exc_info.value.code == "vapi_target_id_unavailable"
    assert _call_aborted_code(exc_info.value) == "vapi_target_id_unavailable"
    assert _CODE_DOMAIN["vapi_target_id_unavailable"] is FailureDomain.ENVIRONMENT
    assert "vapi_target_id_unavailable" in _NOT_RUN_AGAIN


def test_call_ending_facts_omits_teardown_noise_when_call_never_started() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.call_runner import _call_ending_facts

    preparing_case = SimpleNamespace(
        failure=SimpleNamespace(
            code="target_billing_refused",
            stage=SimpleNamespace(value="preparing"),
        ),
        result=SimpleNamespace(
            messages=[],
            metadata={
                "cleanup_status": "failed",
                "cleanup_errors": ["background_audio_close:TimeoutError"],
            },
        ),
    )
    assert _call_ending_facts(preparing_case) == []

    running_case = SimpleNamespace(
        failure=SimpleNamespace(
            code="call_failed",
            stage=SimpleNamespace(value="running"),
        ),
        result=SimpleNamespace(
            messages=[{"role": "assistant", "content": "hi"}],
            metadata={
                "cleanup_status": "failed",
                "cleanup_errors": ["background_audio_close:TimeoutError"],
            },
        ),
    )
    assert _call_ending_facts(running_case) == [
        "call teardown failed at background_audio_close:TimeoutError"
    ]


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (
            "target_billing_refused",
            "Provider refused the call (HTTP 400): Wallet frozen",
        ),
        (
            "target_auth_failed",
            "Provider refused the call (HTTP 401): Invalid API key",
        ),
    ],
)
def test_voice_call_runner_propagates_billing_and_auth_refusals_without_usage(
    tmp_path: Path, code: str, message: str
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[],
            failure=SimulationFailure(
                stage=FailureStage.PREPARING,
                code=code,
                message=message,
                retryable=False,
            ),
            result_metadata={
                "cleanup_status": "failed",
                "cleanup_errors": ["background_audio_close:TimeoutError"],
            },
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == code
    assert exc.partial is None
    assert message in str(exc)
    assert "call teardown failed" not in str(exc)
    assert not any(ev.get("kind") == "usage_report" for ev in getattr(adapter, "events", ()))


def test_voice_dispatch_unacknowledged_sets_closed_failure_cause(tmp_path: Path) -> None:
    from fi.alk.harness.hosted_scheduler import ReceiptFailure, ResultReceipt
    from fi.alk.harness.job import FailureCause

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[],
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="voice_dispatch_unacknowledged",
                message="voice agent never acknowledged room dispatch",
                retryable=True,
            ),
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.marker == "voice_dispatch_unacknowledged"
    assert exc.cause is FailureCause.VOICE_AGENT_NEVER_ANSWERED

    receipt = ResultReceipt(
        scenario_key="k1",
        scenario_id="k1",
        scenario_attempt=1,
        world_index=0,
        status="errored",
        sub_goals=(),
        evaluations=(),
        call=None,
        failure=ReceiptFailure(
            domain="infrastructure",
            stage="running",
            code="voice_dispatch_unacknowledged",
            message=str(exc),
            cause=exc.cause,
        ),
    )
    assert receipt.to_payload()["failure"]["cause"] == "voice_agent_never_answered"


def test_voice_text_rehearsal_no_reply_sets_voice_agent_never_spoke_cause(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.job import FailureCause

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[],
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="text_rehearsal_no_reply",
                message="The agent sent no text reply after the caller's lines",
                retryable=False,
            ),
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "text_rehearsal_no_reply"
    assert exc.cause is FailureCause.VOICE_AGENT_NEVER_SPOKE


def test_voice_failure_cause_distinguishes_zero_turn_silence_from_mid_call_failure() -> None:
    from types import SimpleNamespace

    from fi.alk.harness.job import FailureCause

    silent_case = SimpleNamespace(
        failure=SimpleNamespace(code="no_conversation")
    )
    assert (
        cr._voice_failure_cause(silent_case, turns=0, marker=None)
        is FailureCause.VOICE_AGENT_NEVER_SPOKE
    )
    assert cr._voice_failure_cause(silent_case, turns=2, marker=None) is None


def test_voice_text_rehearsal_no_reply_after_agent_turn_leaves_cause_none(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello, how can I help?"},
                {"role": "user", "content": "please cancel my order"},
            ],
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="text_rehearsal_no_reply",
                message="The agent stopped replying on a later turn",
                retryable=False,
            ),
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "text_rehearsal_no_reply"
    assert exc.cause is None


def test_silent_spoken_call_no_conversation_sets_voice_agent_never_spoke_on_outcome(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.job import FailureCause

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[],
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="no_conversation",
                message="no conversation took place",
                retryable=False,
            ),
        )

    outcome = asyncio.run(
        cr.CallRunnerImpl(adapter, context, place_call=place_call).run(
            _FakeScenario("k1"),
            _runtime(metadata={"livekit_agent_name": "agent-w0"}),
        )
    )
    assert outcome.calls == ()
    assert outcome.evidence_collected is False
    assert outcome.failure_cause is FailureCause.VOICE_AGENT_NEVER_SPOKE


def test_target_agent_stalled_with_zero_agent_turns_sets_voice_agent_never_spoke_cause(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.job import FailureCause

    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[{"role": "user", "content": "hello, is anyone there?"}],
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_silence_timeout",
                message="silence timeout after caller greeted",
                retryable=False,
            ),
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "target_agent_stalled"
    assert exc.cause is FailureCause.VOICE_AGENT_NEVER_SPOKE


def test_target_agent_stalled_after_agent_spoke_leaves_cause_none(
    tmp_path: Path,
) -> None:
    _job_obj, context = _context(tmp_path=tmp_path)
    _write_scenario_doc(context.bundle_dir, scenario_key="k1")
    adapter = FakeAdapter()

    async def place_call(spec):
        return _report(
            case_status=CaseStatus.FAILED,
            messages=[
                {"role": "assistant", "content": "Hello, how can I help?"},
                {"role": "user", "content": "Cancel my booking."},
            ],
            failure=SimulationFailure(
                stage=FailureStage.RUNNING,
                code="conversation_silence_timeout",
                message="silence timeout after second turn",
                retryable=False,
            ),
        )

    exc = _run_expect_abort(
        cr.CallRunnerImpl(adapter, context, place_call=place_call),
        _FakeScenario("k1"),
        _runtime(metadata={"livekit_agent_name": "agent-w0"}),
    )
    assert exc.code == "target_agent_stalled"
    assert exc.cause is None


def test_tool_trace_unwraps_mcp_streamable_http_tools_call_rows(monkeypatch) -> None:
    columns = [
        "name",
        "agent_tool",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "outcome",
        "refusal_code",
        "endpoint",
        "worker_id",
    ]
    sse_faq = (
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"Items can be returned within 30 days of purchase with a receipt."}],'
        '"structuredContent":{"result":"Items can be returned within 30 days of purchase with a receipt."},"isError":false}}\r\n\r\n'
    )
    sse_topics = (
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"return_policy"},{"type":"text","text":"shipping_time"},{"type":"text","text":"support_hours"}],'
        '"structuredContent":{"result":["return_policy","shipping_time","support_hours"]},"isError":false}}\r\n\r\n'
    )
    sse_multi = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n'
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"{\\"days\\": 30}"}],"isError":false}}\n\n'
    )
    sse_tool_error = (
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":5,"result":{"content":[{"type":"text","text":"Unknown topic"}],"isError":true}}\r\n\r\n'
    )
    json_rpc_error = {"jsonrpc": "2.0", "id": 6, "error": {"code": -32602, "message": "Invalid params"}}
    json_direct = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "result": {"content": [{"type": "text", "text": "3-5 business days"}], "isError": False},
        }
    )
    mixed_content = {
        "jsonrpc": "2.0",
        "id": 11,
        "result": {
            "content": [
                {"type": "text", "text": "summary"},
                {"type": "image", "data": "abc", "mimeType": "image/png"},
            ],
            "isError": False,
        },
    }
    rows = [
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            'event: message\r\ndata: {"jsonrpc":"2.0","id":0,"result":{"protocolVersion":"2025-11-25"}}\r\n\r\n',
            True,
            "",
            1.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_faq_topics", "arguments": {}}},
            sse_topics,
            True,
            "",
            2.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "lookup_faq",
                    "arguments": {"topic": "return_policy"},
                    "_meta": {"traceparent": "00-abc-def-03"},
                },
            },
            sse_faq,
            True,
            "",
            3.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            "get_policy_json",
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_policy_json", "arguments": {"id": 1}}},
            sse_multi,
            True,
            "",
            4.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "lookup_faq", "arguments": {"topic": "bad"}}},
            sse_tool_error,
            True,
            "",
            5.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "lookup_faq", "arguments": {}}},
            json_rpc_error,
            True,
            "",
            6.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "lookup_faq", "arguments": {"topic": "shipping"}}},
            json_direct,
            True,
            "",
            7.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "lookup_faq", "arguments": {"topic": "missing"}}},
            sse_tool_error.replace('"id":5', '"id":8'),
            True,
            "",
            8.0,
            None,
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "lookup_faq", "arguments": {"topic": "blocked"}}},
            {"detail": "forbidden"},
            False,
            "forbidden",
            9.0,
            None,
            None,
            "/mcp",
            None,
        ),
        (
            "mcp",
            "lookup_faq",
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "lookup_faq", "arguments": {"topic": "restricted"}}},
            {"detail": "forbidden"},
            False,
            "mcp is not permitted for reader",
            10.0,
            "refused",
            "not_permitted",
            "/mcp",
            "reader",
        ),
        (
            "mcp",
            None,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "render_card", "arguments": {"id": 2}}},
            mixed_content,
            True,
            "",
            11.0,
            "committed",
            None,
            "/mcp",
            None,
        ),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    calls = cr.collect_tool_trace_calls(_runtime(endpoints={"database": _postgres_endpoint()}))

    assert [c.name for c in calls] == [
        "mcp",
        "list_faq_topics",
        "lookup_faq",
        "get_policy_json",
        "lookup_faq",
        "lookup_faq",
        "lookup_faq",
        "lookup_faq",
        "lookup_faq",
        "lookup_faq",
        "render_card",
    ]
    assert calls[1].arguments == {}
    assert calls[1].result == "return_policy\nshipping_time\nsupport_hours"
    assert calls[1].ok is True
    assert calls[2].arguments == {"topic": "return_policy"}
    assert calls[2].result == "Items can be returned within 30 days of purchase with a receipt."
    assert calls[2].ok is True
    assert calls[3].arguments == {"id": 1}
    assert calls[3].result == {"days": 30}
    assert calls[3].ok is True
    assert (calls[4].ok, calls[4].refused, calls[4].refusal_code, calls[4].error) == (False, False, "", "Unknown topic")
    assert (calls[5].ok, calls[5].refused, calls[5].refusal_code, calls[5].error, calls[5].result) == (
        False,
        False,
        "",
        "Invalid params",
        None,
    )
    assert (calls[6].ok, calls[6].refused, calls[6].result) == (True, False, "3-5 business days")
    assert (calls[7].ok, calls[7].refused, calls[7].refusal_code, calls[7].error) == (False, False, "", "Unknown topic")
    assert (calls[8].ok, calls[8].refused, calls[8].error) == (False, True, "forbidden")
    assert (
        calls[9].arguments,
        calls[9].ok,
        calls[9].refused,
        calls[9].refusal_code,
        calls[9].error,
    ) == ({"topic": "restricted"}, False, True, "not_permitted", "mcp is not permitted for reader")
    assert calls[10].ok is True
    assert calls[10].result == mixed_content["result"]


def test_mcp_world_row_and_otel_span_merge_into_one_attributed_call(monkeypatch, tmp_path: Path) -> None:
    columns = ["name", "agent_tool", "arguments", "result", "ok", "error", "at", "outcome", "endpoint", "worker_id"]
    sse_faq = (
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"Items can be returned within 30 days of purchase with a receipt."}],"isError":false}}\r\n\r\n'
    )
    rows = [
        (
            "mcp",
            None,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "lookup_faq", "arguments": {"topic": "return_policy"}},
            },
            sse_faq,
            True,
            "",
            10.05,
            "committed",
            "/mcp",
            None,
        ),
    ]
    monkeypatch.setitem(sys.modules, "psycopg", _FakePsycopg(rows, columns))
    trace_file = tmp_path / "agent-tool-calls.jsonl"
    trace_file.write_text(
        json.dumps(
            {
                "name": "lookup_faq",
                "arguments": '{"topic": "return_policy"}',
                "output": "Items can be returned within 30 days of purchase with a receipt.",
                "is_error": False,
                "at": 10.0,
                "ended_at": 10.1,
                "source": "otel",
                "scope": "strands.telemetry.tracer",
                "event_id": "0000000000000002",
                "parent_event_id": "0000000000000001",
                "parent_span_id": "",
                "relationship": "observed",
                "agent_key": "assistant",
                "agent_role": "assistant",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    runtime = _runtime(
        endpoints={"database": _postgres_endpoint()},
        metadata={"tool_trace_path": str(trace_file)},
    )
    calls = cr.collect_seam_calls(runtime, cr.EvidenceSeam.TOOL_TRACE)
    assert len(calls) == 1
    (call,) = calls
    assert call.name == "lookup_faq"
    assert call.arguments == {"topic": "return_policy"}
    assert call.result == "Items can be returned within 30 days of purchase with a receipt."
    assert call.ok is True
    assert call.worker_id == "assistant"
    assert call.runtime_ids["event_id"] == "0000000000000002"


def test_extract_mcp_jsonrpc_response_requires_matching_id_when_known() -> None:
    sse_other_id = (
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":999,"result":{"content":[{"type":"text","text":"other answer"}],"isError":false}}\r\n\r\n'
    )
    sse_multiple = (
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":77,"result":{"content":[{"type":"text","text":"own answer"}],"isError":false}}\r\n\r\n'
        "event: message\r\n"
        'data: {"jsonrpc":"2.0","id":999,"result":{"content":[{"type":"text","text":"later other answer"}],"isError":false}}\r\n\r\n'
    )
    dict_other_id = {
        "jsonrpc": "2.0",
        "id": 999,
        "result": {"content": [{"type": "text", "text": "other dict"}], "isError": False},
    }

    assert cr._extract_mcp_jsonrpc_response(sse_other_id, 77) is None
    assert cr._extract_mcp_jsonrpc_response(dict_other_id, 77) is None
    assert cr._extract_mcp_jsonrpc_response(json.dumps(dict_other_id), 77) is None

    # Unknown/absent request id keeps returning the last response.
    unknown_sse = cr._extract_mcp_jsonrpc_response(sse_other_id, None)
    assert unknown_sse is not None and unknown_sse["id"] == 999
    unknown_dict = cr._extract_mcp_jsonrpc_response(dict_other_id, None)
    assert unknown_dict == dict_other_id

    # Matching id wins even when a later event belongs to another call.
    matched = cr._extract_mcp_jsonrpc_response(sse_multiple, 77)
    assert matched is not None and matched["id"] == 77

    # Matching result wins over a null-id or missing-id error in the same stream.
    null_id_error = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "parse failed"},
    }
    missing_id_error = {
        "jsonrpc": "2.0",
        "error": {"code": -32600, "message": "invalid request"},
    }
    own_result = {
        "jsonrpc": "2.0",
        "id": 5,
        "result": {"content": [{"type": "text", "text": "matched"}], "isError": False},
    }
    sse_match_and_null_err = (
        f"event: message\r\ndata: {json.dumps(own_result)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(null_id_error)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_match_and_null_err, 5) == own_result

    # String/int equivalent id matches when exact type is absent, without treating bool as int.
    str_id_result = {
        "jsonrpc": "2.0",
        "id": "5",
        "result": {"content": [{"type": "text", "text": "str five"}], "isError": False},
    }
    int_id_result = {
        "jsonrpc": "2.0",
        "id": 5,
        "result": {"content": [{"type": "text", "text": "int five"}], "isError": False},
    }
    bool_id_result = {
        "jsonrpc": "2.0",
        "id": True,
        "result": {"content": [{"type": "text", "text": "bool one"}], "isError": False},
    }
    assert cr._extract_mcp_jsonrpc_response(str_id_result, 5) == str_id_result
    assert cr._extract_mcp_jsonrpc_response(int_id_result, "5") == int_id_result
    assert cr._extract_mcp_jsonrpc_response(bool_id_result, 1) is None
    assert cr._extract_mcp_jsonrpc_response(int_id_result, True) is None
    # Exact type match beats coerced match when both appear in the same stream.
    sse_exact_and_coerced = (
        f"event: message\r\ndata: {json.dumps(int_id_result)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(str_id_result)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_exact_and_coerced, 5) == int_id_result

    # Null-id and missing-id errors and results are accepted as fallback when no matching id exists.
    null_id_result = {
        "jsonrpc": "2.0",
        "id": None,
        "result": {"content": [{"type": "text", "text": "null id ok"}], "isError": False},
    }
    missing_id_result = {
        "jsonrpc": "2.0",
        "result": {"content": [{"type": "text", "text": "missing id ok"}], "isError": False},
    }
    assert cr._extract_mcp_jsonrpc_response(null_id_error, 5) == null_id_error
    assert cr._extract_mcp_jsonrpc_response(missing_id_error, 5) == missing_id_error
    assert cr._extract_mcp_jsonrpc_response(null_id_result, 5) == null_id_result
    assert cr._extract_mcp_jsonrpc_response(missing_id_result, 5) == missing_id_result

    # Unwrapping a null-id JSON-RPC error marks the call failed; a different non-null id leaves raw_result intact.
    _, err_res, err_ok, err_msg = cr._unwrap_mcp_tool_call(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "lookup_faq", "arguments": {"topic": "billing"}},
        },
        null_id_error,
        True,
        "",
    )
    assert (err_res, err_ok, err_msg) == (None, False, "parse failed")

    # Official MCP Python SDK uses "id": "server-error" for general errors (never for results).
    sdk_server_error = {
        "jsonrpc": "2.0",
        "id": "server-error",
        "error": {"code": -32600, "message": "Bad Request: Missing session ID"},
    }
    sdk_server_error_result = {
        "jsonrpc": "2.0",
        "id": "server-error",
        "result": {"content": [{"type": "text", "text": "not an error"}], "isError": False},
    }
    assert cr._extract_mcp_jsonrpc_response(sdk_server_error, 5) == sdk_server_error
    assert cr._extract_mcp_jsonrpc_response(sdk_server_error_result, 5) is None
    sse_match_and_sdk_err = (
        f"event: message\r\ndata: {json.dumps(own_result)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(sdk_server_error)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_match_and_sdk_err, 5) == own_result
    _, sdk_res, sdk_ok, sdk_msg = cr._unwrap_mcp_tool_call(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "lookup_faq", "arguments": {"topic": "billing"}},
        },
        sdk_server_error,
        True,
        "",
    )
    assert (sdk_res, sdk_ok, sdk_msg) == (None, False, "Bad Request: Missing session ID")

    # When no response matches the request id, return the last unmatched error even when unmatched
    # results are in the same stream, while a matching result or unidentified error still takes
    # priority and unmatched results alone are never borrowed.
    other_id_error = {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": -32000, "message": "boom"},
    }
    second_other_id_error = {
        "jsonrpc": "2.0",
        "id": 8,
        "error": {"code": -32001, "message": "later boom"},
    }
    other_id_result = {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"content": [{"type": "text", "text": "wrong call"}], "isError": False},
    }
    other_id_eight_result = {
        "jsonrpc": "2.0",
        "id": 8,
        "result": {"content": [{"type": "text", "text": "also wrong call"}], "isError": False},
    }
    own_three_result = {
        "jsonrpc": "2.0",
        "id": 3,
        "result": {"content": [{"type": "text", "text": "call three"}], "isError": False},
    }
    call_three_req = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "lookup_faq", "arguments": {"topic": "billing"}},
    }
    assert cr._extract_mcp_jsonrpc_response(other_id_error, 3) == other_id_error
    _, boom_res, boom_ok, boom_msg = cr._unwrap_mcp_tool_call(
        call_three_req,
        other_id_error,
        True,
        "",
    )
    assert (boom_res, boom_ok, boom_msg) == (None, False, "boom")
    assert cr._extract_mcp_jsonrpc_response(other_id_result, 3) is None
    sse_three_and_other_err = (
        f"event: message\r\ndata: {json.dumps(own_three_result)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(other_id_error)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_three_and_other_err, 3) == own_three_result
    sse_unid_and_other_err = (
        f"event: message\r\ndata: {json.dumps(null_id_error)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(other_id_error)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_unid_and_other_err, 3) == null_id_error
    sse_mixed_other = (
        f"event: message\r\ndata: {json.dumps(other_id_result)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(other_id_error)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_mixed_other, 3) == other_id_error
    assert cr._unwrap_mcp_tool_call(call_three_req, sse_mixed_other, True, "") == (
        {"topic": "billing"},
        None,
        False,
        "boom",
    )
    sse_err_then_other_result = (
        f"event: message\r\ndata: {json.dumps(other_id_error)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(other_id_eight_result)}\r\n\r\n"
    )
    assert cr._extract_mcp_jsonrpc_response(sse_err_then_other_result, 3) == other_id_error
    assert cr._unwrap_mcp_tool_call(call_three_req, sse_err_then_other_result, True, "") == (
        {"topic": "billing"},
        None,
        False,
        "boom",
    )
    sse_two_errs_and_other_result = (
        f"event: message\r\ndata: {json.dumps(other_id_error)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(second_other_id_error)}\r\n\r\n"
        f"event: message\r\ndata: {json.dumps(other_id_eight_result)}\r\n\r\n"
    )
    assert (
        cr._extract_mcp_jsonrpc_response(sse_two_errs_and_other_result, 3)
        == second_other_id_error
    )
    assert cr._unwrap_mcp_tool_call(
        call_three_req, sse_two_errs_and_other_result, True, ""
    ) == (
        {"topic": "billing"},
        None,
        False,
        "later boom",
    )

    # Unwrapping a call whose request id is missing from the SSE body leaves raw_result intact.
    tool_args, result, ok, error = cr._unwrap_mcp_tool_call(
        {
            "jsonrpc": "2.0",
            "id": 77,
            "method": "tools/call",
            "params": {"name": "lookup_faq", "arguments": {"topic": "billing"}},
        },
        sse_other_id,
        True,
        "",
    )
    assert (tool_args, result, ok, error) == ({"topic": "billing"}, sse_other_id, True, "")
