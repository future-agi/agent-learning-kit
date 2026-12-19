"""Multi-event batching for hosted conversation event POSTs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from fi.alk.harness import hosted_conversation
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.hosted_conversation import (
    _MAX_EVENT_BATCH_SIZE,
    EVENT_SCHEMA_VERSION,
    ConversationClient,
    ConversationTransportError,
)
from fi.alk.harness.outbound import TransportError, TransportResponse
from fi.alk.harness.session import DONE, RESULT, TEXT, TOOL, Event


class _FakeTransport:
    def __init__(
        self, responses: list[TransportResponse | Exception] | None = None
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])
        self._acked = 0

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> TransportResponse:
        self.calls.append({"method": method, "url": url, "json": json_body})
        if self._responses:
            nxt = self._responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        events = (json_body or {}).get("events") or []
        if events:
            self._acked = max(self._acked, max(int(e["sequence"]) for e in events))
        return TransportResponse(
            status_code=200,
            body={"acked_through_sequence": self._acked},
            headers={},
        )


def _make_client(
    responses: list[TransportResponse | Exception] | None = None,
) -> tuple[ConversationClient, _FakeTransport]:
    caps = SimpleNamespace(
        conversation_id="conv-batch-1",
        token="tok-secret",
        turn_context={},
        auth_headers=lambda: {"Authorization": "Bearer tok-secret"},
        endpoints=SimpleNamespace(
            events="https://platform.test/conversations/conv-batch-1/events",
        ),
    )
    transport = _FakeTransport(responses)
    client = ConversationClient(caps, transport=transport, rng=lambda: 1.0)  # type: ignore[arg-type]
    return client, transport


def test_emit_batch_sends_multiple_events_in_single_post() -> None:
    client, transport = _make_client()

    sent = asyncio.run(
        client.emit_batch(
            [
                {
                    "kind": "assistant_delta",
                    "message_id": "msg-1",
                    "stage": "build",
                    "invocation_id": "inv-1",
                    "payload": {"text": "Hello world", "partial": True},
                },
                {
                    "kind": "tool_started",
                    "stage": "build",
                    "invocation_id": "inv-1",
                    "function_call_id": "call-1",
                    "payload": {"tool": "read_file", "label": "Read"},
                },
            ]
        )
    )

    assert len(transport.calls) == 1
    body = transport.calls[0]["json"]
    assert body["schema_version"] == EVENT_SCHEMA_VERSION
    assert [e["kind"] for e in body["events"]] == ["assistant_delta", "tool_started"]
    assert [e["sequence"] for e in body["events"]] == [1, 2]
    assert [e["sequence"] for e in sent] == [1, 2]
    assert client.event_watermark == 2


def test_emit_batch_chunks_above_max_batch_size() -> None:
    client, transport = _make_client()
    total = _MAX_EVENT_BATCH_SIZE + 15
    specs = [
        {"kind": "assistant_delta", "stage": "build", "payload": {"text": f"c{i}"}}
        for i in range(total)
    ]

    sent = asyncio.run(client.emit_batch(specs))

    assert len(transport.calls) == 2
    assert len(transport.calls[0]["json"]["events"]) == _MAX_EVENT_BATCH_SIZE
    assert len(transport.calls[1]["json"]["events"]) == 15
    assert [e["sequence"] for e in sent] == list(range(1, total + 1))
    assert client.event_watermark == total


def test_emit_batch_retries_identical_pending_batch_after_lost_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hosted_conversation, "_UNAVAILABLE_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(hosted_conversation, "_INITIAL_BACKOFF_SECONDS", 0.1)
    client, transport = _make_client(
        responses=[
            TransportError("network reset"),
            TransportResponse(
                status_code=200, body={"acked_through_sequence": 2}, headers={}
            ),
            TransportResponse(
                status_code=200, body={"acked_through_sequence": 3}, headers={}
            ),
        ]
    )
    batch = [
        {"kind": "assistant_delta", "stage": "build", "payload": {"text": "a"}},
        {"kind": "tool_started", "stage": "build", "payload": {"tool": "t"}},
    ]

    with pytest.raises(ConversationTransportError):
        asyncio.run(client.emit_batch(batch))

    third = asyncio.run(
        client.emit("tool_result", stage="build", payload={"tool": "t"})
    )

    assert len(transport.calls) == 3
    first_events = transport.calls[0]["json"]["events"]
    retried_events = transport.calls[1]["json"]["events"]
    assert [e["event_id"] for e in first_events] == [
        e["event_id"] for e in retried_events
    ]
    assert [e["digest"] for e in first_events] == [e["digest"] for e in retried_events]
    assert third["sequence"] == 3
    assert client.event_watermark == 3


def test_emit_batch_hashes_long_function_call_id() -> None:
    client, transport = _make_client()
    long_id = "x" * 300

    sent = asyncio.run(
        client.emit_batch(
            [
                {
                    "kind": "tool_started",
                    "stage": "build",
                    "function_call_id": long_id,
                    "payload": {"tool": "t"},
                }
            ]
        )
    )

    assert len(sent[0]["function_call_id"]) <= 255
    assert sent[0]["function_call_id"].startswith("call-")
    assert len(transport.calls) == 1


def _make_batched_runtime(
    tmp_path: Path,
    *,
    flush_window: float = 1.0,
    max_bytes: int = 2048,
) -> tuple[HostedChatRuntime, _FakeTransport]:
    client, transport = _make_client()
    runtime = HostedChatRuntime.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path / "ws"
    runtime.workspace.mkdir(parents=True, exist_ok=True)
    runtime.client = client
    runtime.conversation = SimpleNamespace(stage_name="build")  # type: ignore[assignment]
    runtime._offered_tools = MagicMock(return_value=None)  # type: ignore[method-assign]
    runtime._unoffered_calls = set()
    runtime._tool_names = {}
    runtime._nudge = None
    runtime._nudge_dirty = False
    runtime._last_health = ""
    runtime._terminal_turn_failure = None
    runtime._checkpoint_lock = asyncio.Lock()
    runtime._checkpoint = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda **_kw: asyncio.sleep(0, result=None)
    )
    runtime._delta_flush_window_seconds = flush_window
    runtime._delta_flush_max_bytes = max_bytes
    return runtime, transport


def test_pump_events_batches_coalesced_delta_with_tool_started_in_one_post(
    tmp_path: Path,
) -> None:
    runtime, transport = _make_batched_runtime(tmp_path)
    chunks = [f"part{i} " for i in range(15)]

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        for piece in chunks:
            queue.put_nowait(
                Event(kind=TEXT, text=piece, detail={"stage": "build", "partial": True})
            )
        queue.put_nowait(
            Event(
                kind=TOOL,
                tool="read_file",
                detail={"stage": "build", "call_id": "call-1", "label": "Read"},
            )
        )
        queue.put_nowait(
            Event(
                kind=RESULT,
                text="ok",
                detail={"stage": "build", "call_id": "call-1"},
            )
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-batch",
            fallback_invocation_id="inv-1",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    assert len(transport.calls) == 2
    first_batch = transport.calls[0]["json"]["events"]
    assert [e["kind"] for e in first_batch] == ["assistant_delta", "tool_started"]
    assert first_batch[0]["payload"]["text"] == "".join(chunks)
    second_batch = transport.calls[1]["json"]["events"]
    assert [e["kind"] for e in second_batch] == ["tool_result"]


def test_pump_events_batches_coalesced_delta_with_stage_change_in_one_post(
    tmp_path: Path,
) -> None:
    runtime, transport = _make_batched_runtime(tmp_path)

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        queue.put_nowait(
            Event(
                kind=TEXT, text="planning ", detail={"stage": "build", "partial": True}
            )
        )
        queue.put_nowait(
            Event(kind=TEXT, text="done.", detail={"stage": "verify", "partial": True})
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-stage",
            fallback_invocation_id="inv-1",
            emitted_text=[],
            turn_failures=[],
        )

    asyncio.run(_run())

    assert len(transport.calls) == 2
    assert [e["kind"] for e in transport.calls[0]["json"]["events"]] == [
        "assistant_delta",
        "stage_changed",
    ]
    assert transport.calls[0]["json"]["events"][0]["payload"]["text"] == "planning "
    assert [e["kind"] for e in transport.calls[1]["json"]["events"]] == [
        "assistant_delta"
    ]
    assert transport.calls[1]["json"]["events"][0]["payload"]["text"] == "done."


def test_pump_events_flushes_promptly_on_done_error(tmp_path: Path) -> None:
    runtime, transport = _make_batched_runtime(tmp_path, flush_window=5.0)
    turn_failures: list[str] = []

    async def _run() -> None:
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        queue.put_nowait(
            Event(
                kind=TEXT,
                text="partial output",
                detail={"stage": "build", "partial": True},
            )
        )
        queue.put_nowait(
            Event(
                kind=DONE,
                detail={"stage": "build", "outcome": "failed", "error": "boom"},
            )
        )
        queue.put_nowait(None)
        await runtime._pump_events(
            queue,
            assistant_message_id="msg-err",
            fallback_invocation_id="inv-1",
            emitted_text=[],
            turn_failures=turn_failures,
        )

    asyncio.run(_run())

    assert 1 <= len(transport.calls) <= 2
    delta_texts = [
        e["payload"]["text"]
        for call in transport.calls
        for e in call["json"]["events"]
        if e["kind"] == "assistant_delta"
    ]
    assert "".join(delta_texts) == "partial output"
    assert turn_failures == ["boom"]
