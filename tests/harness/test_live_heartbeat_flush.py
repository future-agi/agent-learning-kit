"""Tests for LV-A1 (T23): 5 s guest heartbeat, <= 2 s periodic spool flush,
active/queued tracking, clean shutdown, concurrency safety, and best-effort error handling."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import outbound as ob
from fi.alk.harness.hosted_scheduler import ResultReceipt
from fi.alk.harness.job import HarnessStage


@pytest.fixture(autouse=True)
def _clear_spool_registry() -> Any:
    yield
    ob.OutboundSpool._clear_registry_for_tests()


class RecordingTransport:
    """Thread-safe in-memory transport recording every event batch posted."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.event_batches: list[list[dict[str, Any]]] = []
        self.event_records: list[dict[str, Any]] = []
        self.artifacts: dict[str, bytes] = {}
        self.reject_event_types: set[str] = set()
        self.queued_event_responses: list[ob.TransportResponse] = []
        self.event_delay_seconds: float = 0.0
        self.active_event_requests: int = 0
        self.max_concurrent_event_requests: int = 0
        self.events_received_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_notify(
        self, loop: asyncio.AbstractEventLoop, notify: asyncio.Event
    ) -> None:
        self._loop = loop
        self.events_received_event = notify

    def _notify(self) -> None:
        if self._loop is not None and self.events_received_event is not None:
            self._loop.call_soon_threadsafe(self.events_received_event.set)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: bytes | Any | None = None,
        timeout: float = 30.0,
    ) -> ob.TransportResponse:
        del headers, timeout
        if "/events/" in url and method == "POST":
            with self.lock:
                self.active_event_requests += 1
                self.max_concurrent_event_requests = max(
                    self.max_concurrent_event_requests, self.active_event_requests
                )
            try:
                if self.event_delay_seconds > 0:
                    time.sleep(self.event_delay_seconds)
                body = json.loads(bytes(data).decode("utf-8"))
                events = body["events"]
                with self.lock:
                    if self.queued_event_responses:
                        response = self.queued_event_responses.pop(0)
                        self._notify()
                        return response
                    self.event_batches.append(events)
                    rejected: list[dict[str, Any]] = []
                    for record in events:
                        if record["type"] in self.reject_event_types:
                            rejected.append(
                                {
                                    "event_id": record["event_id"],
                                    "sequence": record["sequence"],
                                    "code": "event_type_unknown",
                                    "message": f"unknown event type: {record['type']}",
                                }
                            )
                        else:
                            self.event_records.append(record)
                    acked = max(record["sequence"] for record in events)
                self._notify()
                return ob.TransportResponse(
                    200,
                    {"acked_through_sequence": acked, "rejected": rejected},
                    {},
                )
            finally:
                with self.lock:
                    self.active_event_requests -= 1

        if "/artifacts/" in url and method == "PUT":
            digest = url.rstrip("/").rsplit("/", 1)[-1]
            payload = data if isinstance(data, (bytes, bytearray)) else b"".join(data)
            with self.lock:
                self.artifacts[digest] = bytes(payload)
            return ob.TransportResponse(201, {}, {})

        if "/results/" in url and method == "POST":
            return ob.TransportResponse(201, {"status": "stored"}, {})

        return ob.TransportResponse(200, {}, {})


def _capabilities() -> ob.HostedCapabilities:
    return ob.HostedCapabilities.model_validate(
        {
            "schema_version": ob.CAPABILITIES_SCHEMA_VERSION,
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "attempt_number": 1,
            "fence": "fence-1",
            "expires_at": "2099-01-01T00:00:00.000Z",
            "token": "tok-1",
            "endpoints": {
                "events": "https://platform.example/attempts/attempt-1/events/",
                "results": "https://platform.example/attempts/attempt-1/results/",
                "artifacts": "https://platform.example/attempts/attempt-1/artifacts/",
                "scenarios": "https://platform.example/attempts/attempt-1/scenarios/",
            },
        }
    )


def _build_adapter(
    tmp_path: Path,
    transport: RecordingTransport,
    *,
    heartbeat_interval_seconds: float | None = ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    flush_interval_seconds: float | None = ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    wait_for_tick: Any = None,
    clock: Any = None,
) -> he.OutboundAdapter:
    capabilities = _capabilities()
    channel_state = ob.ChannelState()
    retry_policy = ob.RetryPolicy(max_attempts=2, initial_backoff_seconds=0.0, max_backoff_seconds=0.0)
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    events_client = ob.EventsClient(
        capabilities,
        spool,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    kwargs: dict[str, Any] = {
        "events_spool": spool,
        "events_client": events_client,
        "results_client": results_client,
        "artifacts_client": artifacts_client,
        "channel_state": channel_state,
        "heartbeat_interval_seconds": heartbeat_interval_seconds,
        "flush_interval_seconds": flush_interval_seconds,
        "wait_for_tick": wait_for_tick,
    }
    if clock is not None:
        kwargs["clock"] = clock
    return he.OutboundAdapter(capabilities, **kwargs)


def _sample_turn_payload(scenario_key: str = "s1", turn: int = 0) -> dict[str, Any]:
    return {
        "scenario_key": scenario_key,
        "turn": turn,
        "role": "agent",
        "participant": "agent",
        "start_ms": turn * 1000,
        "end_ms": turn * 1000 + 500,
        "text": f"turn {turn}",
        "truncated": False,
        "interrupted": False,
        "tool_calls": [],
        "handoff": None,
    }


def _passed_receipt(scenario_key: str) -> ResultReceipt:
    return ResultReceipt(
        scenario_key=scenario_key,
        scenario_id=f"platform-{scenario_key}",
        scenario_attempt=1,
        world_index=0,
        status="passed",
        sub_goals=(),
        evaluations=(),
        call=None,
        failure=None,
    )


def test_default_heartbeat_and_flush_intervals_match_t23_contract() -> None:
    deps = he.HostedEntrypointDeps()
    assert ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS == 5.0
    assert 0.0 < ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS <= 2.0
    assert deps.heartbeat_interval_seconds == 5.0
    assert deps.flush_interval_seconds is not None
    assert 0.0 < deps.flush_interval_seconds <= 2.0


def test_heartbeat_emits_at_exact_5s_cadence_with_virtual_clock(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    base_time = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    virtual_seconds = 0.0
    observed_intervals: list[float] = []
    tick_budget = 3

    async def fake_wait_for_tick(stop_event: asyncio.Event, interval: float) -> bool:
        nonlocal virtual_seconds, tick_budget
        observed_intervals.append(interval)
        if tick_budget <= 0 or stop_event.is_set():
            await stop_event.wait()
            return True
        tick_budget -= 1
        virtual_seconds += interval
        await asyncio.sleep(0)
        return stop_event.is_set()

    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=None,
        wait_for_tick=fake_wait_for_tick,
        clock=lambda: base_time + timedelta(seconds=virtual_seconds),
    )

    async def exercise() -> None:
        adapter.set_queued_scenarios(["s1", "s2"])
        adapter.stage_changed(HarnessStage.VALIDATING_ENVIRONMENT)
        await adapter.aflush_events()
        adapter.start_background_loops()
        for _ in range(50):
            if len([r for r in transport.event_records if r["type"] == "heartbeat"]) >= 3:
                break
            await asyncio.sleep(0.005)
        await adapter.stop_background_loops()

    asyncio.run(exercise())

    heartbeats = [r for r in transport.event_records if r["type"] == "heartbeat"]
    assert len(heartbeats) == 3
    assert observed_intervals[:3] == [5.0, 5.0, 5.0]
    assert [record["emitted_at"] for record in heartbeats] == [
        "2026-12-04T12:00:05.000Z",
        "2026-12-04T12:00:10.000Z",
        "2026-12-04T12:00:15.000Z",
    ]
    assert all(
        record["stage"] == HarnessStage.VALIDATING_ENVIRONMENT.value
        and record["payload"] == {"active": [], "queued": 2}
        for record in heartbeats
    )


def test_periodic_flush_ships_spooled_turns_within_2s_and_skips_idle_ticks(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    observed_intervals: list[float] = []
    tick_gate = asyncio.Event()
    tick_ready = asyncio.Event()

    async def controlled_wait(stop_event: asyncio.Event, interval: float) -> bool:
        observed_intervals.append(interval)
        tick_ready.set()
        stop_waiter = asyncio.create_task(stop_event.wait())
        tick_waiter = asyncio.create_task(tick_gate.wait())
        done, pending = await asyncio.wait(
            {stop_waiter, tick_waiter}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if stop_waiter in done and stop_event.is_set():
            return True
        tick_gate.clear()
        return False

    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
        wait_for_tick=controlled_wait,
    )

    async def exercise() -> None:
        adapter.start_background_loops()
        await tick_ready.wait()
        tick_ready.clear()

        # Idle tick with empty spool makes zero HTTP requests.
        tick_gate.set()
        await tick_ready.wait()
        tick_ready.clear()
        assert transport.event_batches == []

        # Non-immediate scenario_turn is spooled locally without immediate flush.
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        assert transport.event_records == []

        # Next periodic flush tick (<= 2.0 s) ships the spooled turn.
        tick_gate.set()
        await tick_ready.wait()
        assert [record["type"] for record in transport.event_records] == ["scenario_turn"]
        await adapter.stop_background_loops()

    asyncio.run(exercise())
    assert observed_intervals
    assert all(0.0 < interval <= 2.0 for interval in observed_intervals)


def test_real_timer_periodic_flush_delivers_spooled_turn_and_shuts_down_cleanly(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=0.015,
    )

    async def exercise() -> list[asyncio.Task[Any]]:
        received = asyncio.Event()
        transport.bind_notify(asyncio.get_running_loop(), received)
        adapter.start_background_loops()
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=1),
        )
        assert transport.event_records == []
        await asyncio.wait_for(received.wait(), timeout=2.0)
        await adapter.stop_background_loops()
        return [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]

    leaked = asyncio.run(exercise())
    assert leaked == []
    assert [record["type"] for record in transport.event_records] == ["scenario_turn"]


def test_periodic_flush_drains_backlog_larger_than_single_batch(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=0.015,
    )

    async def exercise() -> None:
        total_events = ob.EVENTS_MAX_BATCH + 15
        for index in range(total_events):
            await adapter.emit_event(
                type_=ob.OutboundEventType.SCENARIO_TURN,
                stage=HarnessStage.RUNNING,
                payload=_sample_turn_payload("s1", turn=index),
            )
        assert transport.event_records == []
        await adapter._flush_pending_once()
        assert len(transport.event_records) == total_events
        assert len(transport.event_batches) == 2

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (ob.OutboundEventType.HEARTBEAT, {"active": [], "queued": 1}),
        (ob.OutboundEventType.CALL_CONNECTED, {"scenario_key": "s1", "provider_call_id": "call-1"}),
        (ob.OutboundEventType.SCENARIO_GRADING, {"scenario_key": "s1"}),
        (
            ob.OutboundEventType.PROVIDER_PAUSED,
            {"provider": "vapi", "status_code": 429, "retry_after_s": 5, "queued": 2},
        ),
        (ob.OutboundEventType.PROVIDER_RESUMED, {"provider": "vapi"}),
        (
            ob.OutboundEventType.CALL_MONITOR,
            {
                "scenario_key": "s1",
                "provider": "vapi",
                "listen_url": "wss://monitor.vapi.ai/listen/secret",
                "expires_at": None,
            },
        ),
    ],
)
def test_immediate_priority_events_flush_without_waiting_for_periodic_timer(
    tmp_path: Path, event_type: ob.OutboundEventType, payload: dict[str, Any]
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )
    asyncio.run(
        adapter.emit_event(
            type_=event_type,
            stage=HarnessStage.RUNNING,
            payload=payload,
        )
    )
    assert [record["type"] for record in transport.event_records] == [event_type.value]


def test_active_and_queued_tracking_handles_retries_and_completion(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def exercise() -> list[tuple[list[str], int]]:
        snapshots: list[tuple[list[str], int]] = []
        adapter.set_planned_scenario_count(3)
        snapshots.append(adapter.heartbeat_snapshot())

        adapter.set_queued_scenarios(["s3", "s1", "s2"])
        snapshots.append(adapter.heartbeat_snapshot())

        await adapter.scenario_started(scenario_key="s2", world_index=0, scenario_attempt=1)
        await adapter.scenario_started(scenario_key="s1", world_index=1, scenario_attempt=1)
        snapshots.append(adapter.heartbeat_snapshot())

        # In-job retry for s1 must not duplicate active or double-decrement queued.
        await adapter.scenario_started(scenario_key="s1", world_index=0, scenario_attempt=2)
        snapshots.append(adapter.heartbeat_snapshot())

        await adapter.receipt(_passed_receipt("s1"))
        snapshots.append(adapter.heartbeat_snapshot())

        await adapter.scenario_started(scenario_key="s3", world_index=1, scenario_attempt=1)
        snapshots.append(adapter.heartbeat_snapshot())

        await adapter.receipt(_passed_receipt("s2"))
        await adapter.receipt(_passed_receipt("s3"))
        snapshots.append(adapter.heartbeat_snapshot())
        return snapshots

    assert asyncio.run(exercise()) == [
        ([], 3),
        ([], 3),
        (["s1", "s2"], 1),
        (["s1", "s2"], 1),
        (["s2"], 1),
        (["s2", "s3"], 0),
        ([], 0),
    ]


def test_best_effort_unknown_event_rejection_and_http_4xx_never_crash_loops(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    transport = RecordingTransport()
    transport.reject_event_types = {"heartbeat"}
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=0.015,
        flush_interval_seconds=0.015,
    )

    async def exercise() -> None:
        # First flush gets a whole-batch HTTP 422; subsequent batches get HTTP 200 with
        # per-event `event_type_unknown` rejection on `heartbeat` while accepting `scenario_turn`.
        transport.queued_event_responses.append(
            ob.TransportResponse(
                422,
                {
                    "error": "event_type_unknown",
                    "message": "unknown event type: heartbeat",
                    "retryable": False,
                },
                {},
            )
        )
        adapter.start_background_loops()
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        for _ in range(100):
            if any(r["type"] == "scenario_turn" for r in transport.event_records):
                break
            await asyncio.sleep(0.01)
        # Loops must still be running after both 422 and per-event rejection.
        assert all(not task.done() for task in adapter._background_tasks)
        await adapter.stop_background_loops()

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_entrypoint"):
        asyncio.run(exercise())

    assert any(r["type"] == "scenario_turn" for r in transport.event_records)
    assert any("outbound events flush failed" in record.message for record in caplog.records)


def test_unexpected_tick_error_is_logged_and_loop_keeps_running(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=0.01,
        flush_interval_seconds=None,
    )
    attempts = 0
    original_heartbeat = adapter.heartbeat

    async def flaky_heartbeat(*, deadline: float | None = None) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient bug")
        await original_heartbeat(deadline=deadline)

    adapter.heartbeat = flaky_heartbeat  # type: ignore[method-assign]

    async def exercise() -> None:
        adapter.start_background_loops()
        for _ in range(100):
            if any(r["type"] == "heartbeat" for r in transport.event_records):
                break
            await asyncio.sleep(0.01)
        await adapter.stop_background_loops()

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_entrypoint"):
        asyncio.run(exercise())

    assert attempts >= 2
    assert any(r["type"] == "heartbeat" for r in transport.event_records)
    assert any("outbound heartbeat tick failed" in record.message for record in caplog.records)


def test_concurrent_flushes_serialize_without_overlapping_transport_calls(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    transport.event_delay_seconds = 0.02
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def exercise() -> None:
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        await asyncio.gather(
            adapter.heartbeat(),
            adapter.aflush_events(),
            adapter.scenario_started(
                scenario_key="s1", world_index=0, scenario_attempt=1
            ),
        )

    asyncio.run(exercise())
    assert transport.max_concurrent_event_requests == 1
    types = [record["type"] for record in transport.event_records]
    assert sorted(types) == ["heartbeat", "scenario_started", "scenario_turn"]


def test_fencing_stops_background_loops_without_leaking_tasks(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    transport.queued_event_responses.append(
        ob.TransportResponse(
            403,
            {"error": "fenced", "message": "superseded", "retryable": False},
            {},
        )
    )
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=0.015,
        flush_interval_seconds=0.015,
    )

    async def exercise() -> list[asyncio.Task[Any]]:
        adapter.start_background_loops()
        for _ in range(100):
            if adapter.is_fenced:
                break
            await asyncio.sleep(0.01)
        await adapter.stop_background_loops()
        return [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]

    leaked = asyncio.run(exercise())
    assert adapter.is_fenced is True
    assert leaked == []
