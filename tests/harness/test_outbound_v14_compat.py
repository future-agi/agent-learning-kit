"""End-to-end backwards-compatibility and v1.4 outbound vocabulary tests."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness import outbound as ob
from fi.alk.harness import usage as harness_usage
from fi.alk.harness.job import FailureDomain, HarnessStage
from fi.alk.harness.process_runtime import EnvironmentRuntime

import test_hosted_entrypoint as entrypoint_tests

SECRET_LISTEN_TOKEN = "cap_v14_compat_secret_9911"
SECRET_LISTEN_URL = f"wss://listen.vapi.ai/calls/compat-1?token={SECRET_LISTEN_TOKEN}"
FIXED_EMITTED_AT = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)

V13_EVENT_TYPES: frozenset[ob.OutboundEventType] = frozenset(
    {
        ob.OutboundEventType.STAGE_CHANGED,
        ob.OutboundEventType.PARALLELISM_DEGRADED,
        ob.OutboundEventType.BASELINE_FROZEN,
        ob.OutboundEventType.BASELINE_INPUTS_CHANGED,
        ob.OutboundEventType.WORLD_UNHEALTHY,
        ob.OutboundEventType.SCENARIO_STARTED,
        ob.OutboundEventType.SCENARIO_RETRIED,
        ob.OutboundEventType.CALL_CONNECTED,
        ob.OutboundEventType.LOG,
        ob.OutboundEventType.TERMINAL,
    }
)

ALL_V14_EVENT_TYPES: tuple[ob.OutboundEventType, ...] = tuple(
    sorted(ob.BEST_EFFORT_V14_EVENT_TYPES, key=lambda event_type: event_type.value)
)
V14_TYPE_VALUES: frozenset[str] = frozenset(
    event_type.value for event_type in ob.BEST_EFFORT_V14_EVENT_TYPES
)


@pytest.fixture(autouse=True)
def _stub_judged_sub_goals(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _always_hold(goal: Any, world: Any, calls: Any) -> tuple[bool, str]:
        del world, calls
        return True, f"{goal.name}: stubbed"

    monkeypatch.setattr(hs, "_judge", _always_hold)


def _v14_payload_for(
    event_type: ob.OutboundEventType,
    *,
    scenario_key: str = "s1",
    listen_url: str = SECRET_LISTEN_URL,
) -> dict[str, Any]:
    if event_type is ob.OutboundEventType.HEARTBEAT:
        return {"active": [scenario_key], "queued": 1}
    if event_type is ob.OutboundEventType.SCENARIO_TURN:
        return {
            "scenario_key": scenario_key,
            "turn": 0,
            "role": ob.ScenarioTurnRole.AGENT.value,
            "participant": "support-agent",
            "start_ms": 0,
            "end_ms": 350,
            "text": "Checking your reservation now.",
            "truncated": False,
            "interrupted": False,
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "lookup_booking",
                    "status": ob.ScenarioTurnToolCallStatus.OK.value,
                    "latency_ms": 42,
                    "args_preview": "{\"booking_id\":\"B-1\"}",
                    "result_preview": "{\"status\":\"confirmed\"}",
                }
            ],
            "handoff": {"from": "coordinator", "to": "billing-worker"},
        }
    if event_type is ob.OutboundEventType.SCENARIO_GRADING:
        return {"scenario_key": scenario_key}
    if event_type is ob.OutboundEventType.PROVIDER_PAUSED:
        return {
            "provider": "vapi",
            "status_code": 429,
            "retry_after_s": 5,
            "queued": 2,
        }
    if event_type is ob.OutboundEventType.PROVIDER_RESUMED:
        return {"provider": "vapi"}
    if event_type is ob.OutboundEventType.CALL_MONITOR:
        return {
            "scenario_key": scenario_key,
            "provider": ob.CallMonitorProvider.VAPI.value,
            "listen_url": listen_url,
            "expires_at": "2026-12-04T12:15:00.000Z",
        }
    raise AssertionError(f"Unhandled v1.4 event type: {event_type}")


def _assert_listen_url_absent_from_text(text: str, label: str) -> None:
    assert SECRET_LISTEN_URL not in text, f"listen_url leaked in {label}"
    assert SECRET_LISTEN_TOKEN not in text, f"listen_url token leaked in {label}"


def _assert_listen_url_absent_from_disk(root_dir: Path) -> None:
    for file_path in root_dir.rglob("*"):
        if not file_path.is_file():
            continue
        raw = file_path.read_bytes()
        assert SECRET_LISTEN_URL.encode("utf-8") not in raw, (
            f"listen_url leaked on disk in {file_path}"
        )
        assert SECRET_LISTEN_TOKEN.encode("utf-8") not in raw, (
            f"listen_url token leaked on disk in {file_path}"
        )


def _decode_event_batch(data: bytes | Any | None) -> list[dict[str, Any]]:
    raw = bytes(data) if isinstance(data, (bytes, bytearray)) else b"{}"
    parsed = json.loads(raw.decode("utf-8"))
    return list(parsed.get("events", []))


def test_v14_vocabulary_constants_and_failure_domain_contract() -> None:
    expected_v14 = frozenset(
        {
            ob.OutboundEventType.HEARTBEAT,
            ob.OutboundEventType.SCENARIO_TURN,
            ob.OutboundEventType.SCENARIO_GRADING,
            ob.OutboundEventType.PROVIDER_PAUSED,
            ob.OutboundEventType.PROVIDER_RESUMED,
            ob.OutboundEventType.CALL_MONITOR,
        }
    )
    assert ob.BEST_EFFORT_V14_EVENT_TYPES == expected_v14
    assert V13_EVENT_TYPES.isdisjoint(ob.BEST_EFFORT_V14_EVENT_TYPES)
    assert V13_EVENT_TYPES | expected_v14 == frozenset(ob.OutboundEventType)
    assert ob.IMMEDIATE_FLUSH_EVENT_TYPES == frozenset(
        {
            ob.OutboundEventType.SCENARIO_STARTED,
            ob.OutboundEventType.CALL_CONNECTED,
            ob.OutboundEventType.HEARTBEAT,
            ob.OutboundEventType.SCENARIO_GRADING,
            ob.OutboundEventType.PROVIDER_PAUSED,
            ob.OutboundEventType.PROVIDER_RESUMED,
            ob.OutboundEventType.CALL_MONITOR,
        }
    )
    assert ob.OutboundEventType.SCENARIO_TURN not in ob.IMMEDIATE_FLUSH_EVENT_TYPES
    assert ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS == 5.0
    assert 0.0 < ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS <= 2.0
    assert hs._domain_for(hs.PROVIDER_RATE_LIMITED) is FailureDomain.CONNECTIVITY
    assert (
        harness_usage.failure_domain_for_code(hs.PROVIDER_RATE_LIMITED)
        is FailureDomain.CONNECTIVITY
    )


@pytest.mark.parametrize("status_code", [400, 422])
@pytest.mark.parametrize("event_type", ALL_V14_EVENT_TYPES)
def test_single_v14_event_rejected_with_http_400_or_422_advances_watermark_and_unblocks_v13(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    event_type: ob.OutboundEventType,
    status_code: int,
) -> None:
    seen_batches: list[list[tuple[int, str]]] = []

    class LegacySingleRejectTransport:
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
            del method, url, headers, json_body, timeout
            events = _decode_event_batch(data)
            seen_batches.append([(event["sequence"], event["type"]) for event in events])
            if any(event["type"] in V14_TYPE_VALUES for event in events):
                echo = (
                    f" ({SECRET_LISTEN_URL})"
                    if event_type is ob.OutboundEventType.CALL_MONITOR
                    else ""
                )
                return ob.TransportResponse(
                    status_code=status_code,
                    body={
                        "error": f"event_type_unknown{echo}",
                        "message": f"unknown event type: {event_type.value}{echo}",
                        "retryable": False,
                    },
                    headers={},
                )
            max_sequence = max(event["sequence"] for event in events)
            return ob.TransportResponse(
                status_code=200,
                body={"acked_through_sequence": max_sequence, "rejected": []},
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    try:
        spool.append(
            builder(
                event_id=f"event_v14_{event_type.value}",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=event_type,
                payload=_v14_payload_for(event_type),
            )
        )
        client = ob.EventsClient(
            capabilities,
            spool,
            LegacySingleRejectTransport(),
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
        )

        with caplog.at_level(logging.DEBUG):
            first_result = client.flush()

        assert first_result.error is None
        assert first_result.delivered_count == 0
        assert first_result.acked_through_sequence == 1
        assert [entry["sequence"] for entry in first_result.rejected] == [1]
        assert [record.sequence for record in first_result.dropped_records] == [1]
        assert spool.watermark() == 1
        assert spool.pending_since_watermark() == []
        assert seen_batches == [[(1, event_type.value)]]

        if event_type is ob.OutboundEventType.CALL_MONITOR:
            _assert_listen_url_absent_from_text(
                json.dumps(first_result.rejected), "EventsFlushResult.rejected"
            )
            _assert_listen_url_absent_from_text(caplog.text, "caplog")
            _assert_listen_url_absent_from_disk(tmp_path)

        spool.append(
            builder(
                event_id="event_v13_started",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_STARTED,
                payload={"scenario_key": "s1", "world_index": 0, "scenario_attempt": 1},
            )
        )
        second_result = client.flush()
        assert second_result.error is None
        assert second_result.delivered_count == 1
        assert second_result.acked_through_sequence == 2
        assert spool.watermark() == 2
        assert spool.pending_since_watermark() == []
        assert seen_batches[-1] == [(2, ob.OutboundEventType.SCENARIO_STARTED.value)]
    finally:
        spool.close()


@pytest.mark.parametrize("status_code", [400, 422])
def test_mixed_batch_with_all_six_v14_types_and_v13_events_drops_only_v14_and_delivers_v13(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
) -> None:
    seen_batches: list[list[tuple[int, str]]] = []

    class LegacyMixedBatchTransport:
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
            del method, url, headers, json_body, timeout
            events = _decode_event_batch(data)
            seen_batches.append([(event["sequence"], event["type"]) for event in events])
            if any(event["type"] in V14_TYPE_VALUES for event in events):
                return ob.TransportResponse(
                    status_code=status_code,
                    body={
                        "error": f"event_type_unknown:{SECRET_LISTEN_URL}",
                        "message": f"batch rejected due to v1.4 event {SECRET_LISTEN_URL}",
                        "retryable": False,
                    },
                    headers={},
                )
            max_sequence = max(event["sequence"] for event in events)
            return ob.TransportResponse(
                status_code=200,
                body={"acked_through_sequence": max_sequence, "rejected": []},
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    try:
        entries: list[tuple[HarnessStage, ob.OutboundEventType, dict[str, Any]]] = [
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.HEARTBEAT,
                _v14_payload_for(ob.OutboundEventType.HEARTBEAT),
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.STAGE_CHANGED,
                {"from": HarnessStage.CONNECTING_AGENT.value, "to": HarnessStage.RUNNING.value},
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.SCENARIO_STARTED,
                {"scenario_key": "s1", "world_index": 0, "scenario_attempt": 1},
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.CALL_CONNECTED,
                {"scenario_key": "s1", "provider_call_id": "vapi-call-1"},
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.CALL_MONITOR,
                _v14_payload_for(ob.OutboundEventType.CALL_MONITOR),
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.PROVIDER_PAUSED,
                _v14_payload_for(ob.OutboundEventType.PROVIDER_PAUSED),
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.PROVIDER_RESUMED,
                _v14_payload_for(ob.OutboundEventType.PROVIDER_RESUMED),
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.SCENARIO_TURN,
                _v14_payload_for(ob.OutboundEventType.SCENARIO_TURN),
            ),
            (
                HarnessStage.COMPLETED,
                ob.OutboundEventType.TERMINAL,
                {
                    "stage": HarnessStage.COMPLETED.value,
                    "reason": None,
                    "failure": None,
                    "scenario_counts": {
                        "passed": 1,
                        "failed": 0,
                        "errored": 0,
                        "skipped": 0,
                    },
                },
            ),
            (
                HarnessStage.RUNNING,
                ob.OutboundEventType.SCENARIO_GRADING,
                _v14_payload_for(ob.OutboundEventType.SCENARIO_GRADING),
            ),
        ]
        for index, (stage, event_type, payload) in enumerate(entries, start=1):
            spool.append(
                builder(
                    event_id=f"event_mixed_{index}",
                    emitted_at=FIXED_EMITTED_AT,
                    stage=stage,
                    type=event_type,
                    payload=payload,
                )
            )

        client = ob.EventsClient(
            capabilities,
            spool,
            LegacyMixedBatchTransport(),
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
        )
        with caplog.at_level(logging.DEBUG):
            result = client.flush()

        assert result.error is None
        assert result.delivered_count == 4
        assert result.acked_through_sequence == 10
        assert spool.watermark() == 10
        assert spool.pending_since_watermark() == []
        assert len(seen_batches) == 2
        assert len(seen_batches[0]) == 10
        assert seen_batches[1] == [
            (2, ob.OutboundEventType.STAGE_CHANGED.value),
            (3, ob.OutboundEventType.SCENARIO_STARTED.value),
            (4, ob.OutboundEventType.CALL_CONNECTED.value),
            (9, ob.OutboundEventType.TERMINAL.value),
        ]
        assert sorted(entry["sequence"] for entry in result.rejected) == [
            1,
            5,
            6,
            7,
            8,
            10,
        ]
        assert sorted(record.sequence for record in result.dropped_records) == [
            1,
            5,
            6,
            7,
            8,
            10,
        ]
        _assert_listen_url_absent_from_text(
            json.dumps(result.rejected), "EventsFlushResult.rejected"
        )
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(tmp_path)
    finally:
        spool.close()


def test_per_event_200_rejection_of_all_six_v14_types_advances_watermark_and_sanitizes_diagnostics(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    accepted_events: list[dict[str, Any]] = []
    uploaded_artifacts: list[tuple[str, bytes]] = []

    class LegacyPerEventRejectTransport:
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
            del json_body, timeout
            if method == "POST" and url.endswith("/events/"):
                events = _decode_event_batch(data)
                rejected: list[dict[str, Any]] = []
                for event in events:
                    if event["type"] in V14_TYPE_VALUES:
                        suffix = (
                            f" url={SECRET_LISTEN_URL}"
                            if event["type"] == ob.OutboundEventType.CALL_MONITOR.value
                            else ""
                        )
                        rejected.append(
                            {
                                "event_id": event["event_id"],
                                "sequence": event["sequence"],
                                "code": "event_type_unknown",
                                "message": "unknown event type: " + str(event["type"]) + suffix,
                            }
                        )
                    else:
                        accepted_events.append(event)
                max_sequence = max((event["sequence"] for event in events), default=0)
                return ob.TransportResponse(
                    status_code=200,
                    body={
                        "acked_through_sequence": max_sequence,
                        "rejected": rejected,
                    },
                    headers={},
                )
            if method == "PUT" and "/artifacts/" in url:
                uploaded_artifacts.append(
                    (headers.get("X-Artifact-Kind", ""), bytes(data or b""))
                )
                return ob.TransportResponse(status_code=201, body={}, headers={})
            return ob.TransportResponse(status_code=200, body={}, headers={})

    capabilities = entrypoint_tests._capabilities()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    transport = LegacyPerEventRejectTransport()
    channel_state = ob.ChannelState()
    events_client = ob.EventsClient(
        capabilities,
        spool,
        transport,
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities,
        transport,
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities,
        transport,
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
        clock=lambda: FIXED_EMITTED_AT,
    )

    async def exercise() -> None:
        adapter.stage_changed(HarnessStage.RUNNING)
        await adapter.scenario_started(
            scenario_key="s1", world_index=0, scenario_attempt=1
        )
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-call-1")
        for event_type in ALL_V14_EVENT_TYPES:
            await adapter.emit_event(
                type_=event_type,
                stage=HarnessStage.RUNNING,
                payload=_v14_payload_for(event_type),
                flush=False,
            )
        await adapter.aflush_events()
        await adapter.aflush_events()

    try:
        with caplog.at_level(logging.DEBUG):
            asyncio.run(exercise())

        assert spool.pending_since_watermark() == []
        accepted_types = [event["type"] for event in accepted_events]
        assert ob.OutboundEventType.STAGE_CHANGED.value in accepted_types
        assert ob.OutboundEventType.SCENARIO_STARTED.value in accepted_types
        assert ob.OutboundEventType.CALL_CONNECTED.value in accepted_types
        assert accepted_types.count(ob.OutboundEventType.LOG.value) == len(
            ALL_V14_EVENT_TYPES
        )
        assert not any(event_type in V14_TYPE_VALUES for event_type in accepted_types)

        # Best-effort v1.4 event_type_unknown logs once per type, skips LOG artifacts,
        # and suppresses further emission of each rejected v1.4 type for the attempt.
        assert uploaded_artifacts == []
        assert adapter._suppressed_v14_event_types == V14_TYPE_VALUES

        _assert_listen_url_absent_from_text(
            json.dumps(accepted_events), "accepted_events"
        )
        for _kind, artifact_body in uploaded_artifacts:
            _assert_listen_url_absent_from_text(
                artifact_body.decode("utf-8", errors="replace"), "uploaded_artifact"
            )
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(tmp_path)
    finally:
        spool.close()


def test_mixed_batch_400_with_v13_transient_503_recovers_on_retry_without_leaking_listen_url(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls_made: list[list[tuple[int, str]]] = []
    v13_attempts = 0

    class Transient503After400Transport:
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
            nonlocal v13_attempts
            del method, url, headers, json_body, timeout
            events = _decode_event_batch(data)
            calls_made.append([(event["sequence"], event["type"]) for event in events])
            if any(event["type"] in V14_TYPE_VALUES for event in events):
                return ob.TransportResponse(
                    status_code=400,
                    body={
                        "error": f"event_type_unknown:{SECRET_LISTEN_URL}",
                        "message": f"unsupported v1.4 {SECRET_LISTEN_URL}",
                        "retryable": False,
                    },
                    headers={},
                )
            v13_attempts += 1
            if v13_attempts == 1:
                return ob.TransportResponse(
                    status_code=503,
                    body={
                        "error": f"temporarily_unavailable:{SECRET_LISTEN_URL}",
                        "message": f"backend busy while handling {SECRET_LISTEN_URL}",
                        "retryable": True,
                    },
                    headers={},
                )
            max_sequence = max(event["sequence"] for event in events)
            return ob.TransportResponse(
                status_code=200,
                body={"acked_through_sequence": max_sequence, "rejected": []},
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    try:
        spool.append(
            builder(
                event_id="event_1",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.CALL_MONITOR,
                payload=_v14_payload_for(ob.OutboundEventType.CALL_MONITOR),
            )
        )
        spool.append(
            builder(
                event_id="event_2",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_STARTED,
                payload={"scenario_key": "s1", "world_index": 0, "scenario_attempt": 1},
            )
        )
        spool.append(
            builder(
                event_id="event_3",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.HEARTBEAT,
                payload=_v14_payload_for(ob.OutboundEventType.HEARTBEAT),
            )
        )
        client = ob.EventsClient(
            capabilities,
            spool,
            Transient503After400Transport(),
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
        )

        with caplog.at_level(logging.DEBUG):
            first_result = client.flush()

        assert first_result.error is not None
        assert first_result.error.status_code == 503
        _assert_listen_url_absent_from_text(first_result.error.code, "error.code")
        _assert_listen_url_absent_from_text(first_result.error.message, "error.message")
        _assert_listen_url_absent_from_text(
            json.dumps(first_result.rejected), "first_result.rejected"
        )
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(tmp_path)

        second_result = client.flush()
        assert second_result.error is None
        assert second_result.delivered_count == 1
        assert second_result.acked_through_sequence == 2
        assert spool.watermark() == 2

        spool.append(
            builder(
                event_id="event_4",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.COMPLETED,
                type=ob.OutboundEventType.TERMINAL,
                payload={
                    "stage": HarnessStage.COMPLETED.value,
                    "reason": None,
                    "failure": None,
                    "scenario_counts": {
                        "passed": 1,
                        "failed": 0,
                        "errored": 0,
                        "skipped": 0,
                    },
                },
            )
        )
        third_result = client.flush()
        assert third_result.error is None
        assert third_result.delivered_count == 1
        assert third_result.acked_through_sequence == 4
        assert spool.watermark() == 4
        assert spool.pending_since_watermark() == []
        assert calls_made == [
            [
                (1, ob.OutboundEventType.CALL_MONITOR.value),
                (2, ob.OutboundEventType.SCENARIO_STARTED.value),
                (3, ob.OutboundEventType.HEARTBEAT.value),
            ],
            [(2, ob.OutboundEventType.SCENARIO_STARTED.value)],
            [(2, ob.OutboundEventType.SCENARIO_STARTED.value)],
            [(4, ob.OutboundEventType.TERMINAL.value)],
        ]
    finally:
        spool.close()


def test_mixed_batch_400_with_gap_holding_platform_advances_past_leading_v14_without_orphaning_v13(
    tmp_path: Path,
) -> None:
    v13_posts = 0

    class StrictGapHoldingTransport:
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
            nonlocal v13_posts
            del method, url, headers, json_body, timeout
            events = _decode_event_batch(data)
            if any(event["type"] in V14_TYPE_VALUES for event in events):
                return ob.TransportResponse(
                    status_code=400,
                    body={
                        "error": "event_type_unknown",
                        "message": "unknown event type: heartbeat",
                        "retryable": False,
                    },
                    headers={},
                )
            v13_posts += 1
            if v13_posts == 1:
                return ob.TransportResponse(
                    status_code=200,
                    body={"acked_through_sequence": 0, "rejected": []},
                    headers={},
                )
            max_sequence = max(event["sequence"] for event in events)
            return ob.TransportResponse(
                status_code=200,
                body={"acked_through_sequence": max_sequence, "rejected": []},
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    try:
        spool.append(
            builder(
                event_id="event_1",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.HEARTBEAT,
                payload=_v14_payload_for(ob.OutboundEventType.HEARTBEAT),
            )
        )
        spool.append(
            builder(
                event_id="event_2",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_STARTED,
                payload={"scenario_key": "s1", "world_index": 0, "scenario_attempt": 1},
            )
        )
        client = ob.EventsClient(
            capabilities,
            spool,
            StrictGapHoldingTransport(),
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
        )

        first_result = client.flush()
        assert first_result.error is None
        assert first_result.acked_through_sequence == 1
        assert spool.watermark() == 1
        assert [record.sequence for record in spool.pending_since_watermark()] == [2]

        second_result = client.flush()
        assert second_result.error is None
        assert second_result.delivered_count == 1
        assert second_result.acked_through_sequence == 2
        assert spool.watermark() == 2
        assert spool.pending_since_watermark() == []
    finally:
        spool.close()


def _build_two_scenario_job(
    scenarios: list[entrypoint_tests.FakeScenario],
) -> Any:
    return entrypoint_tests._job(parallelism=1).model_copy(
        update={
            "scenario_count": len(scenarios),
            "metadata": {
                "execution_manifest": [
                    {
                        "execution_key": scenario.scenario_key,
                        "scenario_key": scenario.scenario_key,
                        "scenario_id": scenario.scenario_id,
                        "trial_index": 1,
                        "call_execution_id": f"call-exec-{index}",
                    }
                    for index, scenario in enumerate(scenarios, start=1)
                ]
            },
        }
    )


@pytest.mark.parametrize("rejection_mode", ["http_400", "http_422", "http_200_per_event"])
def test_run_job_end_to_end_succeeds_when_older_platform_rejects_all_six_v14_events(
    caplog: pytest.LogCaptureFixture,
    rejection_mode: str,
) -> None:
    scenarios = [
        entrypoint_tests.FakeScenario(
            "s1", "platform-s1", [entrypoint_tests.FakeSubGoal("holds", True)]
        ),
        entrypoint_tests.FakeScenario(
            "s2", "platform-s2", [entrypoint_tests.FakeSubGoal("holds", True)]
        ),
    ]
    clock = entrypoint_tests._EntrypointVirtualClock()
    harness = entrypoint_tests._build_harness(
        scenarios=scenarios,
        job=_build_two_scenario_job(scenarios),
    )
    harness.deps.clock = clock.utc
    harness.deps.monotonic_clock = clock.monotonic
    harness.deps.wait_for_tick = clock.wait_for_tick

    rejected_v14_types: set[str] = set()
    mixed_batch_rejected = False
    event_notify: asyncio.Event | None = None
    loop_holder: list[asyncio.AbstractEventLoop] = []
    original_request = harness.transport.request

    def legacy_platform_request(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: bytes | Any | None = None,
        timeout: float = 30.0,
    ) -> ob.TransportResponse:
        nonlocal mixed_batch_rejected
        if "/events/" in url and method == "POST" and data is not None:
            events = _decode_event_batch(data)
            v14_events = [
                event for event in events if event["type"] in V14_TYPE_VALUES
            ]
            if v14_events:
                v13_in_batch = any(
                    event["type"] not in V14_TYPE_VALUES for event in events
                )
                if v13_in_batch:
                    mixed_batch_rejected = True
                for event in v14_events:
                    rejected_v14_types.add(event["type"])
                has_monitor = any(
                    event["type"] == ob.OutboundEventType.CALL_MONITOR.value
                    for event in v14_events
                )
                echo = f" {SECRET_LISTEN_URL}" if has_monitor else ""
                if rejection_mode in ("http_400", "http_422"):
                    status_code = 400 if rejection_mode == "http_400" else 422
                    if loop_holder and event_notify is not None:
                        loop_holder[0].call_soon_threadsafe(event_notify.set)
                    return ob.TransportResponse(
                        status_code=status_code,
                        body={
                            "error": f"event_type_unknown{echo}",
                            "message": f"unsupported v1.4 event(s){echo}",
                            "retryable": False,
                        },
                        headers={},
                    )
                rejected_entries: list[dict[str, Any]] = []
                for event in events:
                    if event["type"] in V14_TYPE_VALUES:
                        item_echo = (
                            f" {SECRET_LISTEN_URL}"
                            if event["type"] == ob.OutboundEventType.CALL_MONITOR.value
                            else ""
                        )
                        rejected_entries.append(
                            {
                                "event_id": event["event_id"],
                                "sequence": event["sequence"],
                                "code": "event_type_unknown",
                                "message": "unknown event type: " + str(event["type"]) + item_echo,
                            }
                        )
                    else:
                        harness.transport.event_records.append(event)
                max_sequence = max(event["sequence"] for event in events)
                if loop_holder and event_notify is not None:
                    loop_holder[0].call_soon_threadsafe(event_notify.set)
                return ob.TransportResponse(
                    status_code=200,
                    body={
                        "acked_through_sequence": max_sequence,
                        "rejected": rejected_entries,
                    },
                    headers={},
                )
        response = original_request(
            method,
            url,
            headers=headers,
            json_body=json_body,
            data=data,
            timeout=timeout,
        )
        if (
            "/events/" in url
            and method == "POST"
            and loop_holder
            and event_notify is not None
        ):
            loop_holder[0].call_soon_threadsafe(event_notify.set)
        return response

    harness.transport.request = legacy_platform_request  # type: ignore[method-assign]

    class AllV14EventsCallRunner(entrypoint_tests.FakeCallRunner):
        def __init__(
            self, adapter: he.OutboundAdapter, context: he.CallRunnerContext
        ) -> None:
            self._context = context
            super().__init__(adapter, delay_seconds=0.0)

        async def run(
            self,
            scenario: entrypoint_tests.FakeScenario,
            runtime: EnvironmentRuntime,
        ) -> hs.CallOutcome:
            assert event_notify is not None
            if scenario.scenario_key == "s1":
                assert self._context.call_connected is not None
                await self._context.call_connected(scenario.scenario_key, "vapi-call-1")
                assert self._context.call_monitor is not None
                await self._context.call_monitor(
                    scenario.scenario_key,
                    ob.CallMonitorProvider.VAPI.value,
                    SECRET_LISTEN_URL,
                    "2026-12-04T12:15:00.000Z",
                )
                await self._adapter.provider_paused(
                    provider="vapi",
                    status_code=429,
                    retry_after_s=5,
                    queued=1,
                )
                await self._adapter.provider_resumed(provider="vapi")
                await self._adapter.scenario_turn(
                    _v14_payload_for(
                        ob.OutboundEventType.SCENARIO_TURN,
                        scenario_key=scenario.scenario_key,
                    )
                )
                while ob.OutboundEventType.HEARTBEAT.value not in rejected_v14_types or (
                    ob.OutboundEventType.SCENARIO_TURN.value not in rejected_v14_types
                ):
                    await clock.wait_until_waiter_count(2)
                    await clock.step_to_next_deadline()
                    await asyncio.sleep(0)
                    if clock.monotonic() >= ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS:
                        await entrypoint_tests._await_event_condition(
                            lambda: (
                                ob.OutboundEventType.HEARTBEAT.value
                                in rejected_v14_types
                                and ob.OutboundEventType.SCENARIO_TURN.value
                                in rejected_v14_types
                            ),
                            event_notify,
                        )
            else:
                # Buffer a scenario_turn right before returning so it batches with v1.3/grading
                # traffic on the next immediate flush.
                await self._adapter.scenario_turn(
                    _v14_payload_for(
                        ob.OutboundEventType.SCENARIO_TURN,
                        scenario_key=scenario.scenario_key,
                    )
                )
                assert self._context.call_connected is not None
                await self._context.call_connected(scenario.scenario_key, "vapi-call-2")
            return await super().run(scenario, runtime)

    harness.deps.build_call_runner = AllV14EventsCallRunner

    async def execute() -> tuple[int, list[asyncio.Task[Any]]]:
        nonlocal event_notify
        loop_holder.append(asyncio.get_running_loop())
        clock.bind()
        event_notify = asyncio.Event()
        exit_code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        leaked_tasks = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]
        return exit_code, leaked_tasks

    try:
        with caplog.at_level(logging.DEBUG):
            exit_code, leaked_tasks = asyncio.run(execute())

        assert exit_code == he.EXIT_OK
        assert leaked_tasks == []
        assert rejected_v14_types == V14_TYPE_VALUES
        assert mixed_batch_rejected is True

        delivered_types = [record["type"] for record in harness.transport.event_records]
        assert not any(event_type in V14_TYPE_VALUES for event_type in delivered_types)
        assert delivered_types[-1] == ob.OutboundEventType.TERMINAL.value
        started_keys = {
            record["payload"]["scenario_key"]
            for record in harness.transport.event_records
            if record["type"] == ob.OutboundEventType.SCENARIO_STARTED.value
        }
        assert started_keys == {"s1", "s2"}
        connected_ids = {
            record["payload"]["provider_call_id"]
            for record in harness.transport.event_records
            if record["type"] == ob.OutboundEventType.CALL_CONNECTED.value
        }
        assert connected_ids == {"vapi-call-1", "vapi-call-2"}

        assert harness.transport.receipts[("job-1", "s1")]["status"] == "passed"
        assert harness.transport.receipts[("job-1", "s2")]["status"] == "passed"
        assert len(harness.transport.manifests) >= 1

        for artifact_bytes in harness.transport.artifacts.values():
            _assert_listen_url_absent_from_text(
                artifact_bytes.decode("utf-8", errors="replace"), "uploaded_artifact"
            )

        _assert_listen_url_absent_from_text(
            json.dumps(harness.transport.event_records), "delivered_events"
        )
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(harness.tmp)
    finally:
        shutil.rmtree(harness.tmp, ignore_errors=True)


def test_run_job_end_to_end_v14_happy_path_delivers_all_six_events_and_receipts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenarios = [
        entrypoint_tests.FakeScenario(
            "s1", "platform-s1", [entrypoint_tests.FakeSubGoal("holds", True)]
        ),
        entrypoint_tests.FakeScenario(
            "s2", "platform-s2", [entrypoint_tests.FakeSubGoal("holds", True)]
        ),
    ]
    clock = entrypoint_tests._EntrypointVirtualClock()
    harness = entrypoint_tests._build_harness(
        scenarios=scenarios,
        job=_build_two_scenario_job(scenarios),
    )
    harness.deps.clock = clock.utc
    harness.deps.monotonic_clock = clock.monotonic
    harness.deps.wait_for_tick = clock.wait_for_tick

    event_notify: asyncio.Event | None = None

    class HappyPathV14CallRunner(entrypoint_tests.FakeCallRunner):
        def __init__(
            self, adapter: he.OutboundAdapter, context: he.CallRunnerContext
        ) -> None:
            self._context = context
            super().__init__(adapter, delay_seconds=0.0)

        async def run(
            self,
            scenario: entrypoint_tests.FakeScenario,
            runtime: EnvironmentRuntime,
        ) -> hs.CallOutcome:
            assert event_notify is not None
            assert self._context.call_connected is not None
            await self._context.call_connected(
                scenario.scenario_key, f"vapi-call-{scenario.scenario_key}"
            )
            if scenario.scenario_key == "s1":
                assert self._context.call_monitor is not None
                await self._context.call_monitor(
                    scenario.scenario_key,
                    ob.CallMonitorProvider.VAPI.value,
                    SECRET_LISTEN_URL,
                    "2026-12-04T12:15:00.000Z",
                )
                await self._adapter.provider_paused(
                    provider="vapi",
                    status_code=503,
                    retry_after_s=3,
                    queued=1,
                )
                await self._adapter.provider_resumed(provider="vapi")
                await self._adapter.scenario_turn(
                    _v14_payload_for(
                        ob.OutboundEventType.SCENARIO_TURN,
                        scenario_key=scenario.scenario_key,
                    )
                )
                while not any(
                    record["type"] == ob.OutboundEventType.HEARTBEAT.value
                    for record in harness.transport.event_records
                ) or not any(
                    record["type"] == ob.OutboundEventType.SCENARIO_TURN.value
                    for record in harness.transport.event_records
                ):
                    await clock.wait_until_waiter_count(2)
                    await clock.step_to_next_deadline()
                    await asyncio.sleep(0)
                    if clock.monotonic() >= ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS:
                        await entrypoint_tests._await_event_condition(
                            lambda: (
                                any(
                                    record["type"]
                                    == ob.OutboundEventType.HEARTBEAT.value
                                    for record in harness.transport.event_records
                                )
                                and any(
                                    record["type"]
                                    == ob.OutboundEventType.SCENARIO_TURN.value
                                    for record in harness.transport.event_records
                                )
                            ),
                            event_notify,
                        )
            return await super().run(scenario, runtime)

    harness.deps.build_call_runner = HappyPathV14CallRunner

    async def execute() -> tuple[int, list[asyncio.Task[Any]]]:
        nonlocal event_notify
        loop = asyncio.get_running_loop()
        clock.bind()
        event_notify = asyncio.Event()
        entrypoint_tests._bind_transport_event_notify(
            harness.transport, loop, event_notify
        )
        exit_code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        leaked_tasks = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("alk-outbound-") and not task.done()
        ]
        return exit_code, leaked_tasks

    try:
        with caplog.at_level(logging.DEBUG):
            exit_code, leaked_tasks = asyncio.run(execute())

        assert exit_code == he.EXIT_OK
        assert leaked_tasks == []

        delivered = harness.transport.event_records
        delivered_types = {record["type"] for record in delivered}
        assert V14_TYPE_VALUES <= delivered_types
        assert {
            ob.OutboundEventType.STAGE_CHANGED.value,
            ob.OutboundEventType.SCENARIO_STARTED.value,
            ob.OutboundEventType.CALL_CONNECTED.value,
            ob.OutboundEventType.TERMINAL.value,
        } <= delivered_types
        assert delivered[-1]["type"] == ob.OutboundEventType.TERMINAL.value

        sequences = [record["sequence"] for record in delivered]
        assert sequences == list(range(1, len(delivered) + 1))
        for record in delivered:
            assert record["digest"] == ob.event_payload_digest(record["payload"])

        monitor_records = [
            record
            for record in delivered
            if record["type"] == ob.OutboundEventType.CALL_MONITOR.value
        ]
        assert len(monitor_records) == 1
        assert monitor_records[0]["payload"]["listen_url"] == SECRET_LISTEN_URL

        assert harness.transport.receipts[("job-1", "s1")]["status"] == "passed"
        assert harness.transport.receipts[("job-1", "s2")]["status"] == "passed"
        assert len(harness.transport.manifests) >= 1

        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(harness.tmp)
    finally:
        shutil.rmtree(harness.tmp, ignore_errors=True)


def test_outbound_adapter_scrubs_listen_url_from_flush_error_code_and_message(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Echoing503Transport:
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
            del method, url, headers, json_body, data, timeout
            return ob.TransportResponse(
                status_code=503,
                body={
                    "error": f"upstream_error:{SECRET_LISTEN_URL}",
                    "message": f"failed while handling {SECRET_LISTEN_URL}",
                    "retryable": True,
                },
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    transport = Echoing503Transport()
    channel_state = ob.ChannelState()
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=ob.EventsClient(
            capabilities,
            spool,
            transport,
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        ),
        results_client=ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        ),
        artifacts_client=ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        ),
        channel_state=channel_state,
        clock=lambda: FIXED_EMITTED_AT,
    )
    try:
        with caplog.at_level(logging.DEBUG):
            asyncio.run(
                adapter.call_monitor(
                    scenario_key="s1",
                    provider=ob.CallMonitorProvider.VAPI.value,
                    listen_url=SECRET_LISTEN_URL,
                    expires_at=None,
                )
            )
        assert "outbound events flush failed" in caplog.text
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(tmp_path)
    finally:
        spool.close()


def test_multi_batch_backlog_with_trailing_v14_drops_advances_watermark_across_batches(
    tmp_path: Path,
) -> None:
    delivered_sequences: list[int] = []

    class LegacySmallBatchTransport:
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
            del method, url, headers, json_body, timeout
            events = _decode_event_batch(data)
            if any(event["type"] in V14_TYPE_VALUES for event in events):
                return ob.TransportResponse(
                    status_code=422,
                    body={
                        "error": "event_type_unknown",
                        "message": "unsupported v1.4 event",
                        "retryable": False,
                    },
                    headers={},
                )
            delivered_sequences.extend(event["sequence"] for event in events)
            max_sequence = max(event["sequence"] for event in events)
            return ob.TransportResponse(
                status_code=200,
                body={"acked_through_sequence": max_sequence, "rejected": []},
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    try:
        spool.append(
            builder(
                event_id="event_1",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_STARTED,
                payload={"scenario_key": "s1", "world_index": 0, "scenario_attempt": 1},
            )
        )
        spool.append(
            builder(
                event_id="event_2",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_TURN,
                payload=_v14_payload_for(ob.OutboundEventType.SCENARIO_TURN),
            )
        )
        spool.append(
            builder(
                event_id="event_3",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_GRADING,
                payload=_v14_payload_for(ob.OutboundEventType.SCENARIO_GRADING),
            )
        )
        spool.append(
            builder(
                event_id="event_4",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.COMPLETED,
                type=ob.OutboundEventType.TERMINAL,
                payload={
                    "stage": HarnessStage.COMPLETED.value,
                    "reason": None,
                    "failure": None,
                    "scenario_counts": {
                        "passed": 1,
                        "failed": 0,
                        "errored": 0,
                        "skipped": 0,
                    },
                },
            )
        )
        client = ob.EventsClient(
            capabilities,
            spool,
            LegacySmallBatchTransport(),
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _seconds: None,
            batch_size=3,
        )

        first_result = client.flush()
        assert first_result.error is None
        assert first_result.delivered_count == 1
        assert first_result.acked_through_sequence == 3
        assert spool.watermark() == 3
        assert [record.sequence for record in spool.pending_since_watermark()] == [4]

        second_result = client.flush()
        assert second_result.error is None
        assert second_result.delivered_count == 1
        assert second_result.acked_through_sequence == 4
        assert spool.watermark() == 4
        assert spool.pending_since_watermark() == []
        assert delivered_sequences == [1, 4]
    finally:
        spool.close()


@pytest.mark.parametrize(
    ("status_code", "expected_exception_type", "expected_calls"),
    [
        (401, ob.HostedFencedError, 1),
        (403, ob.HostedFencedError, 1),
        (404, ob.HostedChannelFailedError, 3),
    ],
)
def test_events_client_scrubs_listen_url_from_fenced_and_channel_failed_exceptions(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
    expected_exception_type: type[Exception],
    expected_calls: int,
) -> None:
    call_count = 0

    class EchoingTerminalStatusTransport:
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
            nonlocal call_count
            del method, url, headers, json_body, data, timeout
            call_count += 1
            return ob.TransportResponse(
                status_code=status_code,
                body={
                    "error": f"channel_reject_{status_code}:{SECRET_LISTEN_URL}",
                    "message": f"rejected request containing {SECRET_LISTEN_URL}",
                    "retryable": False,
                },
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    channel_state = ob.ChannelState()
    try:
        spool.append(
            builder(
                event_id="event_monitor_terminal_status",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.CALL_MONITOR,
                payload=_v14_payload_for(ob.OutboundEventType.CALL_MONITOR),
            )
        )
        client = ob.EventsClient(
            capabilities,
            spool,
            EchoingTerminalStatusTransport(),
            retry_policy=ob.RetryPolicy(max_attempts=5),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        )

        with caplog.at_level(logging.DEBUG):
            with pytest.raises(expected_exception_type) as exc_info:
                client.flush()

        raised_exc = exc_info.value
        assert call_count == expected_calls
        assert raised_exc.__cause__ is None
        assert isinstance(
            raised_exc, (ob.HostedFencedError, ob.HostedChannelFailedError)
        )
        assert raised_exc.error.status_code == status_code
        _assert_listen_url_absent_from_text(raised_exc.error.code, "exc.error.code")
        _assert_listen_url_absent_from_text(
            raised_exc.error.message, "exc.error.message"
        )
        _assert_listen_url_absent_from_text(str(raised_exc), "str(exc)")
        _assert_listen_url_absent_from_text(repr(raised_exc), "repr(exc)")
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(tmp_path)

        if expected_exception_type is ob.HostedFencedError:
            assert spool._ephemeral_records == {}
            remaining = [rec.decode() for rec in spool.pending_since_watermark()]
            assert [rec["type"] for rec in remaining] == ["heartbeat"]

        with pytest.raises(expected_exception_type) as latched_info:
            client.flush()
        assert call_count == expected_calls
        assert latched_info.value is raised_exc
        _assert_listen_url_absent_from_text(
            str(latched_info.value), "latched str(exc)"
        )
    finally:
        spool.close()


@pytest.mark.parametrize(
    ("status_code", "expect_fenced", "expected_calls"),
    [
        (401, True, 1),
        (403, True, 1),
        (404, False, 3),
    ],
)
def test_outbound_adapter_scrubs_listen_url_from_latched_fenced_and_channel_failed_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
    expect_fenced: bool,
    expected_calls: int,
) -> None:
    call_count = 0

    class EchoingTerminalStatusTransport:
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
            nonlocal call_count
            del method, url, headers, json_body, data, timeout
            call_count += 1
            return ob.TransportResponse(
                status_code=status_code,
                body={
                    "error": f"channel_reject_{status_code}:{SECRET_LISTEN_URL}",
                    "message": f"rejected request containing {SECRET_LISTEN_URL}",
                    "retryable": False,
                },
                headers={},
            )

    capabilities = entrypoint_tests._capabilities()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    transport = EchoingTerminalStatusTransport()
    channel_state = ob.ChannelState()
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=ob.EventsClient(
            capabilities,
            spool,
            transport,
            retry_policy=ob.RetryPolicy(max_attempts=5),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        ),
        results_client=ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=ob.RetryPolicy(max_attempts=5),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        ),
        artifacts_client=ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=ob.RetryPolicy(max_attempts=5),
            sleep=lambda _seconds: None,
            channel_state=channel_state,
        ),
        channel_state=channel_state,
        clock=lambda: FIXED_EMITTED_AT,
    )

    async def exercise() -> None:
        await adapter.call_monitor(
            scenario_key="s1",
            provider=ob.CallMonitorProvider.VAPI.value,
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-call-1")
        await adapter.aflush_events()

    try:
        with caplog.at_level(logging.DEBUG):
            asyncio.run(exercise())

        assert call_count == expected_calls
        assert adapter.is_fenced is expect_fenced
        if expect_fenced:
            latched_exc = adapter._fenced_error
            assert isinstance(latched_exc, ob.HostedFencedError)
            assert spool._ephemeral_records == {}
            remaining = [rec.decode() for rec in spool.pending_since_watermark()]
            assert [rec["type"] for rec in remaining] == ["heartbeat"]
        else:
            latched_exc = adapter._channel_failed_error
            assert isinstance(latched_exc, ob.HostedChannelFailedError)

        assert "outbound channel latched:" in caplog.text
        _assert_listen_url_absent_from_text(latched_exc.error.code, "latched code")
        _assert_listen_url_absent_from_text(
            latched_exc.error.message, "latched message"
        )
        _assert_listen_url_absent_from_text(str(latched_exc), "str(latched_exc)")
        _assert_listen_url_absent_from_text(caplog.text, "caplog")
        _assert_listen_url_absent_from_disk(tmp_path)
    finally:
        spool.close()


def test_pre_g2_event_type_unknown_logs_once_per_type_skips_log_artifact_and_suppresses_type(
    tmp_path: Path,
) -> None:
    """Minor 1 regression: against a pre-G2 platform returning event_type_unknown on best-effort
    v1.4 types, OutboundAdapter logs once per type, uploads 0 LOG artifacts, and suppresses
    subsequent emissions of those types for the attempt."""
    accepted: list[dict[str, Any]] = []
    uploaded_artifacts: list[tuple[str, bytes]] = []
    seen_event_types_sent: list[str] = []

    class _PreG2Transport:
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
            del json_body, timeout
            if method == "POST" and url.endswith("/events/"):
                events = _decode_event_batch(data)
                rejected: list[dict[str, Any]] = []
                for event in events:
                    seen_event_types_sent.append(event["type"])
                    if event["type"] in V14_TYPE_VALUES:
                        rejected.append(
                            {
                                "event_id": event["event_id"],
                                "sequence": event["sequence"],
                                "code": "event_type_unknown",
                                "message": f"unknown event type: {event['type']}",
                            }
                        )
                    else:
                        accepted.append(event)
                max_seq = max((event["sequence"] for event in events), default=0)
                return ob.TransportResponse(
                    200,
                    {"acked_through_sequence": max_seq, "rejected": rejected},
                    {},
                )
            if method == "PUT" and "/artifacts/" in url:
                uploaded_artifacts.append((headers.get("X-Artifact-Kind", ""), bytes(data or b"")))
                return ob.TransportResponse(201, {}, {})
            return ob.TransportResponse(200, {}, {})

    capabilities = entrypoint_tests._capabilities()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    transport = _PreG2Transport()
    channel_state = ob.ChannelState()
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=ob.EventsClient(
            capabilities, spool, transport, retry_policy=ob.RetryPolicy(max_attempts=1), sleep=lambda _: None, channel_state=channel_state
        ),
        results_client=ob.ResultsClient(
            capabilities, transport, retry_policy=ob.RetryPolicy(max_attempts=1), sleep=lambda _: None, channel_state=channel_state
        ),
        artifacts_client=ob.ArtifactsClient(
            capabilities, transport, retry_policy=ob.RetryPolicy(max_attempts=1), sleep=lambda _: None, channel_state=channel_state
        ),
        channel_state=channel_state,
        clock=lambda: FIXED_EMITTED_AT,
    )

    async def exercise() -> None:
        # First batch: 3 heartbeats + 3 scenario_turns rejected as event_type_unknown.
        for idx in range(3):
            await adapter.emit_event(
                type_=ob.OutboundEventType.HEARTBEAT,
                stage=HarnessStage.RUNNING,
                payload={"active": [], "queued": idx},
                flush=False,
            )
            await adapter.emit_event(
                type_=ob.OutboundEventType.SCENARIO_TURN,
                stage=HarnessStage.RUNNING,
                payload=_v14_payload_for(ob.OutboundEventType.SCENARIO_TURN),
                flush=False,
            )
        await adapter.aflush_events()
        # Subsequent emissions of heartbeat & scenario_turn are suppressed without allocating sequences.
        seq_before = spool.next_sequence
        for idx in range(5):
            assert (
                await adapter._aemit_event(
                    stage=HarnessStage.RUNNING,
                    type_=ob.OutboundEventType.HEARTBEAT,
                    payload={"active": [], "queued": idx},
                )
                is None
            )
            assert (
                await adapter._aemit_event(
                    stage=HarnessStage.RUNNING,
                    type_=ob.OutboundEventType.SCENARIO_TURN,
                    payload=_v14_payload_for(ob.OutboundEventType.SCENARIO_TURN),
                )
                is None
            )
        assert spool.next_sequence == seq_before
        await adapter.aflush_events()

    try:
        asyncio.run(exercise())
        assert uploaded_artifacts == []
        log_events = [e for e in accepted if e["type"] == "log"]
        # Exactly 1 log per unknown type (1 for heartbeat, 1 for scenario_turn).
        assert len(log_events) == 2
        assert ob.OutboundEventType.HEARTBEAT.value in adapter._suppressed_v14_event_types
        assert ob.OutboundEventType.SCENARIO_TURN.value in adapter._suppressed_v14_event_types
    finally:
        spool.close()


@pytest.mark.parametrize("status_code", [400, 422])
def test_proxy_generic_400_or_422_never_drops_v14_events(
    tmp_path: Path, status_code: int
) -> None:
    """Minor 2 regression: a generic proxy HTTP 400/422 (without explicit event_type_unknown)
    must NEVER silently drop v1.4 records or create sequence holes."""

    class _Proxy4xxTransport:
        def request(self, *args: Any, **kwargs: Any) -> ob.TransportResponse:
            del args, kwargs
            return ob.TransportResponse(
                status_code,
                {"error": "bad_request", "message": "upstream proxy rejected body", "retryable": False},
                {},
            )

    capabilities = entrypoint_tests._capabilities()
    builder = capabilities.event_builder()
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    try:
        spool.append(
            builder(
                event_id="ev_proxy_1",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.HEARTBEAT,
                payload={"active": [], "queued": 0},
            )
        )
        spool.append(
            builder(
                event_id="ev_proxy_2",
                emitted_at=FIXED_EMITTED_AT,
                stage=HarnessStage.RUNNING,
                type=ob.OutboundEventType.SCENARIO_TURN,
                payload=_v14_payload_for(ob.OutboundEventType.SCENARIO_TURN),
            )
        )
        client = ob.EventsClient(
            capabilities,
            spool,
            _Proxy4xxTransport(),
            retry_policy=ob.RetryPolicy(max_attempts=1),
            sleep=lambda _: None,
        )
        result = client.flush()
        assert result.error is not None
        assert result.error.status_code == status_code
        assert result.dropped_records == []
        assert [rec.sequence for rec in spool.pending_since_watermark()] == [1, 2]
        assert spool.watermark() == 0
    finally:
        spool.close()
