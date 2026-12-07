from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

import httpx

from fi.simulate.agent.definition import ProviderEvidenceConfig
from fi.simulate.evidence.providers.base import EvidenceContext
from fi.simulate.evidence.providers.retell import (
    RetellEvidenceSource,
    _extract_retell_messages,
    _extract_retell_tool_calls,
)


def test_retell_tool_evidence_pairs_invocation_and_result() -> None:
    calls = _extract_retell_tool_calls(
        [
            {
                "role": "tool_call_invocation",
                "type": "custom",
                "tool_call_id": "call-1",
                "name": "record_preference",
                "arguments": '{"preference":"window"}',
                "time_sec": 4.25,
            },
            {
                "role": "tool_call_result",
                "tool_call_id": "call-1",
                "successful": True,
                "content": '{"recorded":true}',
            },
            {
                "role": "tool_call_invocation",
                "type": "end_call",
                "tool_call_id": "call-2",
                "name": "end_call",
            },
        ]
    )

    assert calls == [
        {
            "id": "call-1",
            "name": "record_preference",
            "type": "custom",
            "arguments": {"preference": "window"},
            "result": {"recorded": True},
            "ok": True,
            "at": 4.25,
        },
        {
            "id": "call-2",
            "name": "end_call",
            "type": "end_call",
            "arguments": {},
            "result": None,
            "ok": True,
            "at": None,
        },
    ]


def test_retell_transcript_events_are_normalized_to_simulator_roles() -> None:
    assert _extract_retell_messages(
        [
            {"role": "node_transition", "time_sec": 0},
            {"role": "agent", "content": " Hello there. ", "time_sec": 0.5},
            {"role": "user", "content": "Hi.", "time_sec": 1.25},
            {"role": "tool_call_result", "content": "ignored"},
        ]
    ) == [
        {"role": "assistant", "content": "Hello there.", "created_at": 0.5},
        {"role": "user", "content": "Hi.", "created_at": 1.25},
    ]


def test_retell_originator_response_uses_exact_call_id(tmp_path) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        # terminal status on the first GET so the poll exits without sleeping
        return httpx.Response(
            200, json={"call_id": "call_retell_123", "call_status": "ended"}
        )

    async def run() -> None:
        client = httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        )
        source = RetellEvidenceSource(
            ProviderEvidenceConfig(
                provider="retell",
                call_id_source="originator_response",
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run_retell",
                test_case_id="case_retell",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                call_id_hint="call_retell_123",
            )
        )
        payload = await source._locate_and_fetch_call()
        await client.aclose()
        assert payload == {"call_id": "call_retell_123", "call_status": "ended"}

    asyncio.run(run())

    assert requested_paths == ["/v2/get-call/call_retell_123"]


def test_retell_polling_window_polls_the_newest_call_by_start_time(tmp_path) -> None:
    requests: list[httpx.Request] = []
    started = datetime(2026, 7, 30, 10, 0, tzinfo=timezone.utc)
    started_ms = int(started.timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v3/list-calls":
            return httpx.Response(
                200,
                json={
                    "calls": [
                        {
                            "call_id": "earlier_dial",
                            "call_status": "not_connected",
                            "start_timestamp": started_ms + 1_000,
                        },
                        {
                            "call_id": "call_retell_456",
                            "call_status": "ongoing",
                            "start_timestamp": started_ms + 3_000,
                        },
                        {
                            "call_id": "previous",
                            "call_status": "ended",
                            "start_timestamp": started_ms - 40_000,
                            "end_timestamp": started_ms + 5_000,
                        },
                    ]
                },
            )
        if request.url.path == "/v2/get-call/call_retell_456":
            status = "ongoing" if len(requests) == 2 else "ended"
            return httpx.Response(
                200, json={"call_id": "call_retell_456", "call_status": status}
            )
        raise AssertionError(request.url.path)

    async def run():
        async with httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        ) as client:
            source = RetellEvidenceSource(
                ProviderEvidenceConfig(
                    provider="retell",
                    call_id_source="polling_window",
                    polling_window_seconds=60,
                    poll_interval_seconds=0.01,
                ),
                api_key="test-key",
                client=client,
            )
            await source.connect(
                EvidenceContext(
                    run_id="run_retell",
                    test_case_id="case_retell",
                    case_directory=tmp_path,
                    started_at=started,
                    caller_phone="+14155550100",
                )
            )
            return await source.fetch_final()

    result = asyncio.run(run())
    assert result.summary.available
    assert result.summary.metadata["call_id"] == "call_retell_456"
    assert [request.url.path for request in requests] == [
        "/v3/list-calls",
        "/v2/get-call/call_retell_456",
        "/v2/get-call/call_retell_456",
    ]
    request_payload = json.loads(requests[0].content)
    filters = request_payload["filter_criteria"]
    assert filters["start_timestamp"]["type"] == "range"
    assert filters["start_timestamp"]["op"] == "bt"
    assert filters["from_number"] == {
        "type": "string",
        "op": "eq",
        "value": "+14155550100",
    }


def test_retell_hint_path_polls_until_ended(tmp_path) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        status = "ongoing" if len(requested_paths) == 1 else "ended"
        return httpx.Response(
            200, json={"call_id": "call_retell_789", "call_status": status}
        )

    async def run():
        client = httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        )
        source = RetellEvidenceSource(
            ProviderEvidenceConfig(
                provider="retell",
                call_id_source="originator_response",
                poll_interval_seconds=0.01,
                # deadline isn't the subject here; keep it well clear of the two GETs
                poll_deadline_seconds=5.0,
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run_retell",
                test_case_id="case_retell",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                call_id_hint="call_retell_789",
            )
        )
        result = await source.fetch_final()
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert requested_paths == [
        "/v2/get-call/call_retell_789",
        "/v2/get-call/call_retell_789",
    ]
    assert result.summary.available is True


def test_retell_hint_path_not_connected_is_terminal_on_first_get(tmp_path) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return httpx.Response(
            200, json={"call_id": "call_retell_999", "call_status": "not_connected"}
        )

    async def run():
        client = httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        )
        source = RetellEvidenceSource(
            ProviderEvidenceConfig(
                provider="retell",
                call_id_source="originator_response",
                poll_interval_seconds=0.01,
                # deadline isn't the subject here; keep it well clear of the one GET
                poll_deadline_seconds=5.0,
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run_retell",
                test_case_id="case_retell",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                call_id_hint="call_retell_999",
            )
        )
        result = await source.fetch_final()
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert requested_paths == ["/v2/get-call/call_retell_999"]
    assert result.summary.available is True


def test_retell_hint_path_deadline_returns_unavailable_without_raising(
    tmp_path,
) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        # each GET sees one more transcript entry, so "the last payload" is observable
        return httpx.Response(
            200,
            json={
                "call_id": "call_retell_stuck",
                "call_status": "ongoing",
                "transcript_with_tool_calls": [{"role": "agent"}]
                * len(requested_paths),
            },
        )

    async def run():
        client = httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        )
        source = RetellEvidenceSource(
            ProviderEvidenceConfig(
                provider="retell",
                call_id_source="originator_response",
                poll_interval_seconds=0.01,
                poll_deadline_seconds=0.05,
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run_retell",
                test_case_id="case_retell",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                call_id_hint="call_retell_stuck",
            )
        )
        result = await source.fetch_final()
        await client.aclose()
        return result

    t0 = time.monotonic()
    result = asyncio.run(run())
    elapsed = time.monotonic() - t0
    assert all(path == "/v2/get-call/call_retell_stuck" for path in requested_paths)
    assert result.summary.available is False
    # deadline (0.05s / 0.01s interval) is this poll's only bound -- an ignored
    # deadline still finishes green but blows past both of these
    assert 2 <= len(requested_paths) <= 12
    assert elapsed < 1.0
    # the last payload survives the deadline: real status, not a "not matched" report
    assert result.summary.metadata["status"] == "ongoing"
    assert "reason" not in result.summary.metadata
    # pins LAST not first: each GET grew the transcript, so this only holds for the last one
    assert result.summary.metadata["message_count"] == len(requested_paths)


def test_retell_hint_path_404_on_get_call_is_unavailable_no_raise(tmp_path) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return httpx.Response(404, json={"error": "not found"})

    async def run():
        client = httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        )
        source = RetellEvidenceSource(
            ProviderEvidenceConfig(
                provider="retell",
                call_id_source="originator_response",
                poll_interval_seconds=0.01,
                poll_deadline_seconds=0.05,
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run_retell",
                test_case_id="case_retell",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                call_id_hint="call_retell_404",
            )
        )
        result = await source.fetch_final()
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert requested_paths == ["/v2/get-call/call_retell_404"]
    assert result.summary.available is False
    # hint path has no matching step; a GET failure is "failed", not "no match"
    assert result.summary.metadata.get("reason") == "retell_get_call_failed"


def test_retell_completed_is_not_terminal_and_polls_to_deadline(tmp_path) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        # "completed" is not a Retell call_status; it must not stop the poll early
        return httpx.Response(
            200, json={"call_id": "call_retell_looping", "call_status": "completed"}
        )

    async def run():
        client = httpx.AsyncClient(
            base_url="https://api.retellai.com",
            transport=httpx.MockTransport(handler),
        )
        source = RetellEvidenceSource(
            ProviderEvidenceConfig(
                provider="retell",
                call_id_source="originator_response",
                poll_interval_seconds=0.01,
                poll_deadline_seconds=0.05,
            ),
            api_key="test-key",
            client=client,
        )
        await source.connect(
            EvidenceContext(
                run_id="run_retell",
                test_case_id="case_retell",
                case_directory=tmp_path,
                started_at=datetime.now(timezone.utc),
                call_id_hint="call_retell_looping",
            )
        )
        result = await source.fetch_final()
        await client.aclose()
        return result

    t0 = time.monotonic()
    result = asyncio.run(run())
    elapsed = time.monotonic() - t0
    assert all(path == "/v2/get-call/call_retell_looping" for path in requested_paths)
    assert result.summary.available is False
    # same bound as the deadline test: "completed" never satisfies the terminal check
    assert 2 <= len(requested_paths) <= 12
    assert elapsed < 1.0
