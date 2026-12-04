"""Deterministic virtual-clock tests for LV-A1 (T23):
5 s guest heartbeat cadence under slow flushes, <= 2 s periodic spool flush under
contention, immediate-priority backlog draining, bounded transport/lock waits,
call_monitor listen_url redaction on rejection, active/queued tracking, and clean shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import outbound as ob
from fi.alk.harness.hosted_scheduler import ResultReceipt
from fi.alk.harness.job import HarnessStage


@pytest.fixture(autouse=True)
def _clear_spool_registry() -> Any:
    yield
    ob.OutboundSpool._clear_registry_for_tests()


class VirtualClock:
    """Thread-safe virtual monotonic + UTC clock driving `_wait_for_delay` with zero real sleeps."""

    def __init__(self, start_seconds: float = 0.0) -> None:
        self._lock = threading.Lock()
        self._now = start_seconds
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: list[tuple[float, asyncio.Event]] = []
        self._waiter_added: asyncio.Event | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._waiter_added = asyncio.Event()

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def utc(self) -> datetime:
        return datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc) + timedelta(
            seconds=self.monotonic()
        )

    def advance(self, delta_seconds: float) -> float:
        with self._lock:
            self._now += delta_seconds
            current = self._now
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._wake_due)
        return current

    def _wake_due(self) -> None:
        current = self.monotonic()
        remaining: list[tuple[float, asyncio.Event]] = []
        for target, event in self._waiters:
            if target <= current + 1e-9:
                event.set()
            else:
                remaining.append((target, event))
        self._waiters = remaining

    async def wait_for_tick(
        self,
        stop_event: asyncio.Event,
        delay: float,
        wake_event: asyncio.Event | None = None,
    ) -> bool:
        if stop_event.is_set():
            return True
        if wake_event is not None and wake_event.is_set():
            return False
        target = self.monotonic() + max(0.0, delay)
        if target <= self.monotonic() + 1e-9:
            return False
        timer_event = asyncio.Event()
        self._waiters.append((target, timer_event))
        if self._waiter_added is not None:
            self._waiter_added.set()
        wait_tasks = [
            asyncio.create_task(stop_event.wait()),
            asyncio.create_task(timer_event.wait()),
        ]
        if wake_event is not None:
            wait_tasks.append(asyncio.create_task(wake_event.wait()))
        try:
            await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in wait_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*wait_tasks, return_exceptions=True)
            self._waiters = [
                entry for entry in self._waiters if entry[1] is not timer_event
            ]
        return stop_event.is_set()

    async def wait_until_waiter_count(self, expected: int) -> None:
        assert self._waiter_added is not None
        while len(self._waiters) < expected:
            self._waiter_added.clear()
            await self._waiter_added.wait()

    async def step_to_next_deadline(self) -> float:
        assert self._waiter_added is not None
        while not self._waiters:
            self._waiter_added.clear()
            await self._waiter_added.wait()
        next_target = min(target for target, _ in self._waiters)
        with self._lock:
            if next_target > self._now:
                self._now = next_target
            current = self._now
        self._wake_due()
        await asyncio.sleep(0)
        return current


async def _wait_for_condition(
    predicate: Callable[[], bool],
    signal: asyncio.Event,
    *,
    max_yields: int = 200,
) -> None:
    for _ in range(max_yields):
        if predicate():
            return
        signal.clear()
        await asyncio.sleep(0)
        if predicate():
            return
        await asyncio.wait_for(signal.wait(), timeout=2.0)
    assert predicate(), "condition was not satisfied"


class RecordingTransport:
    """Thread-safe in-memory transport recording event batches, timestamps, and timeouts."""

    def __init__(self, *, clock: VirtualClock | None = None) -> None:
        self.clock = clock
        self.lock = threading.Lock()
        self.event_batches: list[list[dict[str, Any]]] = []
        self.event_batch_delivered_at: list[float] = []
        self.event_records: list[dict[str, Any]] = []
        self.recorded_timeouts: list[float] = []
        self.recorded_artifact_timeouts: list[float] = []
        self.artifacts: dict[str, bytes] = {}
        self.reject_event_types: set[str] = set()
        self.reject_code: str = "event_type_unknown"
        self.reject_message_builder: Callable[[dict[str, Any]], str] | None = None
        self.queued_event_responses: list[ob.TransportResponse] = []
        self.on_event_request: Callable[[list[dict[str, Any]], float], None] | None = None
        self.on_artifact_request: Callable[[str, bytes], ob.TransportResponse | None] | None = None
        self.active_event_requests: int = 0
        self.max_concurrent_event_requests: int = 0
        self.notify_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_notify(
        self, loop: asyncio.AbstractEventLoop, notify: asyncio.Event
    ) -> None:
        self._loop = loop
        self.notify_event = notify

    def _notify(self) -> None:
        if self._loop is not None and self.notify_event is not None:
            self._loop.call_soon_threadsafe(self.notify_event.set)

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
        del headers, json_body
        if "/events/" in url and method == "POST":
            body = json.loads(bytes(data).decode("utf-8"))
            events = body["events"]
            with self.lock:
                self.active_event_requests += 1
                self.max_concurrent_event_requests = max(
                    self.max_concurrent_event_requests, self.active_event_requests
                )
                self.recorded_timeouts.append(timeout)
            try:
                if self.on_event_request is not None:
                    self.on_event_request(events, timeout)
                with self.lock:
                    if self.queued_event_responses:
                        response = self.queued_event_responses.pop(0)
                        self._notify()
                        return response
                    self.event_batches.append(events)
                    if self.clock is not None:
                        self.event_batch_delivered_at.append(self.clock.monotonic())
                    rejected: list[dict[str, Any]] = []
                    for record in events:
                        if record["type"] in self.reject_event_types:
                            message = (
                                self.reject_message_builder(record)
                                if self.reject_message_builder is not None
                                else f"unknown event type: {record['type']}"
                            )
                            rejected.append(
                                {
                                    "event_id": record["event_id"],
                                    "sequence": record["sequence"],
                                    "code": self.reject_code,
                                    "message": message,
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
            payload = bytes(
                data if isinstance(data, (bytes, bytearray)) else b"".join(data)
            )
            with self.lock:
                self.recorded_artifact_timeouts.append(timeout)
            if self.on_artifact_request is not None:
                override = self.on_artifact_request(digest, payload)
                if isinstance(override, ob.TransportResponse):
                    self._notify()
                    return override
            with self.lock:
                self.artifacts[digest] = payload
            self._notify()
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
    clock: VirtualClock | None = None,
    heartbeat_interval_seconds: float | None = ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    flush_interval_seconds: float | None = ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
) -> he.OutboundAdapter:
    capabilities = _capabilities()
    channel_state = ob.ChannelState()
    retry_policy = ob.RetryPolicy(
        max_attempts=2, initial_backoff_seconds=0.0, max_backoff_seconds=0.0
    )
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    monotonic_fn = clock.monotonic if clock is not None else (lambda: 0.0)
    events_client = ob.EventsClient(
        capabilities,
        spool,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _seconds: None,
        now=monotonic_fn,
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
        now=monotonic_fn,
        channel_state=channel_state,
    )
    return he.OutboundAdapter(
        capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
        clock=clock.utc if clock is not None else (lambda: datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)),
        monotonic_clock=monotonic_fn,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
        flush_interval_seconds=flush_interval_seconds,
        wait_for_tick=clock.wait_for_tick if clock is not None else None,
    )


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


def test_heartbeat_keeps_exact_5s_cadence_under_slow_2s_flushes_when_decoupled(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    transport.on_event_request = lambda _events, _timeout: clock.advance(2.0)
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> list[asyncio.Task[Any]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.set_queued_scenarios(["s1", "s2"])
        adapter.stage_changed(HarnessStage.VALIDATING_ENVIRONMENT)
        await adapter.aflush_events()
        # Reset virtual clock to 0.0 after initial stage_changed flush so heartbeat grid is clean.
        clock._now = 0.0
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(2)

        while len([r for r in transport.event_records if r["type"] == "heartbeat"]) < 3:
            previous_count = len(transport.event_records)
            target_now = await clock.step_to_next_deadline()
            if target_now >= 5.0 and target_now % 5.0 == 0.0:
                await _wait_for_condition(
                    lambda count=previous_count: len(transport.event_records) > count,
                    notify,
                )
        await adapter.stop_background_loops()
        return [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]

    leaked = asyncio.run(exercise())
    assert leaked == []
    heartbeats = [r for r in transport.event_records if r["type"] == "heartbeat"]
    assert len(heartbeats) == 3
    # Even though every HTTP flush took 2.0 s, heartbeats emit on exact 5.0 s spacing (not 7.0 s).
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


def test_standalone_heartbeat_loop_keeps_exact_5s_cadence_under_slow_2s_flushes(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    transport.on_event_request = lambda _events, _timeout: clock.advance(2.0)
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=None,
    )

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.set_queued_scenarios(["s1"])
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(1)

        for expected in (1, 2, 3):
            await clock.step_to_next_deadline()
            await _wait_for_condition(
                lambda count=expected: len(
                    [r for r in transport.event_records if r["type"] == "heartbeat"]
                )
                >= count,
                notify,
            )
            await clock.wait_until_waiter_count(1)
        await adapter.stop_background_loops()

    asyncio.run(exercise())
    heartbeats = [r for r in transport.event_records if r["type"] == "heartbeat"]
    assert [record["emitted_at"] for record in heartbeats] == [
        "2026-12-04T12:00:05.000Z",
        "2026-12-04T12:00:10.000Z",
        "2026-12-04T12:00:15.000Z",
    ]
    assert all(timeout <= 5.0 for timeout in transport.recorded_timeouts)


def test_periodic_flush_delivers_turns_within_2s_under_idle_and_1s_contended_flush(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    first_flush_entered = threading.Event()
    allow_first_flush_finish = threading.Event()
    flush_calls = 0

    def on_request(_events: list[dict[str, Any]], _timeout: float) -> None:
        nonlocal flush_calls
        flush_calls += 1
        if flush_calls == 1:
            # Flush starts at t=3.0, advances to t=3.1, pauses so a new turn arrives mid-flush,
            # then advances another 0.9 s (total flush duration = 1.0 s -> finishes at t=4.0).
            clock.advance(0.1)
            first_flush_entered.set()
            assert allow_first_flush_finish.wait(timeout=2.0)
            clock.advance(0.9)

    transport.on_event_request = on_request
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> tuple[float, float, list[asyncio.Task[Any]]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(1)

        # Tick 1 at t=1.5 with empty spool: zero HTTP requests.
        await clock.step_to_next_deadline()
        assert clock.monotonic() == pytest.approx(1.5)
        await clock.wait_until_waiter_count(1)
        assert transport.event_batches == []

        # Append turn 0 at t=1.6: spooled locally without immediate flush.
        clock.advance(0.1)
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        assert transport.event_records == []

        # Tick 2 at t=3.0 starts flushing turn 0 (takes 1.0 s total).
        await clock.step_to_next_deadline()
        assert clock.monotonic() == pytest.approx(3.0)
        await asyncio.to_thread(first_flush_entered.wait, 2.0)
        assert clock.monotonic() == pytest.approx(3.1)

        # While flush #1 is still in flight at t=3.1, append turn 1.
        turn_1_appended_at = clock.monotonic()
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=1),
        )
        allow_first_flush_finish.set()
        await _wait_for_condition(
            lambda: len(transport.event_batches) == 1, notify
        )
        assert clock.monotonic() == pytest.approx(4.0)

        # Next monotonic tick must fire at t=4.5 (only 0.5 s later, NOT 1.5 s later!),
        # delivering turn 1 within 1.4 s <= 2.0 s of its append at t=3.1.
        await clock.wait_until_waiter_count(1)
        await clock.step_to_next_deadline()
        await _wait_for_condition(
            lambda: len(transport.event_batches) == 2, notify
        )
        turn_1_delivered_at = transport.event_batch_delivered_at[1]
        await adapter.stop_background_loops()
        leaked = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]
        return turn_1_appended_at, turn_1_delivered_at, leaked

    appended_at, delivered_at, leaked_tasks = asyncio.run(exercise())
    assert leaked_tasks == []
    assert delivered_at == pytest.approx(4.5)
    assert delivered_at - appended_at == pytest.approx(1.4)
    assert delivered_at - appended_at <= 2.0
    assert [r["payload"]["turn"] for r in transport.event_records] == [0, 1]
    assert all(
        timeout == pytest.approx(ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS)
        for timeout in transport.recorded_timeouts
    )


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        (ob.OutboundEventType.HEARTBEAT, {"active": ["s1"], "queued": 1}),
        (
            ob.OutboundEventType.CALL_CONNECTED,
            {"scenario_key": "s1", "provider_call_id": "call-1"},
        ),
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
def test_immediate_priority_events_drain_behind_backlog_exceeding_one_batch(
    tmp_path: Path, event_type: ob.OutboundEventType, payload: dict[str, Any]
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def exercise() -> None:
        backlog_count = ob.EVENTS_MAX_BATCH + 15
        for index in range(backlog_count):
            await adapter.emit_event(
                type_=ob.OutboundEventType.SCENARIO_TURN,
                stage=HarnessStage.RUNNING,
                payload=_sample_turn_payload("s1", turn=index),
            )
        assert transport.event_records == []

        await adapter.emit_event(
            type_=event_type,
            stage=HarnessStage.RUNNING,
            payload=payload,
        )
        assert len(transport.event_batches) == 2
        assert len(transport.event_records) == backlog_count + 1
        assert transport.event_records[-1]["type"] == event_type.value
        assert adapter._spool.pending_since_watermark() == []

    asyncio.run(exercise())


def test_flush_lock_wait_and_transport_timeout_respect_deadline_under_contention(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    first_entered = threading.Event()
    allow_first_finish = threading.Event()
    calls = 0

    def on_request(_events: list[dict[str, Any]], _timeout: float) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_entered.set()
            assert allow_first_finish.wait(timeout=2.0)

    transport.on_event_request = on_request
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def exercise() -> None:
        clock.bind(asyncio.get_running_loop())
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        first_task = asyncio.create_task(
            adapter.aflush_events(deadline=clock.monotonic() + 1.25)
        )
        await asyncio.to_thread(first_entered.wait, 2.0)

        # Second caller contends on _flush_lock with a 0.5 s deadline; advancing virtual time
        # past 0.5 s must let it exit promptly without blocking on the first flush.
        contended_task = asyncio.create_task(
            adapter.aflush_events(deadline=clock.monotonic() + 0.5)
        )
        await clock.wait_until_waiter_count(1)
        await clock.step_to_next_deadline()
        await asyncio.wait_for(contended_task, timeout=2.0)
        assert not first_task.done()

        allow_first_finish.set()
        await asyncio.wait_for(first_task, timeout=2.0)
        assert not adapter._flush_lock.locked()

    asyncio.run(exercise())
    assert transport.recorded_timeouts == [pytest.approx(1.25)]


def test_rejected_call_monitor_redacts_listen_url_from_artifacts_offline_mirror_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret_listen_url = "wss://monitor.vapi.ai/listen/secret-capability-token-999"
    transport = RecordingTransport()
    transport.reject_event_types = {"call_monitor"}
    transport.reject_code = "event_payload_invalid"
    transport.reject_message_builder = (
        lambda record: f"unsupported call_monitor url {record['payload']['listen_url']}"
    )
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def exercise() -> None:
        call_monitor_payload = {
            "scenario_key": "s1",
            "provider": "vapi",
            "listen_url": secret_listen_url,
            "expires_at": "2026-12-04T12:30:00.000Z",
        }
        # 1. Per-event rejection (HTTP 200 rejected[] with event_payload_invalid) echoing the
        #    capability URL: uploads redacted LOG artifact + sanitized error log.
        await adapter.emit_event(
            type_=ob.OutboundEventType.CALL_MONITOR,
            stage=HarnessStage.RUNNING,
            payload=call_monitor_payload,
        )
        # 2. Batch-level HTTP 422 (event_type_unknown) echoing the capability URL: dropped cleanly
        #    with sanitized error log and suppresses further call_monitor emission.
        transport.queued_event_responses.append(
            ob.TransportResponse(
                422,
                {
                    "error": "event_type_unknown",
                    "message": f"bad url {secret_listen_url}",
                    "retryable": False,
                },
                {},
            )
        )
        await adapter.emit_event(
            type_=ob.OutboundEventType.CALL_MONITOR,
            stage=HarnessStage.RUNNING,
            payload=call_monitor_payload,
        )
        # Flush the error log events so we can inspect their wire payloads too.
        await adapter.aflush_events()

    with caplog.at_level(logging.DEBUG, logger="fi.alk.harness"):
        asyncio.run(exercise())

    # Never present in uploaded artifacts.
    assert transport.artifacts
    for artifact_bytes in transport.artifacts.values():
        assert b"secret-capability-token-999" not in artifact_bytes
        assert b"listen_url" not in artifact_bytes
        decoded = json.loads(artifact_bytes.decode("utf-8"))
        assert decoded["type"] == "call_monitor"
        assert decoded["payload"] == {
            "scenario_key": "s1",
            "provider": "vapi",
            "expires_at": "2026-12-04T12:30:00.000Z",
            "redacted": True,
        }

    # Never present in offline mirror files or spool files on disk.
    for disk_file in tmp_path.rglob("*"):
        if disk_file.is_file():
            raw = disk_file.read_bytes()
            assert b"secret-capability-token-999" not in raw, f"leaked in {disk_file}"

    # Never present in emitted log events or application logs.
    log_events = [r for r in transport.event_records if r["type"] == "log"]
    assert log_events
    for log_event in log_events:
        assert "secret-capability-token-999" not in log_event["payload"]["message"]
    for record in caplog.records:
        assert "secret-capability-token-999" not in record.getMessage()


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

        await adapter.scenario_started(
            scenario_key="s2", world_index=0, scenario_attempt=1
        )
        await adapter.scenario_started(
            scenario_key="s1", world_index=1, scenario_attempt=1
        )
        snapshots.append(adapter.heartbeat_snapshot())

        # In-job retry for s1 must not duplicate active or double-decrement queued.
        await adapter.scenario_started(
            scenario_key="s1", world_index=0, scenario_attempt=2
        )
        snapshots.append(adapter.heartbeat_snapshot())

        await adapter.receipt(_passed_receipt("s1"))
        snapshots.append(adapter.heartbeat_snapshot())

        await adapter.scenario_started(
            scenario_key="s3", world_index=1, scenario_attempt=1
        )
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
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    transport.reject_event_types = {"heartbeat"}
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(2)

        # 1. Batch-level HTTP 422 on a legacy log event is logged as a warning and never crashes the loop.
        transport.queued_event_responses.append(
            ob.TransportResponse(
                422,
                {
                    "error": "validation_error",
                    "message": "temporary schema reject",
                    "retryable": False,
                },
                {},
            )
        )
        await adapter.log(level="info", message="probe")
        await clock.step_to_next_deadline()
        await _wait_for_condition(lambda: len(transport.recorded_timeouts) >= 1, notify)
        await clock.wait_until_waiter_count(2)

        # 2. Subsequent turn flushes cleanly on next periodic tick at t=3.0.
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        await clock.step_to_next_deadline()
        await _wait_for_condition(
            lambda: any(r["type"] == "scenario_turn" for r in transport.event_records),
            notify,
        )
        await clock.wait_until_waiter_count(2)

        # 3. Heartbeat at t=5.0 gets per-event `event_type_unknown` rejection; loops survive.
        while clock.monotonic() < 5.0:
            await clock.step_to_next_deadline()
        await _wait_for_condition(
            lambda: any(
                any(ev["type"] == "heartbeat" for ev in batch)
                for batch in transport.event_batches
            ),
            notify,
        )
        assert all(not task.done() for task in adapter._background_tasks)
        await adapter.stop_background_loops()

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_entrypoint"):
        asyncio.run(exercise())

    assert any(r["type"] == "scenario_turn" for r in transport.event_records)
    assert any("outbound events flush failed" in record.message for record in caplog.records)


def test_unexpected_tick_error_is_logged_and_loop_keeps_running(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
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
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(1)

        # Tick 1 at t=5.0 raises RuntimeError -> logged, loop continues.
        await clock.step_to_next_deadline()
        await clock.wait_until_waiter_count(1)
        assert attempts == 1

        # Tick 2 at t=10.0 succeeds.
        await clock.step_to_next_deadline()
        await _wait_for_condition(
            lambda: any(r["type"] == "heartbeat" for r in transport.event_records),
            notify,
        )
        await adapter.stop_background_loops()

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_entrypoint"):
        asyncio.run(exercise())

    assert attempts == 2
    assert any(r["type"] == "heartbeat" for r in transport.event_records)
    assert any("outbound heartbeat tick failed" in record.message for record in caplog.records)


def test_concurrent_flushes_serialize_without_overlapping_transport_calls(
    tmp_path: Path,
) -> None:
    transport = RecordingTransport()
    first_entered = threading.Event()
    allow_first_finish = threading.Event()
    call_count = 0

    def on_request(_events: list[dict[str, Any]], _timeout: float) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_entered.set()
            assert allow_first_finish.wait(timeout=2.0)

    transport.on_event_request = on_request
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
        first = asyncio.create_task(adapter.aflush_events())
        await asyncio.to_thread(first_entered.wait, 2.0)
        second = asyncio.create_task(adapter.heartbeat())
        third = asyncio.create_task(
            adapter.scenario_started(
                scenario_key="s1", world_index=0, scenario_attempt=1
            )
        )
        await asyncio.sleep(0)
        allow_first_finish.set()
        await asyncio.gather(first, second, third)

    asyncio.run(exercise())
    assert transport.max_concurrent_event_requests == 1
    types = [record["type"] for record in transport.event_records]
    assert sorted(types) == ["heartbeat", "scenario_started", "scenario_turn"]


def test_fencing_stops_background_loops_without_leaking_tasks(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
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
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> list[asyncio.Task[Any]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(2)

        tasks = list(adapter._background_tasks)
        while clock.monotonic() < 5.0 and not adapter.is_fenced:
            await clock.step_to_next_deadline()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)
        await adapter.stop_background_loops()
        return [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]

    leaked = asyncio.run(exercise())
    assert adapter.is_fenced is True
    assert leaked == []


def test_slow_foreground_flush_is_bounded_and_does_not_starve_periodic_turn_flush(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    foreground_entered = threading.Event()
    allow_foreground_timeout = threading.Event()
    event_calls = 0

    def on_request(_events: list[dict[str, Any]], timeout: float) -> None:
        nonlocal event_calls
        event_calls += 1
        if event_calls == 1:
            # Foreground scenario_started flush uses the 10 s live floor (bounded, not 30 s).
            assert timeout == pytest.approx(ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS)
            clock.advance(0.1)
            foreground_entered.set()
            assert allow_foreground_timeout.wait(timeout=2.0)
            # Simulate the foreground HTTP request failing after the 1.5 s periodic tick (t=1.7).
            clock.advance(max(0.0, 1.7 - clock.monotonic()))
            raise ob.TransportError("foreground flush timed out at bounded deadline")

    transport.on_event_request = on_request
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> tuple[float, float, list[asyncio.Task[Any]]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(1)

        # At t=0.2, start a foreground scenario_started flush (passes deadline=None).
        clock.advance(0.2)
        foreground_task = asyncio.create_task(
            adapter.scenario_started(
                scenario_key="s1", world_index=0, scenario_attempt=1
            )
        )
        await asyncio.to_thread(foreground_entered.wait, 2.0)
        assert clock.monotonic() == pytest.approx(0.3)

        # Append a new scenario_turn at t=0.3 while the foreground request is still in flight.
        turn_appended_at = clock.monotonic()
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )

        # Periodic flush tick fires at t=1.5 while foreground still holds _flush_lock;
        # the tick skips cleanly (recording _flush_again_after_in_flight) instead of piling up,
        # then foreground fails at t=1.7 and immediately wakes the periodic flusher.
        await clock.step_to_next_deadline()
        assert clock.monotonic() == pytest.approx(1.5)

        allow_foreground_timeout.set()
        await asyncio.wait_for(foreground_task, timeout=2.0)

        # Periodic flusher immediately acquires the released lock and delivers BOTH the
        # retained scenario_started and the turn appended at t=0.3 within <= 2.0 s.
        await _wait_for_condition(
            lambda: len(transport.event_records) == 2,
            notify,
        )
        delivered_at = transport.event_batch_delivered_at[-1]
        await adapter.stop_background_loops()
        leaked = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]
        return turn_appended_at, delivered_at, leaked

    appended_at, delivered_at, leaked_tasks = asyncio.run(exercise())
    assert leaked_tasks == []
    assert [record["type"] for record in transport.event_records] == [
        "scenario_started",
        "scenario_turn",
    ]
    assert delivered_at - appended_at <= 2.0
    assert all(
        timeout == pytest.approx(ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS)
        for timeout in transport.recorded_timeouts
    )


def test_slow_diagnostic_artifact_upload_never_blocks_subsequent_event_flushes(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    transport.reject_event_types = {"heartbeat"}
    transport.reject_code = "event_payload_invalid"
    artifact_upload_started = threading.Event()
    allow_artifact_upload_finish = threading.Event()

    def on_artifact(_digest: str, _payload: bytes) -> None:
        artifact_upload_started.set()
        assert allow_artifact_upload_finish.wait(timeout=2.0)

    transport.on_artifact_request = on_artifact
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> tuple[float, float, list[asyncio.Task[Any]]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(2)

        # Advance to the t=5.0 heartbeat -> rejected -> triggers diagnostic LOG artifact upload.
        while clock.monotonic() < 5.0:
            await clock.step_to_next_deadline()
        await asyncio.to_thread(artifact_upload_started.wait, 2.0)
        assert transport.artifacts == {}

        # While the artifact endpoint is completely stalled, append a scenario_turn at t=5.1
        # and verify the periodic flusher delivers it on the next tick (t=6.0) without waiting
        # for the slow diagnostic artifact upload!
        clock.advance(0.1)
        turn_appended_at = clock.monotonic()
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=0),
        )
        await clock.wait_until_waiter_count(2)
        await clock.step_to_next_deadline()
        await _wait_for_condition(
            lambda: any(r["type"] == "scenario_turn" for r in transport.event_records),
            notify,
        )
        turn_delivered_at = transport.event_batch_delivered_at[-1]
        # Artifact upload is STILL blocked while the event flush already succeeded!
        assert transport.artifacts == {}

        # Unblock artifact upload and drain cleanly; no tasks leak.
        allow_artifact_upload_finish.set()
        await _wait_for_condition(lambda: len(transport.artifacts) >= 1, notify)
        await adapter.stop_background_loops()
        await adapter.flush_pending_rejected_artifacts()
        leaked = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]
        return turn_appended_at, turn_delivered_at, leaked

    appended_at, delivered_at, leaked_tasks = asyncio.run(exercise())
    assert leaked_tasks == []
    assert delivered_at == pytest.approx(6.0)
    assert delivered_at - appended_at == pytest.approx(0.9)
    assert delivered_at - appended_at <= 2.0
    assert len(transport.artifacts) == 1


def test_stop_background_loops_cancels_blocked_diagnostic_upload_without_lingering_retries(
    tmp_path: Path,
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    transport.reject_event_types = {"heartbeat"}
    transport.reject_code = "event_payload_invalid"
    artifact_upload_entered = threading.Event()
    allow_artifact_return = threading.Event()
    active_artifact_workers = 0
    artifact_attempts = 0
    worker_lock = threading.Lock()

    def on_artifact(_digest: str, _payload: bytes) -> ob.TransportResponse | None:
        nonlocal active_artifact_workers, artifact_attempts
        with worker_lock:
            active_artifact_workers += 1
            artifact_attempts += 1
            current_attempt = artifact_attempts
        try:
            if current_attempt == 1:
                artifact_upload_entered.set()
                assert allow_artifact_return.wait(timeout=2.0)
                return ob.TransportResponse(
                    503,
                    {"error": "service_unavailable", "message": "busy", "retryable": True},
                    {},
                )
            return None
        finally:
            with worker_lock:
                active_artifact_workers -= 1

    transport.on_artifact_request = on_artifact
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> list[asyncio.Task[Any]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(2)

        while clock.monotonic() < 5.0:
            await clock.step_to_next_deadline()
        await asyncio.to_thread(artifact_upload_entered.wait, 2.0)

        stop_task = asyncio.create_task(adapter.stop_background_loops(grace_seconds=2.0))
        await asyncio.sleep(0)
        assert adapter._diagnostic_cancel_event.is_set()

        allow_artifact_return.set()
        await asyncio.wait_for(stop_task, timeout=2.0)

        with worker_lock:
            assert active_artifact_workers == 0
            assert artifact_attempts == 1

        assert len(adapter._pending_rejected_artifacts) == 1
        await adapter.flush_pending_rejected_artifacts(deadline=clock.monotonic() + 5.0)
        await adapter.retry_failed_uploads(deadline=clock.monotonic() + 5.0)
        assert len(transport.artifacts) == 1
        assert artifact_attempts == 2

        return [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]

    leaked = asyncio.run(exercise())
    assert leaked == []
    assert transport.recorded_artifact_timeouts[0] <= ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS


def test_slow_2_5s_ingest_completes_without_1_5s_timeout_retry_storm_and_skips_in_flight_tick(
    tmp_path: Path,
) -> None:
    """MAJOR 2 regression: a 2.5 s slow platform ingest of 100 events gets a >=10 s HTTP
    timeout floor, skips the 1.5 s tick while in flight, completes on attempt 1 with zero
    retry storm, and advances the watermark cleanly."""
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    first_request_entered = threading.Event()
    release_first_request = threading.Event()
    request_batches: list[list[int]] = []

    def on_request(events: list[dict[str, Any]], timeout: float) -> None:
        request_batches.append([event["sequence"] for event in events])
        if len(request_batches) == 1:
            assert timeout >= ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS
            first_request_entered.set()
            assert release_first_request.wait(timeout=3.0)
            clock.advance(max(0.0, 2.5 - clock.monotonic()))

    transport.on_event_request = on_request
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> list[asyncio.Task[Any]]:
        loop = asyncio.get_running_loop()
        clock.bind(loop)
        notify = asyncio.Event()
        transport.bind_notify(loop, notify)
        adapter.start_background_loops()
        await clock.wait_until_waiter_count(1)

        # Spool 100 turns before the first periodic tick.
        for idx in range(100):
            await adapter.emit_event(
                type_=ob.OutboundEventType.SCENARIO_TURN,
                stage=HarnessStage.RUNNING,
                payload=_sample_turn_payload("s1", turn=idx),
                flush=False,
            )

        # First periodic tick at t=1.5 starts the 100-event HTTP POST.
        await clock.step_to_next_deadline()
        assert clock.monotonic() == pytest.approx(1.5)
        await asyncio.to_thread(first_request_entered.wait, 2.0)

        # Enqueue turn 100 while request #1 is in flight and advance past next 1.5 s tick (t=3.0).
        await adapter.emit_event(
            type_=ob.OutboundEventType.SCENARIO_TURN,
            stage=HarnessStage.RUNNING,
            payload=_sample_turn_payload("s1", turn=100),
            flush=False,
        )
        await clock.step_to_next_deadline()
        assert clock.monotonic() == pytest.approx(3.0)
        # In-flight request was NOT abandoned or duplicated!
        assert len(request_batches) == 1

        # Complete request #1 cleanly -> watermark advances to 100, and skipped-tick wake
        # immediately delivers turn 100 in request #2.
        release_first_request.set()
        await _wait_for_condition(lambda: len(transport.event_records) == 101, notify)
        await adapter.stop_background_loops()
        return [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]

    leaked = asyncio.run(exercise())
    assert leaked == []
    assert len(request_batches) == 2
    assert len(request_batches[0]) == 100
    assert request_batches[1] == [101]
    assert adapter._spool.watermark() == 101
    assert all(
        timeout >= ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS
        for timeout in transport.recorded_timeouts
    )
