"""Deterministic unit and integration tests for LV-A3c (TH-12558):
incremental trial-scoped `_alk_tool_trace` tailing, multi-agent worker turns and handoffs,
MCP client live tool-call streaming, and T23 redact-before-truncate / <=32 KB safety.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness import hosted_agent, hosted_entrypoint, world_mcp
from fi.alk.harness import outbound as ob
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.chat_turns import ChatTurnEmitter, create_chat_turn_emitter
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.outbound import (
    EVENT_PAYLOAD_MAX_BYTES,
    SCENARIO_TURN_MAX_TOOL_CALLS,
    SCENARIO_TURN_PARTICIPANT_MAX_CHARS,
    SCENARIO_TURN_TOOL_ID_MAX_CHARS,
    SCENARIO_TURN_TOOL_NAME_MAX_CHARS,
    SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS,
    ScenarioTurnPayload,
    ScenarioTurnRole,
    ScenarioTurnToolCallStatus,
    canonical_bytes,
)
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.conversation import Exchange
from fi.alk.harness.simulation_worker_events import HAND_OFF_UNRECORDED, _ToolSpans
from fi.alk.harness.tool_trace_stream import (
    CompositeToolTraceTailer,
    DbToolTraceTailer,
    FileToolTraceTailer,
    LiveTraceEvent,
    TraceSource,
    VoiceTurnTraceCoordinator,
)


class _StepClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _RecordingTransport:
    def __init__(self) -> None:
        self.event_records: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        data: bytes | None = None,
        timeout: float = 30.0,
    ) -> ob.TransportResponse:
        del method, headers, timeout
        decoded = json.loads(data.decode("utf-8")) if data else {}
        if url.endswith("/events/"):
            events = decoded.get("events") or []
            self.event_records.extend(events)
            highest = max((int(ev["sequence"]) for ev in events), default=0)
            return ob.TransportResponse(
                200,
                {"acked_through_sequence": highest, "rejected": []},
                {},
            )
        return ob.TransportResponse(200, {}, {})


def _build_adapter(
    tmp_path: Path,
    transport: _RecordingTransport,
    *,
    extra_secret_values: tuple[str, ...] = (),
) -> hosted_entrypoint.OutboundAdapter:
    base = "https://platform.example/simulate/api/harness/attempts/att-a3c"
    capabilities = ob.HostedCapabilities.model_validate(
        {
            "schema_version": ob.CAPABILITIES_SCHEMA_VERSION,
            "job_id": "job-a3c",
            "attempt_id": "att-a3c",
            "attempt_number": 1,
            "fence": "fence-a3c",
            "expires_at": ob.format_rfc3339_millis(
                datetime.now(timezone.utc) + timedelta(hours=1)
            ),
            "token": "tok-a3c-secret",
            "endpoints": {
                "events": f"{base}/events/",
                "results": f"{base}/results/",
                "artifacts": f"{base}/artifacts/",
                "scenarios": f"{base}/scenarios/",
            },
        }
    )
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    spool = ob.OutboundSpool(spool_dir, "events", sequenced=True)
    channel_state = ob.ChannelState()
    return hosted_entrypoint.OutboundAdapter(
        capabilities,
        events_spool=spool,
        events_client=ob.EventsClient(
            capabilities, spool, transport=transport, channel_state=channel_state
        ),
        results_client=ob.ResultsClient(
            capabilities, transport=transport, channel_state=channel_state
        ),
        artifacts_client=ob.ArtifactsClient(
            capabilities, transport=transport, channel_state=channel_state
        ),
        channel_state=channel_state,
        extra_secret_values=extra_secret_values,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )


def _file_runtime(trace_path: Path, **extra_metadata: Any) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="rt-a3c",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"tool_trace_path": str(trace_path), **extra_metadata},
    )


def _append_jsonl(path: Path, *records: Mapping[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# 1. Incremental O(delta) JSONL tailing, partial lines, rotation, LV-P1 isolation
# ---------------------------------------------------------------------------


def test_file_tailer_reads_incrementally_and_recovers_from_partial_lines_and_malformed_json(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    tailer = FileToolTraceTailer(trace, agent_name="Support Bot")

    # Missing file never fails.
    assert tailer.poll() == []
    assert tailer.byte_offset == 0

    # First complete record arrives.
    _append_jsonl(
        trace,
        {
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-1"},
            "output": {"status": "shipped"},
            "is_error": False,
            "at": 100.0,
            "ended_at": 100.125,
            "call_id": "c-1",
        },
    )
    batch_1 = tailer.poll()
    assert len(batch_1) == 1
    assert batch_1[0].call_id == "c-1"
    assert batch_1[0].name == "lookup_order"
    assert batch_1[0].status is ScenarioTurnToolCallStatus.OK
    assert batch_1[0].latency_ms == 125
    assert batch_1[0].role is ScenarioTurnRole.AGENT
    assert batch_1[0].participant == "Support Bot"
    offset_after_first = tailer.byte_offset
    assert offset_after_first == trace.stat().st_size

    # Polling with no new bytes is a zero-event no-op.
    assert tailer.poll() == []
    assert tailer.byte_offset == offset_after_first

    # Partial multi-byte UTF-8 JSON line without trailing newline: offset must NOT advance.
    partial_line = json.dumps(
        {
            "name": "update_note",
            "arguments": {"note": "café crème ☕"},
            "output": "saved",
            "is_error": False,
            "at": 101.0,
            "ended_at": 101.04,
            "call_id": "c-2",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    split_point = partial_line.index("café".encode("utf-8")) + 4  # mid multi-byte UTF-8
    with trace.open("ab") as handle:
        handle.write(partial_line[:split_point])
    assert tailer.poll() == []
    assert tailer.byte_offset == offset_after_first

    # Complete the partial line, followed by malformed JSON, HAND_OFF_UNRECORDED, and a valid error call.
    with trace.open("ab") as handle:
        handle.write(partial_line[split_point:] + b"\n")
        handle.write(b"{not valid json\n")
        handle.write(b"12345\n")
        handle.write(
            (json.dumps({"kind": HAND_OFF_UNRECORDED, "at": 102.0}) + "\n").encode("utf-8")
        )
        handle.write(
            (
                json.dumps(
                    {
                        "name": "charge_card",
                        "arguments": {"amount": 50},
                        "output": None,
                        "error": "card_declined",
                        "is_error": True,
                        "at": 103.0,
                        "ended_at": 103.2,
                        "call_id": "c-3",
                    }
                )
                + "\n"
            ).encode("utf-8")
        )

    batch_2 = tailer.poll()
    assert [ev.call_id for ev in batch_2] == ["c-2", "c-3"]
    assert batch_2[0].arguments == {"note": "café crème ☕"}
    assert batch_2[0].latency_ms == 40
    assert batch_2[1].status is ScenarioTurnToolCallStatus.ERROR
    assert batch_2[1].error == "card_declined"
    assert batch_2[1].latency_ms == 200
    assert tailer.byte_offset == trace.stat().st_size


def test_file_tailer_handles_file_truncation_and_inode_rotation(tmp_path: Path) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    _append_jsonl(
        trace,
        {"name": "tool_a", "arguments": {"x": "1" * 200}, "output": "ok", "at": 1.0},
    )
    tailer = FileToolTraceTailer(trace)
    assert [ev.name for ev in tailer.poll()] == ["tool_a"]
    assert tailer.byte_offset > 200

    # File truncated / overwritten with a shorter file -> resets to start.
    trace.write_text(
        json.dumps({"name": "tool_b", "arguments": {}, "output": "ok", "at": 2.0}) + "\n",
        encoding="utf-8",
    )
    assert [ev.name for ev in tailer.poll()] == ["tool_b"]

    # File unlinked and recreated with a larger file (new inode) -> resets to start.
    replacement = tmp_path / "replacement.jsonl"
    _append_jsonl(
        replacement,
        {"name": "tool_c", "arguments": {"pad": "z" * 300}, "output": "ok", "at": 3.0},
    )
    os.replace(replacement, trace)
    assert [ev.name for ev in tailer.poll()] == ["tool_c"]


def test_file_tailer_bounds_corrupt_unterminated_oversized_line(tmp_path: Path) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    tailer = FileToolTraceTailer(trace)

    # Write > 256 KB without a newline, then finish it and append a valid line.
    with trace.open("wb") as handle:
        handle.write(b"x" * (300 * 1024))
    assert tailer.poll() == []
    assert tailer.byte_offset == 300 * 1024

    with trace.open("ab") as handle:
        handle.write(b"tail-of-corrupt\n")
        handle.write(
            (json.dumps({"name": "recovered_tool", "arguments": {}, "output": "ok"}) + "\n").encode(
                "utf-8"
            )
        )
    events = tailer.poll()
    assert [ev.name for ev in events] == ["recovered_tool"]


def test_file_tailer_respects_pr459_trial_scoping_under_per_user_isolation(
    tmp_path: Path,
) -> None:
    world_dir = tmp_path / "w0" / "agent"
    world_dir.mkdir(parents=True)
    trace = world_dir / "agent-tool-calls.jsonl"
    trace.touch()
    world_dir.chmod(0o555)
    try:
        if os.access(world_dir, os.W_OK):
            pytest.skip("root can unlink in 0555 directory")

        runtime = _file_runtime(trace)
        # Trial 1 writes multi-byte UTF-8 so char offset != byte offset.
        cr._clear_file_tool_calls(runtime)
        tailer_t1 = FileToolTraceTailer.from_runtime(runtime, agent_name="Agent")
        _append_jsonl(
            trace,
            {"name": "trial1_search", "arguments": {"q": "日本語 🚀"}, "output": "ok", "at": 1.0},
            {"name": "trial1_book", "arguments": {"id": 1}, "output": "ok", "at": 2.0},
        )
        assert [ev.name for ev in tailer_t1.poll()] == ["trial1_search", "trial1_book"]

        # Trial 2 cannot unlink the trace; LV-P1 records `tool_trace_from` char offset.
        cr._clear_file_tool_calls(runtime)
        assert isinstance(runtime.metadata.get(cr._TRACE_FROM), int)
        tailer_t2 = FileToolTraceTailer.from_runtime(runtime, agent_name="Agent")
        assert tailer_t2.poll() == []

        _append_jsonl(
            trace,
            {"name": "trial2_refund", "arguments": {"id": 2}, "output": "refunded", "at": 3.0},
        )
        events_t2 = tailer_t2.poll()
        assert [ev.name for ev in events_t2] == ["trial2_refund"]
        assert events_t2[0].arguments == {"id": 2}
    finally:
        world_dir.chmod(0o755)


# ---------------------------------------------------------------------------
# 2. Incremental Postgres `_alk_tool_trace` tailing & cross-source dedup
# ---------------------------------------------------------------------------


def test_db_tailer_advances_id_cursor_filters_world_actors_and_maps_workers() -> None:
    rows: list[dict[str, Any]] = [
        {
            "id": 1,
            "name": "seed_account",
            "arguments": {"user": "u1"},
            "result": {"ok": True},
            "ok": True,
            "error": "",
            "at": 10.0,
            "actor_id": "world_actor",
            "outcome": "committed",
        },
        {
            "id": 2,
            "name": "external_api",
            "arguments": {},
            "result": None,
            "ok": False,
            "error": "blocked",
            "at": 11.0,
            "actor_id": "agent",
            "refusal_code": "egress_blocked",
            "outcome": "refused",
        },
        {
            "id": 3,
            "name": "world_refund_v1",
            "agent_tool": "issue_refund",
            "arguments": {"order_id": "ORD-9"},
            "result": {"refund_id": "RF-1"},
            "ok": True,
            "error": "",
            "at": 12.0,
            "actor_id": "agent",
            "worker_id": "billing_worker",
            "tool_call_id": "tc-db-3",
            "outcome": "committed",
        },
    ]
    seen_after_ids: list[int] = []

    def fake_reader(after_id: int) -> list[dict[str, Any]]:
        seen_after_ids.append(after_id)
        return [row for row in rows if row["id"] > after_id]

    tailer = DbToolTraceTailer(
        agent_name="Coordinator",
        worker_names={"billing_worker": "Billing Specialist"},
        row_reader=fake_reader,
    )
    first = tailer.poll()
    assert seen_after_ids == [0]
    assert len(first) == 1
    assert first[0].call_id == "tc-db-3"
    assert first[0].name == "issue_refund"
    assert first[0].status is ScenarioTurnToolCallStatus.OK
    assert first[0].role is ScenarioTurnRole.WORKER
    assert first[0].participant == "Billing Specialist"

    # Second poll starts at id > 3 (O(delta)), picking up only newly inserted row 4.
    rows.append(
        {
            "id": 4,
            "name": "cancel_invoice",
            "arguments": {"invoice": "INV-9"},
            "result": None,
            "ok": False,
            "error": "invoice_locked",
            "at": 13.0,
            "actor_id": "agent",
            "outcome": "refused",
        }
    )
    second = tailer.poll()
    assert seen_after_ids == [0, 3]
    assert len(second) == 1
    assert second[0].call_id == "db-4"
    assert second[0].name == "cancel_invoice"
    assert second[0].status is ScenarioTurnToolCallStatus.ERROR
    assert second[0].error == "invoice_locked"
    assert second[0].role is ScenarioTurnRole.AGENT
    assert second[0].participant == "Coordinator"


def test_db_tailer_disables_cleanly_after_consecutive_errors_never_leaking_dsn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0

    def failing_reader(_after_id: int) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        raise RuntimeError("connection failed to postgresql://user:TOPSECRET_PW@db/world")

    tailer = DbToolTraceTailer(row_reader=failing_reader)
    with caplog.at_level(logging.DEBUG, logger="fi.alk.harness.tool_trace_stream"):
        for _ in range(5):
            assert tailer.poll() == []

    assert calls == 3  # disabled after 3 consecutive errors
    assert "TOPSECRET_PW" not in caplog.text


def test_composite_tailer_deduplicates_mcp_toolbox_dual_write_across_file_and_db(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    _append_jsonl(
        trace,
        {
            "name": "sql_lookup",
            "arguments": {"id": 42},
            "output": [{"name": "Alice"}],
            "is_error": False,
            "error": None,
            "at": 1700000100.25,
        },
    )
    db_rows = [
        {
            "id": 1,
            "name": "sql_lookup",
            "arguments": {"id": 42},
            "result": [{"name": "Alice"}],
            "ok": True,
            "error": "",
            "at": 1700000100.25,
            "actor_id": "agent",
            "outcome": "committed",
        }
    ]
    composite = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace, agent_name="Agent"),
        db_tailer=DbToolTraceTailer(
            agent_name="Agent",
            row_reader=lambda after: [r for r in db_rows if r["id"] > after],
        ),
    )
    events = composite.poll()
    assert len(events) == 1
    assert events[0].name == "sql_lookup"
    assert events[0].source is TraceSource.FILE


# ---------------------------------------------------------------------------
# 3. Multi-agent worker turns & hand-off propagation (simulation_worker_events.py)
# ---------------------------------------------------------------------------


def test_simulation_worker_events_handoffs_and_worker_turns_stream_incrementally_into_chat(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    clock = _StepClock(10.0)
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport)
    runtime = _file_runtime(trace)
    tailer = CompositeToolTraceTailer.from_runtime(
        runtime,
        agent_name="Coordinator",
        worker_names={"shipping_worker": "Shipping Worker", "billing_worker": "Billing Worker"},
    )

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="multi-agent__t1",
            emit=adapter.scenario_turn,
            agent_name="Coordinator",
            monotonic_clock=clock,
            trace_tailer=tailer,
            poll_interval_seconds=None,
        )
        # Turn 0: caller asks.
        clock.advance(0.1)
        emitter.on_exchange(Exchange("customer", "Replace damaged order and issue credit."))

        # Mid-turn: coordinator opens a delegation to Shipping Worker (pending!).
        clock.advance(0.2)
        _append_jsonl(
            trace,
            {
                "name": "delegate_shipping",
                "arguments": '{"order_id":"ORD-440"}',
                "output": "",
                "is_error": False,
                "at": 1000.0,
                "source": "otel",
                "event_id": "ev-ship-del",
                "agent_key": "Coordinator",
                "agent_role": "Coordinator",
                "delegated_to": "shipping_worker",
                "opened": True,
                "transfer": True,
            },
        )
        await emitter.poll_trace_once()

        # Mid-turn: Shipping Worker executes its own tool, then hands off to Billing Worker.
        clock.advance(0.3)
        _append_jsonl(
            trace,
            {
                "name": "create_replacement_shipment",
                "arguments": '{"order_id":"ORD-440"}',
                "output": '{"shipment_id":"SHP-702"}',
                "is_error": False,
                "at": 1000.1,
                "ended_at": 1000.22,
                "source": "otel",
                "event_id": "ev-ship-tool",
                "parent_span_id": "ev-ship-del",
                "relationship": "observed",
                "agent_key": "shipping_worker",
            },
            {
                "name": "Billing Worker",
                "arguments": "",
                "output": "",
                "is_error": False,
                "at": 1000.25,
                "source": "otel",
                "event_id": "ev-transfer-bill",
                "agent_key": "shipping_worker",
                "delegated_to": "billing_worker",
                "transfer": True,
                "kind": "handoff",
            },
        )
        await emitter.poll_trace_once()

        # Before coordinator replies, Billing Worker runs a tool and delegation finishes (`pending -> ok`).
        clock.advance(0.2)
        _append_jsonl(
            trace,
            {
                "name": "apply_shipping_credit",
                "arguments": '{"order_id":"ORD-440","amount_usd":15}',
                "output": '{"credit_id":"CRD-118"}',
                "is_error": False,
                "at": 1000.3,
                "ended_at": 1000.395,
                "source": "otel",
                "event_id": "ev-bill-tool",
                "agent_key": "billing_worker",
            },
            {
                "name": "delegate_shipping",
                "arguments": '{"order_id":"ORD-440"}',
                "output": "Shipment SHP-702 scheduled",
                "is_error": False,
                "at": 1000.0,
                "ended_at": 1000.5,
                "source": "otel",
                "event_id": "ev-ship-del",
                "agent_key": "Coordinator",
                "agent_role": "Coordinator",
                "delegated_to": "shipping_worker",
            },
        )
        # Coordinator replies -> picks up worker turn before its own reply & attaches completed delegation!
        emitter.on_exchange(
            Exchange("agent", "Replacement SHP-702 is scheduled and $15 credit applied.")
        )
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    for payload in turns:
        ScenarioTurnPayload.model_validate(payload)

    # Strictly monotonic 0..N-1 turn indices.
    assert [t["turn"] for t in turns] == list(range(len(turns)))

    # Turn 0: caller.
    assert turns[0]["role"] == "caller"

    # Turn 1: Coordinator -> Shipping Worker handoff with pending delegation tool call.
    assert turns[1]["role"] == "agent"
    assert turns[1]["participant"] == "Coordinator"
    assert turns[1]["handoff"] == {"from": "Coordinator", "to": "Shipping Worker"}
    assert len(turns[1]["tool_calls"]) == 1
    assert turns[1]["tool_calls"][0]["id"] == "ev-ship-del"
    assert turns[1]["tool_calls"][0]["status"] == "pending"

    # Turn 2: Shipping Worker tool call (`role="worker"`).
    assert turns[2]["role"] == "worker"
    assert turns[2]["participant"] == "Shipping Worker"
    assert turns[2]["handoff"] is None
    assert turns[2]["tool_calls"][0]["name"] == "create_replacement_shipment"
    assert turns[2]["tool_calls"][0]["latency_ms"] == 120

    # Turn 3: pure control-transfer handoff Shipping Worker -> Billing Worker (`tool_calls=[]`).
    assert turns[3]["role"] == "worker"
    assert turns[3]["participant"] == "Shipping Worker"
    assert turns[3]["tool_calls"] == []
    assert turns[3]["handoff"] == {"from": "Shipping Worker", "to": "Billing Worker"}

    # Turn 4: Billing Worker tool call emitted BEFORE Coordinator's reply.
    assert turns[4]["role"] == "worker"
    assert turns[4]["participant"] == "Billing Worker"
    assert turns[4]["tool_calls"][0]["name"] == "apply_shipping_credit"
    assert turns[4]["tool_calls"][0]["latency_ms"] == 95

    # Turn 5: Coordinator final reply carrying the `pending -> ok` completion for `ev-ship-del`
    # WITHOUT duplicating the already-emitted handoff.
    assert turns[5]["role"] == "agent"
    assert turns[5]["participant"] == "Coordinator"
    assert turns[5]["handoff"] is None
    assert "Replacement SHP-702" in turns[5]["text"]
    assert turns[5]["tool_calls"][0]["id"] == "ev-ship-del"
    assert turns[5]["tool_calls"][0]["status"] == "ok"
    assert turns[5]["tool_calls"][0]["latency_ms"] == 500


def test_real_simulation_worker_events_spans_stream_into_scenario_turn(tmp_path: Path) -> None:
    """Exercise real `simulation_worker_events._ToolSpans` producer -> `FileToolTraceTailer`."""
    trace = tmp_path / "agent-tool-calls.jsonl"
    spans = _ToolSpans(str(trace))

    class _SpanContext:
        def __init__(self, span_id: int) -> None:
            self.span_id = span_id

    class _FakeSpan:
        def __init__(
            self,
            name: str,
            span_id: int,
            *,
            parent_id: int | None = None,
            attributes: dict[str, Any] | None = None,
            start_ns: int = 1_000_000_000,
            end_ns: int = 1_150_000_000,
        ) -> None:
            self.name = name
            self._ctx = _SpanContext(span_id)
            self.parent = _SpanContext(parent_id) if parent_id is not None else None
            self.attributes = attributes or {}
            self.start_time = start_ns
            self.end_time = end_ns
            self.status = SimpleNamespace(status_code=SimpleNamespace(name="OK"))
            self.instrumentation_scope = SimpleNamespace(name="traceai_test")

        def get_span_context(self) -> _SpanContext:
            return self._ctx

        def end(self) -> None:
            pass

    lead = _FakeSpan(
        "Lead agent", 1, attributes={"gen_ai.span.kind": "AGENT", "graph.node.id": "Lead agent"}
    )
    delegation = _FakeSpan(
        "ask_research",
        2,
        parent_id=1,
        attributes={
            "gen_ai.span.kind": "TOOL",
            "gen_ai.tool.name": "ask_research",
            "input.value": '{"topic":"refund"}',
            "output.value": "policy ok",
        },
        start_ns=1_000_000_000,
        end_ns=1_300_000_000,
    )
    worker = _FakeSpan(
        "Research worker",
        3,
        parent_id=2,
        attributes={"gen_ai.span.kind": "AGENT", "graph.node.id": "Research worker"},
    )
    worker_tool = _FakeSpan(
        "search_notes",
        4,
        parent_id=3,
        attributes={
            "gen_ai.span.kind": "TOOL",
            "gen_ai.tool.name": "search_notes",
            "input.value": '{"query":"refund"}',
            "output.value": "30-day window",
        },
        start_ns=1_050_000_000,
        end_ns=1_150_000_000,
    )

    tailer = FileToolTraceTailer(trace, agent_name="Lead agent")

    spans.started(lead)
    spans.started(delegation)
    spans.started(worker)
    # Live poll BEFORE worker finishes: opened handoff arrives immediately as pending!
    opened_events = tailer.poll()
    assert len(opened_events) == 1
    assert opened_events[0].name == "ask_research"
    assert opened_events[0].status is ScenarioTurnToolCallStatus.PENDING
    assert opened_events[0].role is ScenarioTurnRole.AGENT
    assert opened_events[0].participant == "Lead agent"
    assert opened_events[0].handoff_from == "Lead agent"
    assert opened_events[0].handoff_to == "Research worker"

    spans.started(worker_tool)
    worker_tool.end()
    # Live poll mid-delegation: worker tool arrives with role="worker"!
    worker_events = tailer.poll()
    assert len(worker_events) == 1
    assert worker_events[0].name == "search_notes"
    assert worker_events[0].role is ScenarioTurnRole.WORKER
    assert worker_events[0].participant == "Research worker"
    assert worker_events[0].latency_ms == 100
    assert worker_events[0].arguments == {"query": "refund"}
    assert worker_events[0].result == "30-day window"

    worker.end()
    delegation.end()
    lead.end()
    # Final poll: delegation updates pending -> ok with latency_ms=300 and NO duplicate handoff!
    closed_events = tailer.poll()
    assert len(closed_events) == 1
    assert closed_events[0].call_id == opened_events[0].call_id
    assert closed_events[0].name == "ask_research"
    assert closed_events[0].status is ScenarioTurnToolCallStatus.OK
    assert closed_events[0].latency_ms == 300
    assert not closed_events[0].has_handoff


# ---------------------------------------------------------------------------
# 4. Voice runner incremental tool-trace & handoff interleaving
# ---------------------------------------------------------------------------


def test_voice_turn_coordinator_interleaves_mid_call_worker_handoffs_and_deduplicates_room_tools(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "agent-tool-calls.jsonl"
    clock = _StepClock(50.0)
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport)
    runtime = _file_runtime(trace)
    tailer = CompositeToolTraceTailer.from_runtime(
        runtime,
        agent_name="Voice Support",
        worker_names={"billing_agent": "Billing Specialist"},
    )

    async def exercise() -> None:
        coordinator = VoiceTurnTraceCoordinator(
            scenario_key="voice-multi__t1",
            emit=adapter.scenario_turn,
            trace_tailer=tailer,
            monotonic_clock=clock,
            poll_interval_seconds=None,
        )
        # Voice turn 0: caller utterance from LiveKit.
        await coordinator.on_voice_turn(
            {
                "turn": 0,
                "role": "caller",
                "participant": "Customer",
                "start_ms": 0,
                "end_ms": 900,
                "text": "Can you refund my invoice?",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            }
        )

        # Mid-call trace arrives before agent finishes speaking: handoff + worker tool call.
        clock.advance(1.2)
        _append_jsonl(
            trace,
            {
                "name": "Billing Specialist",
                "arguments": "",
                "output": "",
                "is_error": False,
                "at": 2000.0,
                "source": "otel",
                "event_id": "v-ho-1",
                "agent_key": "Voice Support",
                "delegated_to": "billing_agent",
                "transfer": True,
                "kind": "handoff",
            },
            {
                "name": "lookup_invoice",
                "arguments": {"invoice_id": "INV-1"},
                "output": {"total": 45},
                "is_error": False,
                "at": 2000.2,
                "ended_at": 2000.35,
                "source": "otel",
                "event_id": "v-w-1",
                "agent_key": "billing_agent",
            },
        )
        await coordinator.poll_once()

        # Coordinator tool call written to trace (same call_id as pending room tool call!).
        _append_jsonl(
            trace,
            {
                "name": "confirm_refund",
                "arguments": {"invoice_id": "INV-1"},
                "output": {"status": "approved"},
                "is_error": False,
                "at": 2000.4,
                "ended_at": 2000.55,
                "call_id": "room-tc-1",
            },
        )
        # Voice turn 1 from LiveKit (worker numbered it `1`, coordinator remaps monotonically to `3`!).
        await coordinator.on_voice_turn(
            {
                "turn": 1,
                "role": "agent",
                "participant": "Voice Support",
                "start_ms": 1300,
                "end_ms": 2400,
                "text": "Your $45 invoice refund is approved.",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [
                    {
                        "id": "room-tc-1",
                        "name": "confirm_refund",
                        "status": "pending",
                        "latency_ms": None,
                        "args_preview": '{"invoice_id":"INV-1"}',
                        "result_preview": "",
                    }
                ],
                "handoff": None,
            }
        )
        await coordinator.stop_and_drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    for payload in turns:
        ScenarioTurnPayload.model_validate(payload)

    assert [t["turn"] for t in turns] == [0, 1, 2, 3]
    assert turns[0]["role"] == "caller"
    assert turns[1]["handoff"] == {"from": "Voice Support", "to": "Billing Specialist"}
    assert turns[2]["role"] == "worker"
    assert turns[2]["participant"] == "Billing Specialist"
    assert turns[2]["tool_calls"][0]["name"] == "lookup_invoice"
    assert turns[3]["role"] == "agent"
    assert len(turns[3]["tool_calls"]) == 1  # pending room tool updated in-place, not duplicated
    assert turns[3]["tool_calls"][0]["id"] == "room-tc-1"
    assert turns[3]["tool_calls"][0]["status"] == "ok"
    assert turns[3]["tool_calls"][0]["latency_ms"] == 150


# ---------------------------------------------------------------------------
# 5. MCP client path (McpAgent / HostedAgentCallRunner / world_mcp / mcp_client)
# ---------------------------------------------------------------------------


def test_mcp_agent_streams_live_pending_and_completed_tool_calls_mid_turn(
    tmp_path: Path,
) -> None:
    clock = _StepClock(20.0)
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport)
    mid_turn_snapshot: list[dict[str, Any]] = []

    class _FakeMcpSession:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            if name == "mcp.read_resource":
                clock.advance(0.048)
                return SimpleNamespace(
                    isError=False,
                    content=[SimpleNamespace(type="text", text='{"id":"8810","tier":"enterprise"}')],
                )
            if name == "mcp.apply_credit":
                clock.advance(0.189)
                return SimpleNamespace(
                    isError=True,
                    content=[SimpleNamespace(type="text", text='{"error":"invoice_locked","code":409}')],
                )
            raise AssertionError(f"unexpected tool {name}({arguments})")

    class _FakeCompletions:
        def __init__(self, emitter: ChatTurnEmitter) -> None:
            self._round = 0
            self._emitter = emitter

        async def create(self, **_kwargs: Any) -> Any:
            self._round += 1
            if self._round == 1:
                tool_calls = [
                    SimpleNamespace(
                        id="mcp-tc-1",
                        function=SimpleNamespace(
                            name="mcp.read_resource",
                            arguments='{"uri":"crm://customers/8810"}',
                        ),
                    ),
                    SimpleNamespace(
                        id="mcp-tc-2",
                        function=SimpleNamespace(
                            name="mcp.apply_credit",
                            arguments='{"invoice_id":"INV-900","percent":50}',
                        ),
                    ),
                    SimpleNamespace(
                        id="mcp-tc-3",
                        function=SimpleNamespace(
                            name="mcp.bad_json",
                            arguments="{broken",
                        ),
                    ),
                ]
                msg = SimpleNamespace(
                    content=None,
                    tool_calls=tool_calls,
                    model_dump=lambda **_kw: {"role": "assistant", "content": ""},
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

            # Before returning the final answer, flush queued live turns to verify they were
            # emitted mid-turn WHILE `McpAgent.say()` is still running!
            await self._emitter._queue.join()
            await adapter.aflush_events()
            mid_turn_snapshot.extend(
                rec["payload"]
                for rec in transport.event_records
                if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
            )
            final_msg = SimpleNamespace(
                content="Checked customer 8810; credit failed (locked).", tool_calls=[]
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=final_msg)], usage=None)

    async def exercise() -> str:
        emitter = ChatTurnEmitter(
            scenario_key="mcp-live__t1",
            emit=adapter.scenario_turn,
            agent_name="MCP Tool Agent",
            monotonic_clock=clock,
            poll_interval_seconds=None,
        )
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(completions=_FakeCompletions(emitter))
        )
        spec = hosted_agent.AgentSpec(name="MCP Tool Agent", instructions="Help via MCP")
        agent = hosted_agent.McpAgent(
            spec,
            "http://127.0.0.1:9999/mcp",
            fake_client,
            on_tool_call=emitter.record_mcp_tool_call,
            monotonic_clock=clock,
        )
        agent._session = _FakeMcpSession()

        emitter.on_exchange(Exchange("customer", "Fetch 8810 and apply 50% credit."))
        answer = await agent.say("Fetch 8810 and apply 50% credit.")
        emitter.on_exchange(Exchange("agent", answer))
        await emitter.drain()
        await adapter.aflush_events()
        return answer

    answer = asyncio.run(exercise())
    assert "locked" in answer

    # Mid-turn live verification: ALL MCP tool calls arrived BEFORE the assistant reply!
    mid_tool_calls = [
        (tc["id"], tc["name"], tc["status"], tc["latency_ms"], tc["result_preview"])
        for turn in mid_turn_snapshot
        for tc in turn["tool_calls"]
    ]
    assert mid_tool_calls == [
        ("mcp-tc-1", "mcp.read_resource", "pending", None, ""),
        ("mcp-tc-1", "mcp.read_resource", "ok", 48, '{"id":"8810","tier":"enterprise"}'),
        ("mcp-tc-2", "mcp.apply_credit", "pending", None, ""),
        ("mcp-tc-2", "mcp.apply_credit", "error", 189, '{"error":"invoice_locked","code":409}'),
        ("mcp-tc-3", "mcp.bad_json", "error", 0, "error: the arguments are not valid JSON"),
    ]

    all_turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert [t["turn"] for t in all_turns] == list(range(len(all_turns)))
    assert all_turns[-1]["text"] == answer
    for payload in all_turns:
        ScenarioTurnPayload.model_validate(payload)


def test_world_mcp_appends_trace_and_mcp_client_streams_live_before_trial_end(
    tmp_path: Path,
) -> None:
    """`world_mcp` writes incremental tool records with latency_ms, streamed live by `mcp_client`."""
    trace = tmp_path / "mcp-tool-calls.jsonl"
    clock = _StepClock(5.0)
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport)
    runtime = _file_runtime(trace)

    # Simulate `world_mcp` appending records as MCP tools execute mid-scenario.
    world_mcp._append_mcp_trace(
        trace,
        {
            "name": "mcp.list_orders",
            "arguments": {"customer_id": "8810", "limit": 5},
            "output": '{"orders":["ORD-301","ORD-302"]}',
            "error": None,
            "is_error": False,
            "at": 500.0,
            "ended_at": 500.073,
            "latency_ms": 73,
            "source": "mcp",
        },
    )

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    job = HarnessJob.model_validate(
        {
            "job_id": "job-mcp",
            "run_id": "run-mcp",
            "execution": "local",
            "source": {"kind": "provider"},
            "agent": {"connector": "mcp_client", "config": {"name": "Declared MCP Agent"}},
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        scenario_turn=adapter.scenario_turn,
        monotonic_clock=clock,
    )

    async def exercise() -> None:
        emitter = create_chat_turn_emitter(
            context,
            scenario_key="mcp-client__t1",
            agent_name="Declared MCP Agent",
            runtime=runtime,
            poll_interval_seconds=None,
        )
        assert emitter is not None
        await emitter.poll_trace_once()
        # Flush BEFORE any assistant reply or trial end -> ToolLog already has row 1!
        await emitter._queue.join()
        await adapter.aflush_events()
        assert len(transport.event_records) == 1

        world_mcp._append_mcp_trace(
            trace,
            {
                "name": "mcp.delete_invoice",
                "arguments": {"invoice_id": "INV-900"},
                "output": None,
                "error": "forbidden",
                "is_error": True,
                "at": 501.0,
                "ended_at": 501.11,
                "latency_ms": 110,
                "source": "mcp",
            },
        )
        clock.advance(0.5)
        await emitter.poll_trace_once()
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(turns) == 2
    assert turns[0]["tool_calls"][0]["name"] == "mcp.list_orders"
    assert turns[0]["tool_calls"][0]["status"] == "ok"
    assert turns[0]["tool_calls"][0]["latency_ms"] == 73
    assert turns[1]["tool_calls"][0]["name"] == "mcp.delete_invoice"
    assert turns[1]["tool_calls"][0]["status"] == "error"
    assert turns[1]["tool_calls"][0]["latency_ms"] == 110
    assert turns[1]["tool_calls"][0]["result_preview"] == "forbidden"
    for payload in turns:
        ScenarioTurnPayload.model_validate(payload)


def test_hosted_agent_call_runner_wires_live_mcp_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / "mcp-one"
    scenario_dir.mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps({"agent": "MCP Agent", "modality": "chat", "tools": []}),
        encoding="utf-8",
    )
    (scenario_dir / "scenario.json").write_text(
        json.dumps({"scenario_key": "mcp-one", "name": "mcp-one", "instruction": "Check order"}),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-ha",
            "run_id": "run-ha",
            "execution": "local",
            "source": {"kind": "provider"},
            "agent": {
                "connector": "hosted_agent",
                "config": {"name": "MCP Agent", "instructions": "Be helpful"},
            },
        }
    )
    emitted: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        scenario_turn=capture,
        monotonic_clock=_StepClock(1.0),
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-ha",
        world_index=0,
        bundle_digest="sha256:" + "b" * 64,
        state=RuntimeState.READY,
        endpoints={
            hosted_agent.WORLD_MCP_CAPABILITY: RuntimeEndpoint(
                capability=hosted_agent.WORLD_MCP_CAPABILITY,
                protocol="http",
                address="http://127.0.0.1:9",
                configuration_name="WORLD_MCP_URL",
            ),
            "world_db": RuntimeEndpoint(
                capability="world_db",
                protocol="postgres",
                address="postgresql://nowhere/w",
                configuration_name="WORLD_DATABASE_URL",
            ),
        },
    )

    class _UploadStub:
        async def upload_artifact(self, _data: bytes, **_kw: Any) -> str:
            return "sha256:" + "0" * 64

    monkeypatch.setattr(hosted_agent, "_client", lambda: None)
    monkeypatch.setattr(hosted_agent, "_clear_tool_trace_calls", lambda _dsn: None)
    monkeypatch.setattr(hosted_agent, "_read_tool_trace", lambda _rt: ())

    async def fake_converse(agent: hosted_agent.McpAgent, *_args: Any, **kwargs: Any) -> Any:
        on_exchange = kwargs["on_exchange"]
        on_exchange(Exchange("customer", "Check order 5"))
        # Drive real `McpAgent._call` on the runner-wired agent!
        agent._session = SimpleNamespace(
            call_tool=lambda _name, _args: asyncio.sleep(
                0,
                result=SimpleNamespace(
                    isError=False,
                    content=[SimpleNamespace(type="text", text='{"status":"paid"}')],
                ),
            )
        )
        await agent._call("get_order", '{"order_id": 5}', call_id="mcp-live-1")
        on_exchange(Exchange("agent", "Order 5 is paid."))
        from fi.alk.harness.run.conversation import Transcript

        return Transcript(
            exchanges=[
                Exchange("customer", "Check order 5"),
                Exchange("agent", "Order 5 is paid."),
            ]
        )

    monkeypatch.setattr(hosted_agent, "converse", fake_converse)
    runner = hosted_agent.HostedAgentCallRunner(_UploadStub(), context)
    outcome = asyncio.run(
        runner.run(SimpleNamespace(scenario_key="mcp-one", scenario_id="sc-1"), runtime)
    )
    assert outcome.turns == 2
    assert [ev["turn"] for ev in emitted] == [0, 1, 2, 3]
    assert emitted[1]["tool_calls"][0]["id"] == "mcp-live-1"
    assert emitted[1]["tool_calls"][0]["status"] == "pending"
    assert emitted[2]["tool_calls"][0]["id"] == "mcp-live-1"
    assert emitted[2]["tool_calls"][0]["status"] == "ok"
    assert emitted[2]["tool_calls"][0]["result_preview"] == '{"status":"paid"}'


def test_hosted_chat_call_runner_reference_host_wires_live_mcp_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
    from fi.alk.harness.run.conversation import Transcript

    bundle = tmp_path / "bundle"
    scenario_dir = bundle / "scenarios" / "mcp-ref"
    scenario_dir.mkdir(parents=True)
    contract = AgentContract(
        agent="qa-mcp",
        modality="chat",
        runtime=Runtime(
            language="python",
            command=["python", "server.py"],
            interface=RuntimeInterface(kind="mcp", protocol="fi.alk"),
        ),
    )
    (bundle / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    (scenario_dir / "scenario.json").write_text(
        json.dumps({"scenario_key": "mcp-ref", "name": "mcp-ref", "instruction": "Check order"}),
        encoding="utf-8",
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-ref",
            "run_id": "run-ref",
            "execution": "hosted",
            "runtime": {"isolation": "dedicated_vm"},
            "source": {"kind": "archive", "archive_artifact_id": "src-1"},
            "agent": {"connector": "auto", "config": {}},
        }
    )
    emitted: list[dict[str, Any]] = []
    recorded_tokens: list[int] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        scenario_turn=capture,
        monotonic_clock=_StepClock(1.0),
    )
    runtime = EnvironmentRuntime(
        runtime_id="rt-ref",
        world_index=0,
        bundle_digest="sha256:" + "c" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://127.0.0.1:9",
                configuration_name="target_http",
            )
        },
        metadata={"observation_mode": "native"},
    )

    class _UploadStub:
        async def upload_artifact(self, _data: bytes, **_kw: Any) -> str:
            return "sha256:" + "0" * 64

    async def fake_fetch_tools(_ingress: str, *, timeout: float = 30.0) -> list[dict[str, Any]]:
        del timeout
        return [
            {"name": "get_order", "inputSchema": {"type": "object"}},
            {"name": "refund_order", "inputSchema": {"type": "object"}},
        ]

    async def fake_record_usage(
        _reporter: Any, *, agent_tokens: int = 0, **_kw: Any
    ) -> None:
        recorded_tokens.append(agent_tokens)

    monkeypatch.setattr(chat_call_runner, "_fetch_mcp_tools", fake_fetch_tools)
    monkeypatch.setattr(chat_call_runner, "_record_text_usage", fake_record_usage)
    monkeypatch.setattr(hosted_agent, "_client", lambda: object())

    async def fake_drive(
        target: Any,
        _scenario: Any,
        _contract: Any,
        _bundle_dir: Path,
        **kwargs: Any,
    ) -> Transcript:
        assert isinstance(target, hosted_agent.McpAgent)
        on_exchange = kwargs["on_exchange"]
        on_exchange(Exchange("customer", "Check order 5"))
        target._session = SimpleNamespace(
            call_tool=lambda _name, _args: asyncio.sleep(
                0,
                result=SimpleNamespace(
                    isError=False,
                    content=[SimpleNamespace(type="text", text='{"status":"paid"}')],
                ),
            )
        )
        target.tokens = 42
        await target._call("get_order", '{"order_id": 5}', call_id="mcp-ref-1")
        on_exchange(Exchange("agent", "Order 5 is paid."))
        return Transcript(
            exchanges=[
                Exchange("customer", "Check order 5"),
                Exchange("agent", "Order 5 is paid."),
            ]
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_drive)
    runner = chat_call_runner.HostedChatCallRunner(_UploadStub(), context)
    outcome = asyncio.run(
        runner.run(SimpleNamespace(scenario_key="mcp-ref", scenario_id="sc-1"), runtime)
    )
    assert outcome.turns == 2
    assert recorded_tokens == [42]
    assert any(n.get("mcp_driver") == "reference_host" for n in outcome.notices)
    assert [ev["turn"] for ev in emitted] == [0, 1, 2, 3]
    assert emitted[1]["tool_calls"][0]["id"] == "mcp-ref-1"
    assert emitted[1]["tool_calls"][0]["status"] == "pending"
    assert emitted[2]["tool_calls"][0]["id"] == "mcp-ref-1"
    assert emitted[2]["tool_calls"][0]["status"] == "ok"
    assert emitted[2]["tool_calls"][0]["result_preview"] == '{"status":"paid"}'


# ---------------------------------------------------------------------------
# 6. T23 safety: redact-before-truncate, <=100 tools, <=32 KB, error isolation
# ---------------------------------------------------------------------------


def test_t23_redacts_full_declared_secrets_before_truncation_on_tool_calls_and_handoffs(
    tmp_path: Path,
) -> None:
    # Secret known ONLY to parent OutboundAdapter (`extra_secret_values`), NOT worker/emitter.
    secret = "SUPERSECRET_BOUNDARY_TOKEN_" + ("9" * 1200) + "_END"
    secret_prefix = "SUPERSECRET_"
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport, extra_secret_values=(secret,))
    trace = tmp_path / "agent-tool-calls.jsonl"

    # Place the declared secret straddling EVERY contract cut boundary:
    # id (128), name (255), participant/handoff (120), args_preview/result_preview (500).
    straddle_id = ("i" * 116) + secret + ("z" * 40)
    straddle_name = ("n" * 243) + secret + ("z" * 40)
    straddle_worker = ("W" * 108) + secret + ("z" * 40)
    straddle_target = ("T" * 108) + secret + ("z" * 40)
    straddle_args = ("a" * 475) + secret + ("z" * 120)
    straddle_result = ("r" * 480) + secret + ("z" * 120)

    _append_jsonl(
        trace,
        {
            "name": straddle_name,
            "call_id": straddle_id,
            "arguments": straddle_args,
            "output": straddle_result,
            "is_error": False,
            "at": 10.0,
            "ended_at": 10.05,
            "source": "otel",
            "agent_key": straddle_worker,
            "agent_role": straddle_worker,
            "delegated_to": straddle_target,
        },
    )

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="t23-boundary__t1",
            emit=adapter.scenario_turn,
            agent_name="Coordinator",
            secret_values=(),  # worker does NOT know parent-only declared secret
            trace_tailer=CompositeToolTraceTailer.from_runtime(
                _file_runtime(trace), agent_name="Coordinator"
            ),
            poll_interval_seconds=None,
        )
        await emitter.poll_trace_once()
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(turns) == 1
    payload = turns[0]
    ScenarioTurnPayload.model_validate(payload)
    assert len(canonical_bytes(payload)) <= EVENT_PAYLOAD_MAX_BYTES
    assert payload["truncated"] is True

    # Verify zero secret prefix leakage across the entire serialized payload!
    wire_json = json.dumps(payload)
    assert secret not in wire_json
    assert secret_prefix not in wire_json

    tc = payload["tool_calls"][0]
    assert len(tc["id"]) <= SCENARIO_TURN_TOOL_ID_MAX_CHARS
    assert len(tc["name"]) <= SCENARIO_TURN_TOOL_NAME_MAX_CHARS
    assert len(tc["args_preview"]) <= SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS
    assert len(tc["result_preview"]) <= SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS
    assert "***" in tc["id"]
    assert "***" in tc["name"]
    assert "***" in tc["args_preview"]
    assert "***" in tc["result_preview"]
    assert len(payload["participant"]) <= SCENARIO_TURN_PARTICIPANT_MAX_CHARS
    assert payload["handoff"] is not None
    assert len(payload["handoff"]["from"]) <= SCENARIO_TURN_PARTICIPANT_MAX_CHARS
    assert len(payload["handoff"]["to"]) <= SCENARIO_TURN_PARTICIPANT_MAX_CHARS
    assert "***" in payload["handoff"]["from"]
    assert "***" in payload["handoff"]["to"]


def test_t23_caps_over_100_tool_calls_and_32kb_payload_on_trace_burst(tmp_path: Path) -> None:
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport)
    trace = tmp_path / "agent-tool-calls.jsonl"

    records = [
        {
            "name": f"burst_tool_{idx}",
            "call_id": f"burst-{idx}",
            "arguments": {"blob": "x" * 2000},
            "output": {"blob": "y" * 2000},
            "is_error": False,
            "at": 100.0 + idx * 0.01,
            "ended_at": 100.0 + idx * 0.01 + 0.005,
        }
        for idx in range(130)
    ]
    _append_jsonl(trace, *records)

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="t23-burst__t1",
            emit=adapter.scenario_turn,
            agent_name="Agent",
            trace_tailer=CompositeToolTraceTailer.from_runtime(
                _file_runtime(trace), agent_name="Agent"
            ),
            poll_interval_seconds=None,
        )
        await emitter.poll_trace_once()
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(turns) >= 2  # 130 calls grouped into <=100 per turn
    for payload in turns:
        ScenarioTurnPayload.model_validate(payload)
        assert len(payload["tool_calls"]) <= SCENARIO_TURN_MAX_TOOL_CALLS
        assert len(canonical_bytes(payload)) <= EVENT_PAYLOAD_MAX_BYTES


def test_best_effort_error_isolation_never_fails_trial_on_corrupt_trace_or_emit_failure(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "corrupt.jsonl"
    trace.write_bytes(b"\xff\xfe{bad\n" + b'{"name":"ok_tool","arguments":{},"output":"ok"}\n')
    attempts = 0

    async def flaky_emit(_payload: Mapping[str, Any]) -> None:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("transient emit boom")

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="best-effort__t1",
            emit=flaky_emit,
            agent_name="Agent",
            trace_tailer=CompositeToolTraceTailer.from_runtime(
                _file_runtime(trace), agent_name="Agent"
            ),
            poll_interval_seconds=None,
        )
        await emitter.poll_trace_once()
        emitter.on_exchange(Exchange("agent", "Still succeeded"))
        await emitter.drain()

        coordinator = VoiceTurnTraceCoordinator(
            scenario_key="best-effort-voice__t1",
            emit=flaky_emit,
            trace_tailer=CompositeToolTraceTailer(
                file_tailer=FileToolTraceTailer(trace, agent_name="Voice Agent")
            ),
            poll_interval_seconds=None,
        )
        await coordinator.poll_once()
        await coordinator.stop_and_drain(skip_final_poll=True)

    asyncio.run(exercise())
    assert attempts >= 3


def test_t23_hundred_trace_calls_with_long_declared_secret_crossing_boundaries(
    tmp_path: Path,
) -> None:
    """100 trace tool calls + a 1200-char parent-only declared secret crossing preview/metadata cuts."""
    secret = "DECLARECREDS_" + ("Q" * 1200) + "_TAIL"
    secret_prefix = "DECLARECREDS_"
    transport = _RecordingTransport()
    adapter = _build_adapter(tmp_path, transport, extra_secret_values=(secret,))
    trace = tmp_path / "agent-tool-calls.jsonl"

    records = [
        {
            "name": f"tool_{idx}" if idx < 99 else ("m" * 245) + secret + ("z" * 20),
            "call_id": f"id-{idx}" if idx < 99 else ("k" * 118) + secret + ("z" * 20),
            "arguments": {"p": ("a" * 410) + secret + ("b" * 30)} if idx == 50 else {"i": idx},
            "output": ("r" * 410) + secret + ("s" * 30) if idx == 50 else "ok",
            "is_error": False,
            "at": 200.0 + idx * 0.01,
            "ended_at": 200.0 + idx * 0.01 + 0.005,
        }
        for idx in range(100)
    ]
    _append_jsonl(trace, *records)

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="t23-100-secret__t1",
            emit=adapter.scenario_turn,
            agent_name="Agent",
            secret_values=(),
            trace_tailer=CompositeToolTraceTailer.from_runtime(
                _file_runtime(trace), agent_name="Agent"
            ),
            poll_interval_seconds=None,
        )
        await emitter.poll_trace_once()
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    turns = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(turns) == 1
    payload = turns[0]
    ScenarioTurnPayload.model_validate(payload)
    assert len(canonical_bytes(payload)) <= EVENT_PAYLOAD_MAX_BYTES
    wire_json = json.dumps(payload)
    assert secret not in wire_json
    assert secret_prefix not in wire_json


def test_world_mcp_build_app_records_live_trace_with_latency_on_real_mcp_call(
    tmp_path: Path,
) -> None:
    """Exercise real `world_mcp.build_app` MCP JSON-RPC `tools/call` -> JSONL trace -> tailer."""
    from starlette.testclient import TestClient

    trace = tmp_path / "world-mcp.jsonl"
    callbacks: list[dict[str, Any]] = []

    class _FakeWorldTools:
        def tools(self) -> list[Any]:
            return [
                SimpleNamespace(
                    name="lookup_customer",
                    description="Look up a customer",
                    parameters={"type": "object", "properties": {"id": {"type": "string"}}},
                )
            ]

        def call(self, name: str, arguments: dict[str, Any]) -> Any:
            if arguments.get("id") == "bad":
                return SimpleNamespace(status="refused", content="", error="customer_not_found")
            return SimpleNamespace(
                status="ok",
                content=json.dumps({"tool": name, "id": arguments["id"], "tier": "pro"}),
                error=None,
            )

        def close(self) -> None:
            pass

    app = world_mcp.build_app(
        _FakeWorldTools(),  # type: ignore[arg-type]
        trace_path=trace,
        on_tool_call=callbacks.append,
    )
    tailer = FileToolTraceTailer(trace, agent_name="MCP Client")
    headers = {"Accept": "application/json, text/event-stream"}

    with TestClient(app) as client:
        ok_resp = client.post(
            world_mcp.MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "lookup_customer", "arguments": {"id": "C-42"}},
            },
        )
        assert ok_resp.status_code == 200
        # Live incremental poll right after first MCP call succeeds!
        first_events = tailer.poll()
        assert len(first_events) == 1
        assert first_events[0].name == "lookup_customer"
        assert first_events[0].status is ScenarioTurnToolCallStatus.OK
        assert first_events[0].latency_ms is not None and first_events[0].latency_ms >= 0
        assert first_events[0].arguments == {"id": "C-42"}

        err_resp = client.post(
            world_mcp.MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "lookup_customer", "arguments": {"id": "bad"}},
            },
        )
        assert err_resp.status_code == 200
        second_events = tailer.poll()
        assert len(second_events) == 1
        assert second_events[0].status is ScenarioTurnToolCallStatus.ERROR
        assert second_events[0].error == "customer_not_found"

    assert len(callbacks) == 2


def test_db_tailer_min_at_isolates_pre_trial_rows_when_table_not_cleared() -> None:
    """When Postgres `_alk_tool_trace` retains rows from an earlier trial, `min_at` skips
    stale rows while still advancing the monotonic row cursor so they are never re-read."""
    rows = [
        {
            "id": 1,
            "name": "old_trial_lookup",
            "arguments": {"order_id": "OLD-1"},
            "result": {"ok": True},
            "ok": True,
            "error": None,
            "at": 1700000000.0,
            "outcome": "committed",
            "actor_id": "agent",
            "tool_call_id": "old-call-1",
        },
        {
            "id": 2,
            "name": "current_trial_lookup",
            "arguments": {"order_id": "NEW-2"},
            "result": {"status": "shipped"},
            "ok": True,
            "error": None,
            "at": 1700000105.5,
            "outcome": "committed",
            "actor_id": "agent",
            "tool_call_id": "new-call-2",
        },
    ]
    seen_cursors: list[int] = []

    def reader(after_id: int) -> list[dict[str, Any]]:
        seen_cursors.append(after_id)
        return [row for row in rows if row["id"] > after_id]

    tailer = DbToolTraceTailer(
        row_reader=reader,
        agent_name="Support Agent",
        min_at=1700000100.0,
    )
    first_batch = tailer.poll()
    assert [event.call_id for event in first_batch] == ["new-call-2"]
    assert first_batch[0].name == "current_trial_lookup"
    assert seen_cursors == [0]

    # Subsequent poll starts strictly after id=2 (does not re-scan id=1 or id=2).
    assert tailer.poll() == []
    assert seen_cursors == [0, 2]


def test_voice_coordinator_suppresses_stale_or_duplicate_room_tool_after_live_poll(
    tmp_path: Path,
) -> None:
    """If live trace polling already emitted a completed tool call before LiveKit's spoken turn
    arrives, `on_voice_turn` strips duplicate or stale `pending` room-packet copies while still
    allowing `pending -> ok` upgrades and brand-new room-only calls."""
    async def _run() -> None:
        trace = tmp_path / "voice-dedup.jsonl"

        emitted: list[dict[str, Any]] = []
        clock = [10.0]

        async def capture(payload: dict[str, Any]) -> None:
            emitted.append(dict(payload))

        tailer = CompositeToolTraceTailer(
            file_tailer=FileToolTraceTailer(trace, agent_name="Voice Coordinator")
        )
        coordinator = VoiceTurnTraceCoordinator(
            scenario_key="voice-dedup",
            emit=capture,
            trace_tailer=tailer,
            monotonic_clock=lambda: clock[0],
            poll_interval_seconds=None,
        )

        # 1. Live poll observes `call-done` already completed (ok) AND `call-pending` still running.
        trace.write_text(
            json.dumps(
                {
                    "event_id": "call-done",
                    "name": "lookup_policy",
                    "input": {"policy_id": "P-1"},
                    "output": {"active": True},
                    "ok": True,
                    "at": 10.2,
                    "ended_at": 10.35,
                }
            )
            + "\n"
            + json.dumps(
                {
                    "event_id": "call-pending",
                    "name": "verify_identity",
                    "input": {"customer": "C-9"},
                    "opened": True,
                    "at": 10.4,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        clock[0] = 10.5
        await coordinator.poll_once()
        assert len(emitted) == 1
        assert [c["id"] for c in emitted[0]["tool_calls"]] == ["call-done", "call-pending"]
        assert [c["status"] for c in emitted[0]["tool_calls"]] == ["ok", "pending"]

        # 2. Spoken turn arrives with:
        #    - stale `pending` copy of `call-done` (must be suppressed!)
        #    - completed `ok` upgrade for `call-pending` (must pass through!)
        #    - brand-new room-only `call-room-only` (must pass through!)
        clock[0] = 11.2
        await coordinator.on_voice_turn(
            {
                "scenario_key": "voice-dedup",
                "role": "agent",
                "participant": "Voice Coordinator",
                "text": "Your policy is active and your identity is verified.",
                "start_ms": 500,
                "end_ms": 1200,
                "tool_calls": [
                    {"id": "call-done", "name": "lookup_policy", "status": "pending"},
                    {"id": "call-pending", "name": "verify_identity", "status": "ok", "latency_ms": 210},
                    {"id": "call-room-only", "name": "check_quota", "status": "ok", "latency_ms": 45},
                ],
            }
        )
        assert len(emitted) == 2
        spoken = emitted[1]
        assert spoken["turn"] == 1
        assert [c["id"] for c in spoken["tool_calls"]] == ["call-pending", "call-room-only"]
        assert [c["status"] for c in spoken["tool_calls"]] == ["ok", "ok"]

        # 3. Late trace flush of `call-room-only` (already emitted by room turn) must NOT re-emit!
        with trace.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "event_id": "call-room-only",
                        "name": "check_quota",
                        "input": {},
                        "output": {"remaining": 5},
                        "ok": True,
                        "at": 11.1,
                        "ended_at": 11.145,
                    }
                )
                + "\n"
            )
        clock[0] = 11.5
        await coordinator.poll_once()
        assert len(emitted) == 2

        # 4. Another spoken turn carrying ONLY already-emitted `call-done` has `tool_calls` stripped cleanly.
        clock[0] = 12.0
        await coordinator.on_voice_turn(
            {
                "scenario_key": "voice-dedup",
                "role": "agent",
                "participant": "Voice Coordinator",
                "text": "Anything else I can help with?",
                "start_ms": 1500,
                "end_ms": 2000,
                "tool_calls": [
                    {"id": "call-done", "name": "lookup_policy", "status": "ok"},
                ],
            }
        )
        assert len(emitted) == 3
        assert "tool_calls" not in emitted[2]
        assert emitted[2]["text"] == "Anything else I can help with?"

    asyncio.run(_run())


def test_merge_tool_calls_preserves_distinct_explicit_ids_with_identical_args_and_dedups_unidentified() -> None:
    """Two repeated identical tool calls with distinct explicit IDs (`call-a`, `call-b`) must
    both be preserved across voice and chat merging; signature fallback applies only when at
    least one observation lacks a reliable explicit ID."""
    from fi.alk.harness.tool_trace_stream import merge_voice_turn_tool_calls

    existing_explicit = [
        {
            "id": "call-a",
            "name": "lookup_order",
            "status": "ok",
            "latency_ms": 12,
            "args_preview": '{"order_id": "ORD-1"}',
            "result_preview": '{"status": "open"}',
        }
    ]
    trace_distinct = [
        LiveTraceEvent(
            call_id="call-b",
            name="lookup_order",
            status=ScenarioTurnToolCallStatus.OK,
            latency_ms=15,
            arguments={"order_id": "ORD-1"},
            result={"status": "open"},
            role=ScenarioTurnRole.AGENT,
            participant="Coordinator",
            explicit_id=True,
        )
    ]
    merged, truncated = merge_voice_turn_tool_calls(
        existing_explicit, trace_distinct, secret_values=()
    )
    assert not truncated
    assert [entry["id"] for entry in merged] == ["call-a", "call-b"]

    # Two identical explicit-ID trace calls with no prior calls both survive.
    trace_two = [
        LiveTraceEvent(
            call_id="call-a",
            name="lookup_order",
            status=ScenarioTurnToolCallStatus.OK,
            arguments={"order_id": "ORD-1"},
            result={"status": "open"},
            explicit_id=True,
        ),
        LiveTraceEvent(
            call_id="call-b",
            name="lookup_order",
            status=ScenarioTurnToolCallStatus.OK,
            arguments={"order_id": "ORD-1"},
            result={"status": "open"},
            explicit_id=True,
        ),
    ]
    merged_two, _ = merge_voice_turn_tool_calls([], trace_two, secret_values=())
    assert [entry["id"] for entry in merged_two] == ["call-a", "call-b"]

    # Same explicit ID upgrades pending -> ok without duplicating.
    merged_upgrade, _ = merge_voice_turn_tool_calls(
        [
            {
                "id": "call-a",
                "name": "lookup_order",
                "status": "pending",
                "args_preview": '{"order_id": "ORD-1"}',
            }
        ],
        [
            LiveTraceEvent(
                call_id="call-a",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                latency_ms=42,
                arguments={"order_id": "ORD-1"},
                result={"status": "shipped"},
                explicit_id=True,
            )
        ],
        secret_values=(),
    )
    assert len(merged_upgrade) == 1
    assert merged_upgrade[0]["id"] == "call-a"
    assert merged_upgrade[0]["status"] == "ok"

    # Signature fallback deduplicates an ID-less trace duplicate against an explicit existing call,
    # while a second ID-less trace call is NOT collapsed against the first.
    merged_unidentified, _ = merge_voice_turn_tool_calls(
        existing_explicit,
        [
            LiveTraceEvent(
                call_id="trace-1",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "open"},
                explicit_id=False,
            ),
            LiveTraceEvent(
                call_id="trace-2",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "open"},
                explicit_id=False,
            ),
        ],
        secret_values=(),
    )
    assert [entry["id"] for entry in merged_unidentified] == ["call-a", "trace-2"]

    # Synthetic existing call (`call-0-0`) matches at most one explicit trace call, preserving the second.
    merged_synthetic, _ = merge_voice_turn_tool_calls(
        [
            {
                "id": "call-0-0",
                "name": "lookup_order",
                "status": "ok",
                "args_preview": '{"order_id": "ORD-1"}',
            }
        ],
        trace_two,
        secret_values=(),
    )
    assert [entry["id"] for entry in merged_synthetic] == ["call-0-0", "call-b"]

    # Explicit-ID duplicate retires existing `call-a`'s signature slot so a subsequent distinct
    # ID-less trace call with identical name/args/status is preserved (strictly 1-to-1).
    merged_retire_dup, _ = merge_voice_turn_tool_calls(
        existing_explicit,
        [
            LiveTraceEvent(
                call_id="call-a",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "open"},
                explicit_id=True,
            ),
            LiveTraceEvent(
                call_id="trace-2",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "open"},
                explicit_id=False,
            ),
        ],
        secret_values=(),
    )
    assert [entry["id"] for entry in merged_retire_dup] == ["call-a", "trace-2"]

    # Pending -> ok explicit-ID upgrade also retires existing `call-a`'s signature slot so neither
    # a distinct ID-less pending call nor a distinct ID-less ok call is swallowed afterward.
    merged_retire_upgrade, _ = merge_voice_turn_tool_calls(
        [
            {
                "id": "call-a",
                "name": "lookup_order",
                "status": "pending",
                "args_preview": '{"order_id": "ORD-1"}',
            }
        ],
        [
            LiveTraceEvent(
                call_id="call-a",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                latency_ms=35,
                arguments={"order_id": "ORD-1"},
                result={"status": "shipped"},
                explicit_id=True,
            ),
            LiveTraceEvent(
                call_id="trace-pend",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.PENDING,
                arguments={"order_id": "ORD-1"},
                explicit_id=False,
            ),
            LiveTraceEvent(
                call_id="trace-ok",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "shipped"},
                explicit_id=False,
            ),
        ],
        secret_values=(),
    )
    assert [(entry["id"], entry["status"]) for entry in merged_retire_upgrade] == [
        ("call-a", "ok"),
        ("trace-pend", "pending"),
        ("trace-ok", "ok"),
    ]

    # Reversed batch order: distinct ID-less `trace-2` arrives BEFORE explicit `call-a` duplicate!
    # Reserving explicit-ID matches first ensures `trace-2` is NOT swallowed by `call-a`'s slot.
    merged_reversed_dup, _ = merge_voice_turn_tool_calls(
        existing_explicit,
        [
            LiveTraceEvent(
                call_id="trace-2",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "open"},
                explicit_id=False,
            ),
            LiveTraceEvent(
                call_id="call-a",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "open"},
                explicit_id=True,
            ),
        ],
        secret_values=(),
    )
    assert [entry["id"] for entry in merged_reversed_dup] == ["call-a", "trace-2"]

    # Reversed batch order for pending -> ok upgrade: ID-less pending/ok arrive BEFORE explicit `call-a`!
    merged_reversed_upgrade, _ = merge_voice_turn_tool_calls(
        [
            {
                "id": "call-a",
                "name": "lookup_order",
                "status": "pending",
                "args_preview": '{"order_id": "ORD-1"}',
            }
        ],
        [
            LiveTraceEvent(
                call_id="trace-pend",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.PENDING,
                arguments={"order_id": "ORD-1"},
                explicit_id=False,
            ),
            LiveTraceEvent(
                call_id="trace-ok",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                arguments={"order_id": "ORD-1"},
                result={"status": "shipped"},
                explicit_id=False,
            ),
            LiveTraceEvent(
                call_id="call-a",
                name="lookup_order",
                status=ScenarioTurnToolCallStatus.OK,
                latency_ms=35,
                arguments={"order_id": "ORD-1"},
                result={"status": "shipped"},
                explicit_id=True,
            ),
        ],
        secret_values=(),
    )
    assert [(entry["id"], entry["status"]) for entry in merged_reversed_upgrade] == [
        ("call-a", "ok"),
        ("trace-pend", "pending"),
        ("trace-ok", "ok"),
    ]


def test_chat_deduplicates_explicit_ids_in_both_arrival_orders_and_preserves_pending_to_terminal(
    tmp_path: Path,
) -> None:
    """Chat emitter tracks emitted explicit IDs and statuses bidirectionally across both
    `on_exchange` (`world_calls`) and `emit_trace_events`, suppressing duplicate terminal
    observations in either arrival order while preserving `pending -> terminal` transitions."""
    trace = tmp_path / "chat-bidir.jsonl"
    clock = _StepClock(10.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    world_calls: list[Any] = []
    tailer = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace, agent_name="Support Agent")
    )

    async def _run() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="chat-bidir",
            emit=capture,
            agent_name="Support Agent",
            world_calls=world_calls,
            monotonic_clock=clock,
            trace_tailer=tailer,
            poll_interval_seconds=None,
        )

        # --- Arrival Order A: `world_calls` arrives on `on_exchange` BEFORE trace arrives ---
        world_calls.append(
            SimpleNamespace(
                name="check_balance",
                arguments={"acct": "A-1"},
                result={"balance": 500},
                ok=True,
                error="",
                at=10.1,
                ended_at=10.2,
                runtime_ids={"call_id": "call-ex-first"},
            )
        )
        world_calls.append(
            SimpleNamespace(
                name="hold_funds",
                arguments={"acct": "A-1"},
                result=None,
                ok=None,  # pending!
                error="",
                at=10.2,
                ended_at=0.0,
                runtime_ids={"call_id": "call-pend-ex"},
            )
        )
        clock.advance(0.25)
        emitter.on_exchange(Exchange("agent", "Checking your account now."))
        await emitter._queue.join()
        assert len(emitted) == 1
        assert [(c["id"], c["status"]) for c in emitted[0]["tool_calls"]] == [
            ("call-ex-first", "ok"),
            ("call-pend-ex", "pending"),
        ]

        # Late trace lines arrive after the exchange:
        # - `call-ex-first` terminal duplicate -> MUST be suppressed!
        # - `call-ex-first` stale pending -> MUST be suppressed!
        # - `call-pend-ex` terminal upgrade (ok) -> MUST be emitted!
        emitter.emit_trace_events(
            (
                LiveTraceEvent(
                    call_id="call-ex-first",
                    name="check_balance",
                    status=ScenarioTurnToolCallStatus.OK,
                    arguments={"acct": "A-1"},
                    result={"balance": 500},
                    explicit_id=True,
                ),
                LiveTraceEvent(
                    call_id="call-ex-first",
                    name="check_balance",
                    status=ScenarioTurnToolCallStatus.PENDING,
                    arguments={"acct": "A-1"},
                    explicit_id=True,
                ),
                LiveTraceEvent(
                    call_id="call-pend-ex",
                    name="hold_funds",
                    status=ScenarioTurnToolCallStatus.OK,
                    latency_ms=140,
                    arguments={"acct": "A-1"},
                    result={"held": True},
                    explicit_id=True,
                ),
            )
        )
        await emitter._queue.join()
        assert len(emitted) == 2
        assert [(c["id"], c["status"]) for c in emitted[1]["tool_calls"]] == [
            ("call-pend-ex", "ok"),
        ]

        # Duplicate terminal observation for `call-pend-ex` is now suppressed too.
        emitter.emit_trace_events(
            (
                LiveTraceEvent(
                    call_id="call-pend-ex",
                    name="hold_funds",
                    status=ScenarioTurnToolCallStatus.OK,
                    arguments={"acct": "A-1"},
                    explicit_id=True,
                ),
            )
        )
        await emitter._queue.join()
        assert len(emitted) == 2

        # --- Arrival Order B: trace arrives BEFORE `world_calls` ---
        _append_jsonl(
            trace,
            {
                "event_id": "call-tr-done",
                "name": "fetch_tier",
                "input": {"acct": "A-1"},
                "output": {"tier": "gold"},
                "ok": True,
                "at": 10.5,
                "ended_at": 10.6,
            },
        )
        _append_jsonl(
            trace,
            {
                "event_id": "call-tr-pend",
                "name": "apply_credit",
                "input": {"amount": 25},
                "opened": True,
                "at": 10.6,
            },
        )
        clock.advance(0.4)
        await emitter.poll_trace_once()
        await emitter._queue.join()
        assert len(emitted) == 3
        assert [(c["id"], c["status"]) for c in emitted[2]["tool_calls"]] == [
            ("call-tr-done", "ok"),
            ("call-tr-pend", "pending"),
        ]

        # Duplicate pending for `call-tr-pend` is suppressed.
        emitter.emit_trace_events(
            (
                LiveTraceEvent(
                    call_id="call-tr-pend",
                    name="apply_credit",
                    status=ScenarioTurnToolCallStatus.PENDING,
                    arguments={"amount": 25},
                    explicit_id=True,
                ),
            )
        )
        await emitter._queue.join()
        assert len(emitted) == 3

        # Now `world_calls` receives both `call-tr-done` (duplicate ok -> suppress!)
        # and `call-tr-pend` (pending -> error upgrade -> emit!).
        world_calls.append(
            SimpleNamespace(
                name="fetch_tier",
                arguments={"acct": "A-1"},
                result={"tier": "gold"},
                ok=True,
                error="",
                at=10.5,
                ended_at=10.6,
                runtime_ids={"call_id": "call-tr-done"},
            )
        )
        world_calls.append(
            SimpleNamespace(
                name="apply_credit",
                arguments={"amount": 25},
                result=None,
                ok=False,
                error="limit_exceeded",
                at=10.6,
                ended_at=10.7,
                runtime_ids={"call_id": "call-tr-pend"},
            )
        )
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "The credit could not be applied."))
        await emitter._queue.join()
        assert len(emitted) == 4
        assert [(c["id"], c["status"]) for c in emitted[3]["tool_calls"]] == [
            ("call-tr-pend", "error"),
        ]

        # Late trace completion for `call-tr-pend` must NOT re-emit now that exchange finalized it.
        _append_jsonl(
            trace,
            {
                "event_id": "call-tr-pend",
                "name": "apply_credit",
                "input": {"amount": 25},
                "output": None,
                "ok": False,
                "error": "limit_exceeded",
                "at": 10.6,
                "ended_at": 10.7,
            },
        )
        await emitter.poll_trace_once()
        await emitter.drain()
        assert len(emitted) == 4

    asyncio.run(_run())


def test_composite_tailer_preserves_distinct_explicit_ids_at_same_ms_and_matches_unidentified_one_to_one(
    tmp_path: Path,
) -> None:
    """File `call-a` and DB `call-b` with identical name/args/status rounding to the exact same
    millisecond must BOTH be preserved (and `call-b` must not be poisoned in `_seen_explicit_status`).
    Signature fallback applies strictly 1-to-1 when at least one side lacks a reliable explicit ID."""
    trace = tmp_path / "composite-identity.jsonl"
    _append_jsonl(
        trace,
        {
            "event_id": "call-a",
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-1"},
            "output": {"status": "open"},
            "ok": True,
            "at": 100.0001,
            "ended_at": 100.05,
        },
    )
    db_rows: list[dict[str, Any]] = [
        {
            "id": 1,
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-1"},
            "result": {"status": "open"},
            "ok": True,
            "error": "",
            "at": 100.0002,  # rounds to same millisecond 100000 as 100.0001!
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": "call-b",
        }
    ]
    tailer = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace, agent_name="Coordinator"),
        db_tailer=DbToolTraceTailer(
            agent_name="Coordinator",
            row_reader=lambda after_id: [r for r in db_rows if r["id"] > after_id],
        ),
    )

    first = tailer.poll()
    assert [(e.call_id, e.source) for e in first] == [
        ("call-a", TraceSource.FILE),
        ("call-b", TraceSource.DB),
    ]
    assert first[0].arguments == {"order_id": "ORD-1"}
    assert first[1].arguments == {"order_id": "ORD-1"}
    assert first[0].status == first[1].status == ScenarioTurnToolCallStatus.OK

    # Same explicit ID `call-c` upgrading pending (file) -> ok (DB) at same ms passes through;
    # duplicate terminal `call-c` (ok) is suppressed.
    _append_jsonl(
        trace,
        {
            "event_id": "call-c",
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-2"},
            "opened": True,
            "at": 150.0001,
        },
    )
    db_rows.append(
        {
            "id": 2,
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-2"},
            "result": {"status": "shipped"},
            "ok": True,
            "error": "",
            "at": 150.0002,
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": "call-c",
        }
    )
    second = tailer.poll()
    assert [(e.call_id, e.status) for e in second] == [
        ("call-c", ScenarioTurnToolCallStatus.PENDING),
        ("call-c", ScenarioTurnToolCallStatus.OK),
    ]

    # 1-to-1 unidentified cross-source matching: 2 ID-less file lines + 3 DB rows at same ms ->
    # first 2 DB rows match the 2 file lines 1-to-1 and are deduplicated, 3rd DB row is preserved!
    for _ in range(2):
        _append_jsonl(
            trace,
            {
                "name": "sql_lookup",
                "arguments": {"id": 42},
                "output": [{"name": "Alice"}],
                "is_error": False,
                "error": None,
                "at": 200.5,
            },
        )
    for row_id in (3, 4, 5):
        db_rows.append(
            {
                "id": row_id,
                "name": "sql_lookup",
                "arguments": {"id": 42},
                "result": [{"name": "Alice"}],
                "ok": True,
                "error": "",
                "at": 200.5,
                "actor_id": "agent",
                "outcome": "committed",
            }
        )
    third = tailer.poll()
    assert len(third) == 3
    assert [e.source for e in third] == [TraceSource.FILE, TraceSource.FILE, TraceSource.DB]
    assert third[2].call_id == "db-5"

    # Reverse arrival order (DB first, then 2 ID-less file lines at same ms):
    # 1st file line matches DB row 6 1-to-1; 2nd file line is preserved!
    db_rows.append(
        {
            "id": 6,
            "name": "sql_lookup",
            "arguments": {"id": 99},
            "result": [{"name": "Bob"}],
            "ok": True,
            "error": "",
            "at": 300.25,
            "actor_id": "agent",
            "outcome": "committed",
        }
    )
    fourth = tailer.poll()
    assert [e.call_id for e in fourth] == ["db-6"]

    for _ in range(2):
        _append_jsonl(
            trace,
            {
                "name": "sql_lookup",
                "arguments": {"id": 99},
                "output": [{"name": "Bob"}],
                "is_error": False,
                "error": None,
                "at": 300.25,
            },
        )
    fifth = tailer.poll()
    assert len(fifth) == 1
    assert fifth[0].source is TraceSource.FILE


def test_composite_tailer_explicit_id_match_retires_signature_for_subsequent_idless_calls(
    tmp_path: Path,
) -> None:
    """Matching an explicit ID across sources must retire that call's unmatched signature slot so
    a distinct ID-less call with the same name, arguments, status, and millisecond is NOT dropped.
    Verified in both directions (DB->FILE and FILE->DB) and across pending->ok upgrades."""
    # Direction 1: DB `call-a` -> FILE `call-a` duplicate -> distinct ID-less FILE call at same ms.
    trace_1 = tmp_path / "dir1.jsonl"
    db_rows_1: list[dict[str, Any]] = [
        {
            "id": 1,
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-1"},
            "result": {"status": "open"},
            "ok": True,
            "error": "",
            "at": 100.0001,
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": "call-a",
        }
    ]
    tailer_1 = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace_1, agent_name="Coordinator"),
        db_tailer=DbToolTraceTailer(
            agent_name="Coordinator",
            row_reader=lambda after_id: [r for r in db_rows_1 if r["id"] > after_id],
        ),
    )
    first_1 = tailer_1.poll()
    assert [(e.call_id, e.source) for e in first_1] == [("call-a", TraceSource.DB)]

    # FILE emits duplicate `call-a` AND a distinct ID-less `lookup_order` with identical args & ms.
    _append_jsonl(
        trace_1,
        {
            "event_id": "call-a",
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-1"},
            "output": {"status": "open"},
            "ok": True,
            "at": 100.0002,
        },
    )
    _append_jsonl(
        trace_1,
        {
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-1"},
            "output": {"status": "open"},
            "ok": True,
            "at": 100.0002,
        },
    )
    second_1 = tailer_1.poll()
    assert len(second_1) == 1
    assert second_1[0].source is TraceSource.FILE
    assert second_1[0].explicit_id is False
    assert second_1[0].arguments == {"order_id": "ORD-1"}

    # Direction 2 (reverse): FILE `call-b` -> DB `call-b` duplicate -> distinct ID-less DB call.
    trace_2 = tmp_path / "dir2.jsonl"
    _append_jsonl(
        trace_2,
        {
            "event_id": "call-b",
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-2"},
            "output": {"status": "paid"},
            "ok": True,
            "at": 200.0001,
        },
    )
    db_rows_2: list[dict[str, Any]] = []
    tailer_2 = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace_2, agent_name="Coordinator"),
        db_tailer=DbToolTraceTailer(
            agent_name="Coordinator",
            row_reader=lambda after_id: [
                r for r in db_rows_2 if (r.get("id") or 9999) > after_id
            ],
        ),
    )
    first_2 = tailer_2.poll()
    assert [(e.call_id, e.source) for e in first_2] == [("call-b", TraceSource.FILE)]

    # DB emits duplicate `call-b` plus a distinct ID-less DB row (no id/tool_call_id/action_id).
    db_rows_2.extend(
        [
            {
                "id": 1,
                "name": "lookup_order",
                "arguments": {"order_id": "ORD-2"},
                "result": {"status": "paid"},
                "ok": True,
                "error": "",
                "at": 200.0002,
                "actor_id": "agent",
                "outcome": "committed",
                "tool_call_id": "call-b",
            },
            {
                "id": None,
                "name": "lookup_order",
                "arguments": {"order_id": "ORD-2"},
                "result": {"status": "paid"},
                "ok": True,
                "error": "",
                "at": 200.0002,
                "actor_id": "agent",
                "outcome": "committed",
            },
        ]
    )
    second_2 = tailer_2.poll()
    assert len(second_2) == 1
    assert second_2[0].source is TraceSource.DB
    assert second_2[0].explicit_id is False
    assert second_2[0].arguments == {"order_id": "ORD-2"}

    # Direction 3: Cross-source `pending` (FILE) -> `ok` (DB) upgrade for `call-c` must NOT leave
    # an open signature slot that swallows a subsequent distinct ID-less FILE `ok` call.
    trace_3 = tmp_path / "dir3.jsonl"
    _append_jsonl(
        trace_3,
        {
            "event_id": "call-c",
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-3"},
            "opened": True,
            "at": 300.0001,
        },
    )
    db_rows_3: list[dict[str, Any]] = [
        {
            "id": 1,
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-3"},
            "result": {"status": "shipped"},
            "ok": True,
            "error": "",
            "at": 300.0002,
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": "call-c",
        }
    ]
    tailer_3 = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace_3, agent_name="Coordinator"),
        db_tailer=DbToolTraceTailer(
            agent_name="Coordinator",
            row_reader=lambda after_id: [r for r in db_rows_3 if r["id"] > after_id],
        ),
    )
    first_3 = tailer_3.poll()
    assert [(e.call_id, e.status) for e in first_3] == [
        ("call-c", ScenarioTurnToolCallStatus.PENDING),
        ("call-c", ScenarioTurnToolCallStatus.OK),
    ]
    _append_jsonl(
        trace_3,
        {
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-3"},
            "output": {"status": "shipped"},
            "ok": True,
            "at": 300.0002,
        },
    )
    second_3 = tailer_3.poll()
    assert len(second_3) == 1
    assert second_3[0].source is TraceSource.FILE
    assert second_3[0].explicit_id is False

    # Direction 4 (reversed same-batch order): DB `call-d` first, then FILE batch contains
    # distinct ID-less call BEFORE explicit `call-d` duplicate -> ID-less call still survives!
    trace_4 = tmp_path / "dir4.jsonl"
    db_rows_4: list[dict[str, Any]] = [
        {
            "id": 1,
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-4"},
            "result": {"status": "open"},
            "ok": True,
            "error": "",
            "at": 400.0001,
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": "call-d",
        }
    ]
    tailer_4 = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace_4, agent_name="Coordinator"),
        db_tailer=DbToolTraceTailer(
            agent_name="Coordinator",
            row_reader=lambda after_id: [r for r in db_rows_4 if r["id"] > after_id],
        ),
    )
    assert [(e.call_id, e.source) for e in tailer_4.poll()] == [("call-d", TraceSource.DB)]
    _append_jsonl(
        trace_4,
        {
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-4"},
            "output": {"status": "open"},
            "ok": True,
            "at": 400.0002,
        },
    )
    _append_jsonl(
        trace_4,
        {
            "event_id": "call-d",
            "name": "lookup_order",
            "arguments": {"order_id": "ORD-4"},
            "output": {"status": "open"},
            "ok": True,
            "at": 400.0002,
        },
    )
    second_4 = tailer_4.poll()
    assert len(second_4) == 1
    assert second_4[0].source is TraceSource.FILE
    assert second_4[0].explicit_id is False
    assert second_4[0].arguments == {"order_id": "ORD-4"}


def test_db_tailer_catches_out_of_order_commits_beyond_30s_and_beyond_32_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unresolved lower-ID gaps must NEVER be dropped by elapsed time (>30s) or range count
    (>32 open gaps): advancing mocked wall & monotonic clocks beyond 30s or observing even IDs
    2..68 still emits ID 1 exactly once without re-emitting already-seen rows."""
    import time as time_module

    fake_monotonic = [1000.0]
    fake_wall = [1700001000.0]
    monkeypatch.setattr(time_module, "monotonic", lambda: fake_monotonic[0])
    monkeypatch.setattr(time_module, "time", lambda: fake_wall[0])

    visible_rows: dict[int, dict[str, Any]] = {}
    seen_after_ids: list[int] = []

    def make_row(row_id: int, name: str) -> dict[str, Any]:
        return {
            "id": row_id,
            "name": name,
            "arguments": {"seq": row_id},
            "result": {"ok": True},
            "ok": True,
            "error": "",
            "at": 1700000000.0 + row_id,
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": f"tc-{row_id}",
        }

    def reader(after_id: int) -> list[dict[str, Any]]:
        seen_after_ids.append(after_id)
        return [
            visible_rows[row_id]
            for row_id in sorted(visible_rows)
            if row_id > after_id
        ]

    # Part A: Late commit well beyond 30s (advance mocked clocks by +65s with zero real sleeps).
    tailer_long = DbToolTraceTailer(row_reader=reader, agent_name="Coordinator")
    visible_rows[2] = make_row(2, "second_allocated")
    assert [e.call_id for e in tailer_long.poll()] == ["tc-2"]
    for _ in range(5):
        fake_monotonic[0] += 13.0
        fake_wall[0] += 13.0
        assert tailer_long.poll() == []
    assert fake_monotonic[0] - 1000.0 == 65.0
    visible_rows[1] = make_row(1, "late_commit_after_65s")
    assert [e.call_id for e in tailer_long.poll()] == ["tc-1"]
    seen_after_ids.clear()
    assert tailer_long.poll() == []
    assert seen_after_ids == [2]

    # Part B: >32 simultaneous open gaps (even IDs 2, 4, ..., 68 -> 34 open gaps!).
    visible_rows.clear()
    seen_after_ids.clear()
    tailer_many = DbToolTraceTailer(row_reader=reader, agent_name="Coordinator")
    for even_id in range(2, 70, 2):
        visible_rows[even_id] = make_row(even_id, f"even_{even_id}")
    even_batch = tailer_many.poll()
    assert len(even_batch) == 34
    assert [e.call_id for e in even_batch[:2]] == ["tc-2", "tc-4"]
    assert even_batch[-1].call_id == "tc-68"

    # Now commit ID 1 (the very first gap!) and ID 67 (the 34th gap!): BOTH must be emitted!
    visible_rows[1] = make_row(1, "odd_1")
    visible_rows[67] = make_row(67, "odd_67")
    late_batch = tailer_many.poll()
    assert [e.call_id for e in late_batch] == ["tc-1", "tc-67"]

    # Commit all remaining odd IDs 3..65 -> all 32 emitted once, zero duplicates, all gaps close!
    for odd_id in range(3, 67, 2):
        visible_rows[odd_id] = make_row(odd_id, f"odd_{odd_id}")
    remaining_batch = tailer_many.poll()
    assert [e.call_id for e in remaining_batch] == [f"tc-{i}" for i in range(3, 67, 2)]

    # Once every gap has closed, cursor jumps cleanly to high-water 68!
    seen_after_ids.clear()
    assert tailer_many.poll() == []
    assert seen_after_ids == [68]


def test_db_tailer_sql_compacts_over_32_gaps_and_never_starves_forward_rows() -> None:
    """Exercise the real SQL path (`_fetch_rows_from_db`) with a fake psycopg connection:
    (1) <=32 open gaps use explicit disjoint `(id > %s AND id < %s)` clauses plus a separate
        forward query so >200 forward rows never starve;
    (2) >32 open gaps compact into a single bounded `id > %s AND id < %s AND NOT (id = ANY(%s))`
        query without dropping any unresolved gap, capturing ID 1 even after 34 gaps + >200 rows."""
    columns = [
        "id",
        "name",
        "arguments",
        "result",
        "ok",
        "error",
        "at",
        "actor_id",
        "outcome",
        "tool_call_id",
    ]
    table_rows: dict[int, tuple[Any, ...]] = {}
    executed_queries: list[tuple[str, tuple[Any, ...]]] = []

    def insert_row(row_id: int) -> None:
        table_rows[row_id] = (
            row_id,
            f"tool_{row_id}",
            {"n": row_id},
            {"ok": True},
            True,
            "",
            1700000000.0 + row_id,
            "agent",
            "committed",
            f"sql-tc-{row_id}",
        )

    class _FakeCursor:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self.description = [(col,) for col in columns]
            self._rows = rows

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

    class _FakeConnection:
        def execute(self, sql: str, params: tuple[Any, ...]) -> _FakeCursor:
            executed_queries.append((sql, params))
            limit = int(params[-1])
            if "NOT (id = ANY(%s))" in sql:
                min_low, max_high, excluded = int(params[0]), int(params[1]), set(params[2])
                matched = [
                    table_rows[rid]
                    for rid in sorted(table_rows)
                    if min_low < rid < max_high and rid not in excluded
                ][:limit]
                return _FakeCursor(matched)
            if "id > %s AND id < %s" in sql:
                ranges = [
                    (int(params[i]), int(params[i + 1]))
                    for i in range(0, len(params) - 1, 2)
                ]
                matched = [
                    table_rows[rid]
                    for rid in sorted(table_rows)
                    if any(lo < rid < hi for lo, hi in ranges)
                ][:limit]
                return _FakeCursor(matched)
            after_id = int(params[0])
            matched = [
                table_rows[rid] for rid in sorted(table_rows) if rid > after_id
            ][:limit]
            return _FakeCursor(matched)

        def close(self) -> None:
            pass

    tailer = DbToolTraceTailer(
        "postgresql://user:pass@localhost/world",
        agent_name="SQL Agent",
    )
    tailer._connection = _FakeConnection()

    # Poll 1: Even IDs 2, 4, ..., 68 commit -> 34 open gaps (>32!).
    for even_id in range(2, 70, 2):
        insert_row(even_id)
    b1 = tailer.poll()
    assert len(b1) == 34
    assert len(executed_queries) == 1  # initial forward query

    # Poll 2: 220 contiguous forward rows (69..288) commit while ALL 34 odd gaps 1..67 are still open!
    # Gap query MUST use compacted `NOT (id = ANY(%s))` (not dropping gap 1), and forward query
    # MUST advance 69..268 without LIMIT 200 starvation!
    for rid in range(69, 289):
        insert_row(rid)
    executed_queries.clear()
    b2 = tailer.poll()
    assert len(executed_queries) == 2
    gap_sql, gap_params = executed_queries[0]
    assert "NOT (id = ANY(%s))" in gap_sql
    assert gap_params[0] == 0
    assert gap_params[1] == 68
    assert gap_params[2] == list(range(2, 68, 2))
    assert executed_queries[1][1][0] == 68
    assert len(b2) == 200
    assert b2[0].call_id == "sql-tc-69"
    assert b2[-1].call_id == "sql-tc-268"

    # Poll 3: ID 1 finally commits (and remaining 269..288 are polled forward)!
    insert_row(1)
    executed_queries.clear()
    b3 = tailer.poll()
    assert b3[0].call_id == "sql-tc-1"
    assert b3[1].call_id == "sql-tc-269"
    assert b3[-1].call_id == "sql-tc-288"
    assert len(b3) == 21

    # Poll 4: Remaining odd gaps 3..67 commit -> all 33 captured, zero duplicates!
    for odd_id in range(3, 69, 2):
        insert_row(odd_id)
    executed_queries.clear()
    b4 = tailer.poll()
    assert [e.call_id for e in b4] == [f"sql-tc-{i}" for i in range(3, 69, 2)]

    # Poll 5: All gaps closed -> back to a single forward query starting at high-water 288!
    executed_queries.clear()
    assert tailer.poll() == []
    assert len(executed_queries) == 1
    assert executed_queries[0][1][0] == 288


def test_composite_tailer_close_does_not_block_event_loop_prevents_reconnect_and_sets_keepalives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MAJOR 3 regression: close() never blocks the event loop while a DB poll holds _db_lock,
    triggers cancel(), prevents queued polls from reconnecting, closes connections on exit, and
    passes TCP keepalive options to psycopg.connect."""
    import sys
    import threading
    import time
    import types

    poll_started = threading.Event()
    release_poll = threading.Event()
    connect_kwargs: list[dict[str, Any]] = []
    created_connections: list[Any] = []

    class _SlowFakeConnection:
        def __init__(self) -> None:
            self.cancelled = False
            self.closed = False

        def cancel(self) -> None:
            self.cancelled = True

        def execute(self, _sql: str, _params: tuple[Any, ...]) -> Any:
            poll_started.set()
            release_poll.wait(timeout=2.0)

            class _EmptyCursor:
                description = [("id",)]

                def fetchall(self) -> list[Any]:
                    return []

            return _EmptyCursor()

        def close(self) -> None:
            self.closed = True

    def fake_connect(_dsn: str, **kwargs: Any) -> _SlowFakeConnection:
        connect_kwargs.append(dict(kwargs))
        conn = _SlowFakeConnection()
        created_connections.append(conn)
        return conn

    fake_psycopg = types.SimpleNamespace(connect=fake_connect)
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    db_tailer = DbToolTraceTailer("postgresql://user:pw@127.0.0.1:5432/world")
    composite = CompositeToolTraceTailer(db_tailer=db_tailer)

    async def exercise() -> float:
        poll_task_1 = asyncio.create_task(asyncio.to_thread(composite.poll))
        await asyncio.to_thread(poll_started.wait, 2.0)
        # Queue a second poll behind _db_lock before closing.
        poll_task_2 = asyncio.create_task(asyncio.to_thread(composite.poll))
        await asyncio.sleep(0.02)

        t0 = time.monotonic()
        await composite.aclose()
        close_elapsed = time.monotonic() - t0

        release_poll.set()
        await asyncio.gather(poll_task_1, poll_task_2)
        return close_elapsed

    close_elapsed = asyncio.run(exercise())
    assert close_elapsed < 0.25
    assert len(created_connections) == 1
    assert created_connections[0].cancelled is False
    assert created_connections[0].closed is True
    assert connect_kwargs[0]["keepalives"] == 1
    assert connect_kwargs[0]["keepalives_idle"] == 15
    assert connect_kwargs[0]["keepalives_interval"] == 5
    assert connect_kwargs[0]["keepalives_count"] == 3
    # Post-close polls never reconnect.
    assert composite.poll() == []
    assert len(created_connections) == 1


def test_chat_emitter_deduplicates_same_tool_call_across_trace_poll_and_world_calls(
    tmp_path: Path,
) -> None:
    """MAJOR 4 regression: when the same coordinator tool call appears in both tool trace
    (synthetic trace-1 / db-1) and world_calls (call-2-0), live chat emits it exactly once."""
    trace = tmp_path / "chat-dup.jsonl"
    clock = _StepClock(10.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    world_calls: list[Any] = []
    tailer = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace, agent_name="Support Agent")
    )

    async def _run() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="chat-dup",
            emit=capture,
            agent_name="Support Agent",
            world_calls=world_calls,
            monotonic_clock=clock,
            trace_tailer=tailer,
            poll_interval_seconds=None,
        )
        # Case 1: trace-1 (synthetic ID) polled BEFORE on_exchange with world_calls (synthetic call-2-0).
        _append_jsonl(
            trace,
            {
                "name": "lookup",
                "arguments": {"id": 1},
                "output": "found",
                "is_error": False,
                "at": 10.1,
            },
        )
        await emitter.poll_trace_once()
        await emitter._queue.join()
        # Deferred until on_exchange merges against world_calls (no separate tool-only turn).
        assert emitted == []

        world_calls.append(
            SimpleNamespace(
                name="lookup",
                arguments={"id": 1},
                result="found",
                ok=True,
                error="",
                at=10.1,
                ended_at=10.2,
                runtime_ids={},
            )
        )
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "found it"))
        await emitter._queue.join()

        # Case 2: trace-only coordinator call (absent from world_calls) still attaches to reply.
        _append_jsonl(
            trace,
            {
                "name": "audit_note",
                "arguments": {"note": "checked"},
                "output": "saved",
                "is_error": False,
                "at": 10.4,
            },
        )
        await emitter.poll_trace_once()
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "logged note"))
        await emitter.drain()

    asyncio.run(_run())

    assert len(emitted) == 2
    assert emitted[0]["text"] == "found it"
    assert [tc["name"] for tc in emitted[0]["tool_calls"]] == ["lookup"]
    assert emitted[1]["text"] == "logged note"
    assert [tc["name"] for tc in emitted[1]["tool_calls"]] == ["audit_note"]


def test_db_tailer_caps_pending_gaps_and_seen_row_ids_and_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Minor 5 regression: rolled-back inserts cannot grow _pending_ranges or _seen_row_ids
    without bound, and cap enforcement logs a warning once per tailer."""
    from fi.alk.harness.tool_trace_stream import _MAX_PENDING_DB_GAPS, _MAX_SEEN_DB_ROW_IDS

    visible_rows: dict[int, dict[str, Any]] = {}

    def reader(after_id: int) -> list[dict[str, Any]]:
        return [visible_rows[rid] for rid in sorted(visible_rows) if rid > after_id]

    tailer = DbToolTraceTailer(row_reader=reader, agent_name="Coordinator")
    # Create 350 permanent gaps (even IDs 2, 4, ..., 700 -> > _MAX_PENDING_DB_GAPS=256).
    for rid in range(2, 702, 2):
        visible_rows[rid] = {
            "id": rid,
            "name": "ping",
            "arguments": {"rid": rid},
            "result": {"ok": True},
            "ok": True,
            "error": "",
            "at": 100.0 + rid,
            "actor_id": "agent",
            "outcome": "committed",
            "tool_call_id": f"cap-tc-{rid}",
        }

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.tool_trace_stream"):
        events = tailer.poll()
        # Add 100 more gaps to confirm warning logs only once.
        for rid in range(702, 902, 2):
            visible_rows[rid] = {
                "id": rid,
                "name": "ping",
                "arguments": {"rid": rid},
                "result": {"ok": True},
                "ok": True,
                "error": "",
                "at": 100.0 + rid,
                "actor_id": "agent",
                "outcome": "committed",
                "tool_call_id": f"cap-tc-{rid}",
            }
        tailer.poll()

    assert len(events) == 350
    assert len(tailer._pending_ranges) <= _MAX_PENDING_DB_GAPS
    assert len(tailer._seen_row_ids) <= _MAX_SEEN_DB_ROW_IDS
    cap_warnings = [
        rec for rec in caplog.records if "db_tool_trace_gap_cap_reached" in rec.getMessage()
    ]
    assert len(cap_warnings) == 1


def test_composite_tailer_close_never_blocks_event_loop_on_silent_tcp_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MAJOR 1 regression: drain()/close() must never invoke blocking PQcancel synchronously
    on the event loop against a silent/vanished Postgres listener."""
    import socket
    import sys
    import threading
    import time
    import types

    # Real silent-accept TCP listener that accepts connections and never replies.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []
    stop_accept = threading.Event()

    def _accept_silently() -> None:
        listener.settimeout(0.1)
        while not stop_accept.is_set():
            try:
                sock, _ = listener.accept()
                accepted.append(sock)
            except TimeoutError:
                continue
            except OSError:
                break

    accept_thread = threading.Thread(target=_accept_silently, daemon=True)
    accept_thread.start()

    poll_started = threading.Event()
    release_poll = threading.Event()
    cancel_called = False
    created_connections: list[Any] = []

    class _SilentPostgresConnection:
        def __init__(self) -> None:
            self.closed = False

        def cancel(self) -> None:
            nonlocal cancel_called
            cancel_called = True
            # Mimics libpq PQcancel opening a new TCP connection to the silent peer and blocking.
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as probe:
                probe.recv(1)

        def execute(self, _sql: str, _params: tuple[Any, ...]) -> Any:
            poll_started.set()
            release_poll.wait(timeout=2.0)

            class _EmptyCursor:
                description = [("id",)]

                def fetchall(self) -> list[Any]:
                    return []

            return _EmptyCursor()

        def close(self) -> None:
            self.closed = True

    def fake_connect(_dsn: str, **_kwargs: Any) -> _SilentPostgresConnection:
        conn = _SilentPostgresConnection()
        created_connections.append(conn)
        return conn

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=fake_connect))

    db_tailer = DbToolTraceTailer(f"postgresql://user:pw@127.0.0.1:{port}/world")
    composite = CompositeToolTraceTailer(db_tailer=db_tailer)

    async def exercise() -> float:
        async def noop_emit(_payload: Mapping[str, Any]) -> None:
            return None

        emitter = ChatTurnEmitter(
            scenario_key="silent-db",
            emit=noop_emit,
            agent_name="Support Agent",
            trace_tailer=composite,
            poll_interval_seconds=None,
            drain_timeout_seconds=0.1,
        )
        poll_task = asyncio.create_task(asyncio.to_thread(composite.poll))
        await asyncio.to_thread(poll_started.wait, 2.0)

        t0 = time.monotonic()
        await asyncio.wait_for(emitter.drain(), timeout=1.0)
        elapsed = time.monotonic() - t0

        release_poll.set()
        await poll_task
        return elapsed

    try:
        elapsed = asyncio.run(exercise())
        assert elapsed < 0.3
        assert cancel_called is False
        assert len(created_connections) == 1
        assert created_connections[0].closed is True
    finally:
        stop_accept.set()
        for sock in accepted:
            sock.close()
        listener.close()
        accept_thread.join(timeout=1.0)


def test_chat_emitter_deduplicates_late_db_trace_without_tool_call_id_and_emits_no_blank_trailing_turn() -> None:
    """MAJOR 2 + Minor 1 regression: when world_calls emits [call-0-0 lookup] before the next
    0.25 s DB poll sees row id=1 without tool_call_id (db-1), the live view emits lookup ONCE
    and drain() emits NO duplicate [db-1 lookup] and NO blank `agent '' []` trailing turn."""
    clock = _StepClock(10.0)
    emitted: list[dict[str, Any]] = []
    world_calls: list[Any] = []
    db_rows: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    tailer = CompositeToolTraceTailer(
        db_tailer=DbToolTraceTailer(
            row_reader=lambda after_id: [r for r in db_rows if r["id"] > after_id],
            agent_name="Support Agent",
        )
    )

    async def _run() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="db-late-dup",
            emit=capture,
            agent_name="Support Agent",
            world_calls=world_calls,
            monotonic_clock=clock,
            trace_tailer=tailer,
            poll_interval_seconds=None,
        )
        # Agent replies first with world_calls (no runtime_ids -> call-0-0).
        world_calls.append(
            SimpleNamespace(
                name="lookup",
                arguments={"id": 1},
                result="found",
                ok=True,
                error="",
                at=10.1,
                ended_at=10.2,
                runtime_ids={},
            )
        )
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "found it"))
        await emitter._queue.join()

        # 0.25 s later, DB trace row id=1 (no tool_call_id -> synthetic db-1) is polled.
        db_rows.append(
            {
                "id": 1,
                "name": "lookup",
                "arguments": {"id": 1},
                "result": "found",
                "ok": True,
                "error": "",
                "at": 10.1,
                "actor_id": "agent",
                "outcome": "committed",
            }
        )
        clock.advance(0.25)
        await emitter.poll_trace_once()
        await emitter.drain()

    asyncio.run(_run())

    assert len(emitted) == 1
    assert emitted[0]["text"] == "found it"
    assert [tc["name"] for tc in emitted[0]["tool_calls"]] == ["lookup"]


def test_chat_emitter_preserves_subsequent_trace_only_call_after_same_turn_world_and_trace_merge(
    tmp_path: Path,
) -> None:
    """Minor 2 regression: when turn 1 merges a world call with its trace copy in the SAME turn,
    _emitted_world_signatures is NOT left incremented, so a later genuine trace-only call with
    the same (name, args) on turn 2 is still emitted."""
    trace = tmp_path / "chat-retry.jsonl"
    clock = _StepClock(10.0)
    emitted: list[dict[str, Any]] = []
    world_calls: list[Any] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    tailer = CompositeToolTraceTailer(
        file_tailer=FileToolTraceTailer(trace, agent_name="Support Agent")
    )

    async def _run() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="chat-retry",
            emit=capture,
            agent_name="Support Agent",
            world_calls=world_calls,
            monotonic_clock=clock,
            trace_tailer=tailer,
            poll_interval_seconds=None,
        )
        # Turn 1: BOTH world_calls and trace record lookup(id=1); merged in the same turn.
        _append_jsonl(
            trace,
            {
                "name": "lookup",
                "arguments": {"id": 1},
                "output": "v1",
                "is_error": False,
                "at": 10.1,
            },
        )
        world_calls.append(
            SimpleNamespace(
                name="lookup",
                arguments={"id": 1},
                result="v1",
                ok=True,
                error="",
                at=10.1,
                ended_at=10.2,
                runtime_ids={},
            )
        )
        await emitter.poll_trace_once()
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "turn1"))
        await emitter._queue.join()

        # Turn 2: genuine trace-only retry with the exact same (name, args) — NOT in world_calls.
        _append_jsonl(
            trace,
            {
                "name": "lookup",
                "arguments": {"id": 1},
                "output": "v2",
                "is_error": False,
                "at": 10.5,
            },
        )
        await emitter.poll_trace_once()
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "turn2"))
        await emitter.drain()

    asyncio.run(_run())

    assert len(emitted) == 2
    assert emitted[0]["text"] == "turn1"
    assert [tc["name"] for tc in emitted[0]["tool_calls"]] == ["lookup"]
    assert emitted[1]["text"] == "turn2"
    assert [tc["name"] for tc in emitted[1]["tool_calls"]] == ["lookup"]
