"""Deterministic unit tests for LV-A3b chat per-turn `scenario_turn` emission (T23)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import json
import logging
import os
import socket
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from unittest import mock

import pytest
from test_chat_call_runner import _Adapter, _ToolWorld, _context as _chat_context
from test_hosted_agent import _context as _hosted_agent_context
from test_hosted_agent import _runtime as _hosted_agent_runtime
from test_live_heartbeat_flush import (
    RecordingTransport,
    VirtualClock,
    _build_adapter,
    _wait_for_condition,
)

from fi.alk.harness import (
    chat_call_runner,
    chat_worker,
    hosted_agent,
    hosted_entrypoint,
)
from fi.alk.harness import outbound as ob
from fi.alk.harness import retell_chat_call_runner as retell
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.chat_call_runner import HostedChatCallRunner, HostedChatTarget
from fi.alk.harness.chat_turns import ChatTurnEmitter
from fi.alk.harness.hosted_scheduler import CallCancelled
from fi.alk.harness.isolated_process import (
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    encode_message,
    receive_message,
    send_message,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.process_runtime import (
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.run.conversation import (
    FINISHED,
    Exchange,
    TargetConversationEnded,
    Transcript,
)
from fi.alk.harness.world.runtime import Call
from fi.simulate.agent.wrapper import AgentResponse


@pytest.fixture(autouse=True)
def _clear_spool_registry() -> Any:
    yield
    ob.OutboundSpool._clear_registry_for_tests()


class _StepClock:
    """Deterministic virtual monotonic clock; zero real sleeps."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _http_runtime() -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="runtime-chat-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http",
                protocol="http",
                address="http://agent.invalid",
            )
        },
    )


def _retell_runtime() -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="runtime-retell-1",
        world_index=0,
        bundle_digest="sha256:" + "b" * 64,
        state=RuntimeState.READY,
        metadata={"provider_target_id": "agent_retell_clone_1"},
        endpoints={},
    )


def _retell_context(
    tmp_path: Path, **context_overrides: Any
) -> CallRunnerContext:
    base = _chat_context(tmp_path)
    job = base.job.model_copy(
        update={
            "agent": base.job.agent.model_copy(
                update={
                    "connector": "retell_chat",
                    "config": {"agent_id": "agent_retell_1"},
                }
            )
        }
    )
    return replace(
        base,
        job=job,
        target_provider_secret_values={"RETELL_API_KEY": "retell-secret-value-12345"},
        **context_overrides,
    )


def _build_adapter_with_secrets(
    tmp_path: Path,
    transport: RecordingTransport,
    *,
    extra_secret_values: tuple[str, ...] = (),
) -> hosted_entrypoint.OutboundAdapter:
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )
    if extra_secret_values:
        adapter._extra_secret_values = extra_secret_values
        adapter._event_builder = adapter._capabilities.event_builder(
            extra_secret_values=extra_secret_values
        )
    return adapter


def test_hosted_chat_runner_emits_live_monotonic_turns_with_inline_tools_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _StepClock(10.0)
    emitted: list[dict[str, Any]] = []
    seen_before_second_turn: list[int] = []
    world = _ToolWorld()

    async def capture_turn(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def fake_drive(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        actors: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del target, scenario, contract, bundle_dir, actors
        assert on_exchange is not None
        exchanges: list[Exchange] = []

        clock.advance(0.25)
        first = Exchange("customer", "Please check order 42 with token secret-token-999999")
        exchanges.append(first)
        on_exchange(first)
        await asyncio.sleep(0)
        seen_before_second_turn.append(len(emitted))

        clock.advance(0.65)
        world.calls.append(
            Call(
                name="lookup_order",
                arguments={"order_id": "42", "api_key": "secret-token-999999"},
                result={"status": "shipped"},
                ok=True,
                at=1000.0,
                ended_at=1000.125,
                runtime_ids={"call_id": "tc-1"},
            )
        )
        second = Exchange(
            "agent",
            "Order 42 is shipped via https://user:pw@internal.example/orders?tok=abc",
        )
        exchanges.append(second)
        on_exchange(second)
        await asyncio.sleep(0)

        clock.advance(0.30)
        third = Exchange(
            "actor",
            "Approved the express upgrade.",
            actor={"id": "mgr-1", "name": "Ops Manager"},
        )
        exchanges.append(third)
        on_exchange(third)

        clock.advance(0.20)
        fourth = Exchange("task", "Follow-up task trigger")
        exchanges.append(fourth)
        on_exchange(fourth)

        clock.advance(0.40)
        fifth = Exchange("agent", "Express upgrade confirmed.")
        exchanges.append(fifth)
        on_exchange(fifth)
        return Transcript(exchanges=exchanges, calls=list(world.calls), ended=FINISHED)

    context = replace(
        _chat_context(tmp_path),
        target_provider_secret_values={"TARGET_API_KEY": "secret-token-999999"},
        scenario_turn=capture_turn,
        monotonic_clock=clock,
    )
    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_args: world)
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_drive)

    outcome = asyncio.run(
        HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(
                scenario_key="order-check__t2",
                source_scenario_key="one",
                scenario_id="trial-2",
            ),
            _http_runtime(),
        )
    )

    assert outcome.turns == 5
    # Turn 0 arrived live before turn 1 even executed.
    assert seen_before_second_turn == [1]
    assert len(emitted) == 5

    for expected_turn, payload in enumerate(emitted):
        validated = ob.ScenarioTurnPayload.model_validate(payload)
        assert validated.scenario_key == "order-check__t2"
        assert validated.turn == expected_turn
        assert validated.interrupted is False
        assert validated.handoff is None
        assert len(ob.canonical_bytes(payload)) <= ob.EVENT_PAYLOAD_MAX_BYTES

    assert [item["role"] for item in emitted] == [
        ob.ScenarioTurnRole.CALLER.value,
        ob.ScenarioTurnRole.AGENT.value,
        ob.ScenarioTurnRole.CALLER.value,
        ob.ScenarioTurnRole.SYSTEM.value,
        ob.ScenarioTurnRole.AGENT.value,
    ]
    assert [item["participant"] for item in emitted] == [
        "caller",
        "chat-agent",
        "Ops Manager",
        "system",
        "chat-agent",
    ]
    assert [(item["start_ms"], item["end_ms"]) for item in emitted] == [
        (0, 250),
        (250, 900),
        (900, 1200),
        (1200, 1400),
        (1400, 1800),
    ]
    assert "secret-token-999999" not in emitted[0]["text"]
    assert "user:pw@" not in emitted[1]["text"]
    assert len(emitted[1]["tool_calls"]) == 1
    assert emitted[1]["tool_calls"][0]["id"] == "tc-1"
    assert emitted[1]["tool_calls"][0]["name"] == "lookup_order"
    assert emitted[1]["tool_calls"][0]["status"] == ob.ScenarioTurnToolCallStatus.OK.value
    assert emitted[1]["tool_calls"][0]["latency_ms"] == 125
    assert "secret-token-999999" not in emitted[1]["tool_calls"][0]["args_preview"]
    # Tool calls are not re-emitted on later agent turns.
    assert emitted[4]["tool_calls"] == []


def test_hosted_agent_runner_drains_partial_turns_on_real_stop_cancel_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drives the real Stop path: task.cancel() with stop_requested=True -> _stopped_call uncancel -> drain."""
    clock = _StepClock(50.0)
    emitted: list[dict[str, Any]] = []
    stopped = {"value": False}
    turns_queued = asyncio.Event()
    emit_gate = asyncio.Event()

    async def gated_capture_turn(payload: Mapping[str, Any]) -> None:
        await emit_gate.wait()
        emitted.append(dict(payload))

    monkeypatch.setattr(hosted_agent, "_client", lambda: None)
    monkeypatch.setattr(hosted_agent, "_clear_tool_trace_calls", lambda _dsn: None)
    monkeypatch.setattr(hosted_agent, "_read_tool_trace", lambda _runtime: ())

    async def fake_converse(
        _agent: Any,
        _scenario: Any,
        _contract: Any,
        *,
        world_root: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del world_root
        assert on_exchange is not None
        clock.advance(0.15)
        ex0 = Exchange("customer", "Refund order 1043")
        on_exchange(ex0)
        clock.advance(0.35)
        ex1 = Exchange("agent", "Checking order 1043 now.")
        on_exchange(ex1)
        transcript = Transcript(exchanges=[ex0, ex1])
        turns_queued.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            setattr(exc, "partial_transcript", transcript)
            raise
        return transcript

    monkeypatch.setattr(hosted_agent, "converse", fake_converse)
    context = replace(
        _hosted_agent_context(tmp_path, usage=None),
        stop_requested=lambda: stopped["value"],
        scenario_turn=gated_capture_turn,
        monotonic_clock=clock,
    )
    runner = hosted_agent.HostedAgentCallRunner(_Adapter(), context)

    async def exercise() -> CallCancelled:
        task = asyncio.create_task(
            runner.run(
                SimpleNamespace(
                    scenario_key="hosted-agent__t1",
                    source_scenario_key="one",
                    scenario_id="id-1",
                ),
                _hosted_agent_runtime(),
            )
        )
        await turns_queued.wait()
        # Neither turn has finished emitting yet; now trigger a real user Stop cancel.
        assert emitted == []
        stopped["value"] = True
        task.cancel()
        # Allow drain() to deliver both queued turns after _stopped_call uncancels the task.
        emit_gate.set()
        with pytest.raises(CallCancelled) as raised:
            await task
        return raised.value

    cancelled = asyncio.run(exercise())
    assert cancelled.partial is not None
    assert len(emitted) == 2
    assert [item["turn"] for item in emitted] == [0, 1]
    assert [item["role"] for item in emitted] == ["caller", "agent"]
    assert [item["participant"] for item in emitted] == ["caller", "a"]
    assert [(item["start_ms"], item["end_ms"]) for item in emitted] == [(0, 150), (150, 500)]
    for item in emitted:
        ob.ScenarioTurnPayload.model_validate(item)


def test_retell_chat_runner_emits_turns_including_tool_calls_and_final_ended_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _StepClock(200.0)
    emitted: list[dict[str, Any]] = []
    world = _ToolWorld()

    async def capture_turn(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    responses = iter(
        [
            AgentResponse(
                content="Your balance is $124.",
                tool_calls=[
                    {
                        "id": "retell-tc-1",
                        "name": "lookup_balance",
                        "arguments": {"account_id": "acc-1"},
                    }
                ],
                tool_responses=[
                    {
                        "tool_call_id": "retell-tc-1",
                        "content": json.dumps({"balance": 124}),
                        "success": True,
                    }
                ],
                metadata={"external_agent": {"success": True}},
            ),
            AgentResponse(
                content="You are all set. Goodbye!",
                tool_calls=[
                    {
                        "id": "retell-tc-2",
                        "name": "close_ticket",
                        "arguments": {"ticket_id": "t-9"},
                    }
                ],
                tool_responses=[
                    {
                        "tool_call_id": "retell-tc-2",
                        "content": "HTTP 503 unavailable",
                        "success": False,
                        "error": "HTTP 503 unavailable",
                    }
                ],
                metadata={
                    "external_agent": {"success": True},
                    "conversation_ended": True,
                },
            ),
        ]
    )

    class FakeRetellWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            self.closed = False

        async def call(self, _input: Any) -> AgentResponse:
            return next(responses)

        async def aclose(self) -> None:
            self.closed = True

    async def drive_real_target(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        on_exchange: Any = None,
    ) -> Transcript:
        del scenario, contract, bundle_dir
        assert on_exchange is not None
        transcript = Transcript()

        def emit_exchange(speaker: str, text: str) -> None:
            exchange = Exchange(speaker, text)
            transcript.exchanges.append(exchange)
            on_exchange(exchange)

        clock.advance(0.1)
        emit_exchange("customer", "What is my balance?")
        clock.advance(0.4)
        reply = await target.say("What is my balance?")
        emit_exchange("agent", reply)

        clock.advance(0.2)
        emit_exchange("customer", "Thanks, close the ticket.")
        clock.advance(0.3)
        try:
            await target.say("Thanks, close the ticket.")
        except TargetConversationEnded as ended:
            if ended.final_message:
                emit_exchange("agent", ended.final_message)
        transcript.calls = list(target.world.calls)
        transcript.ended = FINISHED
        return transcript

    monkeypatch.setattr(retell, "RetellChatWrapper", FakeRetellWrapper)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: world)
    monkeypatch.setattr(retell, "_drive_conversation", drive_real_target)

    context = _retell_context(
        tmp_path,
        scenario_turn=capture_turn,
        monotonic_clock=clock,
    )
    outcome = asyncio.run(
        retell.RetellChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(
                scenario_key="retell-balance__t1",
                source_scenario_key="one",
                scenario_id="retell-1",
            ),
            _retell_runtime(),
        )
    )

    assert outcome.turns == 4
    assert [item["turn"] for item in emitted] == [0, 1, 2, 3]
    assert [item["role"] for item in emitted] == ["caller", "agent", "caller", "agent"]
    assert [item["text"] for item in emitted] == [
        "What is my balance?",
        "Your balance is $124.",
        "Thanks, close the ticket.",
        "You are all set. Goodbye!",
    ]
    assert [(item["start_ms"], item["end_ms"]) for item in emitted] == [
        (0, 100),
        (100, 500),
        (500, 700),
        (700, 1000),
    ]
    assert emitted[1]["tool_calls"][0]["name"] == "lookup_balance"
    assert emitted[1]["tool_calls"][0]["status"] == "ok"
    assert emitted[3]["tool_calls"][0]["name"] == "close_ticket"
    assert emitted[3]["tool_calls"][0]["status"] == "error"
    assert "HTTP 503" in emitted[3]["tool_calls"][0]["result_preview"]
    for item in emitted:
        ob.ScenarioTurnPayload.model_validate(item)


def test_silent_final_agent_tool_calls_are_emitted_on_drain() -> None:
    """F11: tool calls from a silent final turn (e.g. TargetConversationEnded()) flush on drain."""
    clock = _StepClock(0.0)
    emitted: list[dict[str, Any]] = []
    world_calls: list[Call] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="silent-end__t1",
            emit=capture,
            agent_name="closer-agent",
            world_calls=world_calls,
            monotonic_clock=clock,
        )
        clock.advance(0.1)
        emitter.on_exchange(Exchange("customer", "Please hang up and close account."))
        clock.advance(0.25)
        world_calls.append(
            Call(
                name="close_account",
                arguments={"account_id": "acc-99"},
                result={"closed": True},
                ok=True,
                runtime_ids={"call_id": "close-1"},
            )
        )
        # Target ended silently (no agent Exchange recorded before drain).
        await emitter.drain()

    asyncio.run(exercise())

    assert len(emitted) == 2
    assert emitted[0]["role"] == "caller"
    assert emitted[1]["turn"] == 1
    assert emitted[1]["role"] == "agent"
    assert emitted[1]["participant"] == "closer-agent"
    assert emitted[1]["text"] == ""
    assert emitted[1]["start_ms"] == 100
    assert emitted[1]["end_ms"] == 350
    assert len(emitted[1]["tool_calls"]) == 1
    assert emitted[1]["tool_calls"][0]["name"] == "close_account"
    for item in emitted:
        ob.ScenarioTurnPayload.model_validate(item)


def test_redact_all_declared_secrets_before_truncation_and_enforce_32kb_cap(
    tmp_path: Path,
) -> None:
    """F1 + F4 + T23: declared secrets unknown to the worker straddling cut boundaries are masked
    before final 4000-char / 500-char / 32 KB truncation (fails if truncation runs before redaction)."""
    clock = _StepClock(0.0)
    transport = RecordingTransport()
    declared_secret = "TOOLSECRET_1234567890ABCDEF"
    secret_prefix = "TOOLSECR"
    adapter = _build_adapter_with_secrets(
        tmp_path,
        transport,
        extra_secret_values=(declared_secret,),
    )

    # Place the declared secret at index 3980 so `TOOLSECR` (chars 3980..3988) sits INSIDE the
    # kept prefix while the remainder crosses the 4000-char cut (3988 + len("…[truncated]") == 4000).
    # If truncation ran before parent redaction, `TOOLSECR` would survive verbatim and `***` would be absent.
    text_straddling_cut = ("a" * 3980) + declared_secret + ("b" * 1000)

    # Same for tool result_preview straddling the 500-char preview cut (488 + 12 == 500).
    preview_straddling_cut = ("p" * 480) + declared_secret + ("q" * 1000)

    world_calls = [
        Call(
            name="read_vault",
            arguments={"query": "x"},
            result=preview_straddling_cut,
            ok=True,
            runtime_ids={"call_id": "vault-1"},
        )
    ]

    many_calls = [
        Call(
            name=("tool_" + "n" * 300),
            arguments={"blob": "x" * 100_000},
            result={"output": "y" * 100_000},
            ok=True,
            runtime_ids={"call_id": "id_" + "z" * 200},
        )
        for _ in range(110)
    ]

    async def exercise() -> None:
        # Worker-side emitter does NOT know `declared_secret` (only target secrets live in worker).
        emitter = ChatTurnEmitter(
            scenario_key="redact-before-cut__t1",
            emit=adapter.scenario_turn,
            agent_name="A" * 180,
            secret_values=(),
            world_calls=world_calls,
            monotonic_clock=clock,
        )
        emitter._seen_calls = 0

        clock.advance(0.1)
        emitter.on_exchange(Exchange("agent", text_straddling_cut))

        # Second turn: > 100 tool calls + multi-byte emoji text exceeding 32 KB.
        world_calls.extend(many_calls)
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "🎉" * 4500))
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    records = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(records) == 2

    first_turn = records[0]
    assert first_turn["truncated"] is True
    assert len(first_turn["text"]) <= ob.SCENARIO_TURN_TEXT_MAX_CHARS
    assert secret_prefix not in first_turn["text"]
    assert "***" in first_turn["text"]
    assert len(first_turn["tool_calls"]) == 1
    result_preview = first_turn["tool_calls"][0]["result_preview"]
    assert len(result_preview) <= ob.SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS
    assert secret_prefix not in result_preview
    assert "***" in result_preview
    assert len(ob.canonical_bytes(first_turn)) <= ob.EVENT_PAYLOAD_MAX_BYTES
    ob.ScenarioTurnPayload.model_validate(first_turn)

    second_turn = records[1]
    assert second_turn["truncated"] is True
    assert len(second_turn["participant"]) <= ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS
    assert len(second_turn["text"]) <= ob.SCENARIO_TURN_TEXT_MAX_CHARS
    assert len(second_turn["tool_calls"]) <= ob.SCENARIO_TURN_MAX_TOOL_CALLS
    assert len(ob.canonical_bytes(second_turn)) <= ob.EVENT_PAYLOAD_MAX_BYTES
    ob.ScenarioTurnPayload.model_validate(second_turn)


def test_emitter_caps_tool_call_count_and_preserves_uncut_fields_for_parent_redaction() -> None:
    """Slices >100 tool calls before serialization while leaving strings uncut for parent redaction."""
    emitted: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    sentinel_secret = "DECLARED_SECRET_" + ("S" * 900)
    calls = [
        Call(
            name=f"tool_{index}",
            arguments={"i": index},
            result=("r" * 410) + sentinel_secret if index == 0 else "",
            ok=True,
        )
        for index in range(120)
    ]

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="bound-count__t1",
            emit=capture,
            world_calls=calls,
        )
        emitter._seen_calls = 0
        emitter.on_exchange(Exchange("agent", "Done."))
        await emitter.drain()

    asyncio.run(exercise())

    assert len(emitted) == 1
    payload = emitted[0]
    assert payload["truncated"] is True
    assert len(payload["tool_calls"]) == ob.SCENARIO_TURN_MAX_TOOL_CALLS
    # Worker did not cut the string mid-secret; the full declared secret reaches the parent intact.
    assert sentinel_secret in payload["tool_calls"][0]["result_preview"]


def test_hundred_tool_calls_with_secrets_crossing_preview_and_arbitrary_length_boundaries(
    tmp_path: Path,
) -> None:
    """R2 regression: 100 tool calls with short siblings (< 32 KB total) and declared secrets
    crossing char 419 and char 488 (including a 1219-char secret) are masked completely before any cut."""
    clock = _StepClock(0.0)
    transport = RecordingTransport()
    short_secret = "TOOLSECRET_1234567890ABCDEF"
    long_secret = "LONGDECLAREDSECRET_" + ("Z" * 1200)
    adapter = _build_adapter_with_secrets(
        tmp_path,
        transport,
        extra_secret_values=(short_secret, long_secret),
    )

    hundred_calls = [
        Call(
            name=("n" * 245) + short_secret,
            arguments={},
            # Crosses the former 419-char preview_bound while staying under 500 chars and 32 KB total.
            result=("p" * 410) + short_secret,
            ok=True,
            runtime_ids={"call_id": ("i" * 120) + short_secret},
        ),
        Call(
            name="tool_1",
            arguments={},
            # Crosses the 500-char preview boundary with an arbitrarily long (1219-char) secret.
            result=("q" * 480) + long_secret + "trailing",
            ok=True,
            runtime_ids={"call_id": "c-1"},
        ),
        *(
            Call(
                name=f"tool_{index}",
                arguments={},
                result="",
                ok=True,
                runtime_ids={"call_id": f"c-{index}"},
            )
            for index in range(2, 100)
        ),
    ]

    async def exercise() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="hundred-calls-secret__t1",
            emit=adapter.scenario_turn,
            agent_name=("a" * 112) + short_secret,
            secret_values=(),
            world_calls=hundred_calls,
            monotonic_clock=clock,
        )
        emitter._seen_calls = 0
        clock.advance(0.1)
        emitter.on_exchange(Exchange("agent", "Completed 100 tool calls."))
        await emitter.drain()
        await adapter.aflush_events()

    asyncio.run(exercise())

    records = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(records) == 1
    payload = records[0]
    assert len(payload["tool_calls"]) == 100
    assert len(ob.canonical_bytes(payload)) <= ob.EVENT_PAYLOAD_MAX_BYTES

    assert "TOOLSECR" not in payload["participant"]
    assert payload["participant"] == ("a" * 112) + "***"
    assert "TOOLSECR" not in payload["tool_calls"][0]["id"]
    assert payload["tool_calls"][0]["id"] == ("i" * 120) + "***"
    assert "TOOLSECR" not in payload["tool_calls"][0]["name"]
    assert payload["tool_calls"][0]["name"] == ("n" * 245) + "***"

    preview_0 = payload["tool_calls"][0]["result_preview"]
    assert "TOOLSECR" not in preview_0
    assert preview_0 == ("p" * 410) + "***"

    preview_1 = payload["tool_calls"][1]["result_preview"]
    assert "LONGDECLARED" not in preview_1
    assert "ZZZZ" not in preview_1
    assert preview_1 == ("q" * 480) + "***trailing"

    ob.ScenarioTurnPayload.model_validate(payload)


def test_hosted_chat_runner_cancels_actors_before_draining_turn_emitter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F12: actor cancellation/settle runs before slow turn_emitter.drain()."""
    events: list[str] = []
    drain_gate = asyncio.Event()

    async def slow_emit(_payload: Mapping[str, Any]) -> None:
        await drain_gate.wait()
        events.append("turn_emitted")

    class FakeDispatcher:
        pre_run = False
        briefs: dict[str, str] = {}

        async def replay(self) -> None:
            return None

        async def run(self) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("actor_cancelled")
                raise

        async def settle(self) -> None:
            events.append("actor_settled")
            # Release drain only AFTER actors are cancelled and settled; if drain ran before
            # acting.cancel(), this test would time out / order would invert.
            drain_gate.set()

        def record(self) -> list[dict[str, Any]]:
            return []

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def fake_drive(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        actors: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del target, scenario, contract, bundle_dir, actors
        assert on_exchange is not None
        await asyncio.sleep(0)
        ex = Exchange("customer", "Hello")
        on_exchange(ex)
        return Transcript(exchanges=[ex], ended=FINISHED)

    from fi.alk.harness import actor_dispatch

    monkeypatch.setattr(actor_dispatch, "build_dispatcher", lambda *_a, **_kw: FakeDispatcher())
    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_drive)

    context = replace(_chat_context(tmp_path), scenario_turn=slow_emit)
    outcome = asyncio.run(
        HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(scenario_key="actor-order__t1", source_scenario_key="one", scenario_id="ao-1"),
            _http_runtime(),
        )
    )

    assert outcome.turns == 1
    assert events == ["actor_cancelled", "actor_settled", "turn_emitted"]


def test_best_effort_error_isolation_never_aborts_chat_on_emit_clock_or_drain_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    emitted: list[dict[str, Any]] = []
    call_count = 0

    async def flaky_emit(payload: Mapping[str, Any]) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("platform spool rejected")
        emitted.append(dict(payload))

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def fake_drive(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        actors: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del target, scenario, contract, bundle_dir, actors
        assert on_exchange is not None
        exchanges = [
            Exchange("customer", "First line"),
            Exchange("agent", "Second line (emit fails)"),
            Exchange("customer", "Third line still emits"),
        ]
        for exchange in exchanges:
            on_exchange(exchange)
        return Transcript(exchanges=exchanges, ended=FINISHED)

    context = replace(_chat_context(tmp_path), scenario_turn=flaky_emit)
    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_drive)

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.chat_turns"):
        outcome = asyncio.run(
            HostedChatCallRunner(_Adapter(), context).run(
                SimpleNamespace(scenario_key="best-effort__t1", source_scenario_key="one", scenario_id="id-be"),
                _http_runtime(),
            )
        )

    assert outcome.turns == 3
    assert [item["turn"] for item in emitted] == [0, 2]
    assert "scenario_turn_emit_failed" in caplog.text

    # Broken monotonic clock inside on_exchange also never raises.
    ticks = iter([1.0])

    def broken_clock() -> float:
        try:
            return next(ticks)
        except StopIteration:
            raise RuntimeError("clock unavailable") from None

    async def test_broken_clock_and_hung_drain() -> None:
        broken_emitter = ChatTurnEmitter(
            scenario_key="clock-fail",
            emit=flaky_emit,
            monotonic_clock=broken_clock,
        )
        broken_emitter.on_exchange(Exchange("customer", "Does not crash"))
        await broken_emitter.drain()

        # Hung emit hits bounded drain timeout=0 without hanging or raising.
        blocked = asyncio.Event()

        async def hung_emit(_payload: Mapping[str, Any]) -> None:
            await blocked.wait()

        hung_emitter = ChatTurnEmitter(
            scenario_key="hung-drain",
            emit=hung_emit,
            drain_timeout_seconds=0.0,
        )
        hung_emitter.on_exchange(Exchange("customer", "Queued turn"))
        await asyncio.sleep(0)
        await hung_emitter.drain()
        assert hung_emitter._worker is not None and hung_emitter._worker.done()

    asyncio.run(test_broken_clock_and_hung_drain())


def test_parent_turn_bridge_does_not_deadlock_constrained_default_executor(
    tmp_path: Path,
) -> None:
    """F2: concurrent isolated turn serves never block default executor threads waiting on `to_thread`."""
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    async def exercise() -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        # Deliberately constrain the default executor to 2 threads while 8 trials serve concurrently.
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(executor)
        try:
            bridges = [
                chat_worker._ScenarioTurnBridge(
                    adapter.scenario_turn, f"parallel-{index}", loop
                )
                for index in range(8)
            ]

            async def send_one(index: int, bridge: chat_worker._ScenarioTurnBridge) -> None:
                req = {
                    "op": "scenario_turn",
                    "seq": 0,
                    "payload": {
                        "scenario_key": "ignored",
                        "turn": 0,
                        "role": "caller",
                        "participant": "caller",
                        "start_ms": 0,
                        "end_ms": 10,
                        "text": f"hello {index}",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                }
                # Runs `bridge.serve` via `asyncio.to_thread` just like `isolated_process._serve`.
                reply = await asyncio.to_thread(bridge.serve, req)
                assert reply == {"seq": 0}

            await asyncio.gather(
                *(send_one(index, bridge) for index, bridge in enumerate(bridges))
            )
            await asyncio.gather(*(bridge.drain() for bridge in bridges))
            await adapter.aflush_events()
            return list(transport.event_records)
        finally:
            executor.shutdown(wait=True)

    records = asyncio.run(exercise())
    keys = sorted(
        rec["payload"]["scenario_key"]
        for rec in records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    )
    assert keys == [f"parallel-{index}" for index in range(8)]


def test_chat_worker_ipc_bridges_turns_pins_scenario_key_and_recovers_from_slow_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2 + F3 + F14: pins scenario_key, recovers after ack timeout without latching, and
    completes IsolatedChatCallRunner -> chat_worker.main even when parent scenario_turn is slow."""
    # 1. Direct socketpair round-trip: pins scenario_key, ignores unknown ops, tolerates parent error.
    worker_end, harness_end = socket.socketpair()
    received: list[dict[str, Any]] = []

    async def parent_emit(payload: Mapping[str, Any]) -> None:
        if payload.get("turn") == 1:
            raise RuntimeError("transient parent failure")
        received.append(dict(payload))

    async def run_socketpair() -> None:
        loop = asyncio.get_running_loop()
        bridge = chat_worker._ScenarioTurnBridge(parent_emit, "pinned-key__t1", loop)
        announcer = chat_worker._ChatTurnAnnouncer(worker_end.detach())

        def server_thread() -> None:
            try:
                while True:
                    req = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
                    reply = bridge.serve(req)
                    send_message(harness_end, encode_message(reply))
            except (EOFError, OSError):
                return

        thread = threading.Thread(target=server_thread, daemon=True)
        thread.start()
        try:
            await announcer({"scenario_key": "spoofed-key", "turn": 0, "text": "hello"})
            await announcer({"scenario_key": "spoofed-key", "turn": 1, "text": "boom"})
            await announcer({"scenario_key": "spoofed-key", "turn": 2, "text": "after-boom"})
            # Unknown op directly on bridge is ignored.
            assert bridge.serve({"op": "other", "seq": 9, "payload": {"turn": 99}}) == {"seq": 9}
        finally:
            announcer.close()
            harness_end.close()
            thread.join(timeout=2.0)
            await bridge.drain()

    asyncio.run(run_socketpair())
    assert [(item["scenario_key"], item["turn"]) for item in received] == [
        ("pinned-key__t1", 0),
        ("pinned-key__t1", 2),
    ]

    # 2. F3: Ack timeout on turn 0 does NOT latch channel broken; turns 0, 1, and 2 all arrive.
    slow_worker, slow_parent = socket.socketpair()
    slow_received: list[int] = []
    release_first_ack = threading.Event()
    first_req_seen = threading.Event()

    async def run_slow_ack_recovery() -> None:
        # Reduced timeout triggers a controlled ack timeout on turn 0 without blocking long.
        announcer = chat_worker._ChatTurnAnnouncer(
            slow_worker.detach(), timeout_seconds=0.02
        )

        def delayed_server() -> None:
            try:
                while True:
                    req = receive_message(slow_parent, limit=MAX_CHANNEL_MESSAGE_BYTES)
                    turn = int(req["payload"]["turn"])
                    slow_received.append(turn)
                    if turn == 0:
                        first_req_seen.set()
                        release_first_ack.wait(timeout=2.0)
                    send_message(slow_parent, encode_message({"seq": req["seq"]}))
            except (EOFError, OSError):
                return

        thread = threading.Thread(target=delayed_server, daemon=True)
        thread.start()
        try:
            await announcer({"scenario_key": "s", "turn": 0})
            assert first_req_seen.is_set()
            assert announcer._broken is False
            release_first_ack.set()
            await announcer({"scenario_key": "s", "turn": 1})
            await announcer({"scenario_key": "s", "turn": 2})
            assert announcer._broken is False
        finally:
            announcer.close()
            slow_parent.close()
            thread.join(timeout=2.0)

    asyncio.run(run_slow_ack_recovery())
    assert slow_received == [0, 1, 2]

    # 3. Closed channel never fails chat_worker emission.
    closed_worker, closed_parent = socket.socketpair()
    closed_parent.close()
    broken_announcer = chat_worker._ChatTurnAnnouncer(closed_worker.detach())
    asyncio.run(broken_announcer({"scenario_key": "x", "turn": 0}))
    assert broken_announcer._broken is True
    broken_announcer.close()

    # 4. F14: Full IsolatedChatCallRunner -> chat_worker.main where parent `scenario_turn` is
    # blocked past a reduced child timeout; later turns still arrive and main() returns cleanly.
    bridged: list[dict[str, Any]] = []
    first_turn_blocked = asyncio.Event()
    release_slow_parent = asyncio.Event()

    async def slow_parent_capture(payload: Mapping[str, Any]) -> None:
        if payload.get("turn") == 0:
            first_turn_blocked.set()
            await release_slow_parent.wait()
        bridged.append(dict(payload))

    monkeypatch.setattr(chat_worker, "_CHAT_TURN_IPC_TIMEOUT_SECONDS", 0.02)

    async def in_process_worker_with_ipc(
        module: str,
        payload: dict[str, Any],
        *,
        environ: Mapping[str, str],
        work_directory: Path,
        pass_fds: tuple[int, ...] = (),
        stop_requested: Any = None,
        serve: Any = None,
    ) -> dict[str, Any]:
        del work_directory, pass_fds, stop_requested
        assert module == "fi.alk.harness.chat_worker"
        assert serve is not None
        child_sock, parent_sock = socket.socketpair()
        result_path = tmp_path / "ipc-worker-result.json"

        def parent_loop() -> None:
            try:
                while True:
                    req = receive_message(parent_sock, limit=MAX_CHANNEL_MESSAGE_BYTES)
                    reply = serve(req)
                    send_message(parent_sock, encode_message(reply))
            except (EOFError, OSError):
                return

        listener = threading.Thread(target=parent_loop, daemon=True)
        listener.start()
        worker_env = {**dict(environ), CHANNEL_FD_ENV: str(child_sock.detach())}
        try:
            with (
                mock.patch.dict(os.environ, worker_env, clear=True),
                mock.patch.object(
                    chat_worker.sys, "stdin", io.StringIO(json.dumps(payload))
                ),
                mock.patch.object(
                    chat_worker.sys, "argv", ["chat_worker", str(result_path)]
                ),
            ):
                await chat_worker.main()
        finally:
            release_slow_parent.set()
            with contextlib.suppress(OSError):
                parent_sock.shutdown(socket.SHUT_RDWR)
            parent_sock.close()
            listener.join(timeout=2.0)
        return json.loads(result_path.read_text(encoding="utf-8"))

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def three_turn_drive(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        actors: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del target, scenario, contract, bundle_dir, actors
        assert on_exchange is not None
        exchanges = [
            Exchange("customer", "Hi over IPC"),
            Exchange("agent", "Hello back over IPC"),
            Exchange("customer", "Thanks!"),
        ]
        on_exchange(exchanges[0])
        await first_turn_blocked.wait()
        # Parent scenario_turn is still blocked on turn 0 while worker emits turns 1 and 2.
        on_exchange(exchanges[1])
        on_exchange(exchanges[2])
        return Transcript(exchanges=exchanges, ended=FINISHED)

    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", three_turn_drive)
    monkeypatch.setattr(chat_worker, "run_json_worker", in_process_worker_with_ipc)

    iso_context = replace(_chat_context(tmp_path), scenario_turn=slow_parent_capture)
    outcome = asyncio.run(
        chat_worker.IsolatedChatCallRunner(_Adapter(), iso_context).run(
            SimpleNamespace(
                scenario_key="isolated-chat__t1",
                source_scenario_key="one",
                scenario_id="iso-1",
            ),
            _http_runtime(),
        )
    )

    assert outcome.turns == 3
    assert [
        (item["scenario_key"], item["turn"], item["role"], item["text"])
        for item in bridged
    ] == [
        ("isolated-chat__t1", 0, "caller", "Hi over IPC"),
        ("isolated-chat__t1", 1, "agent", "Hello back over IPC"),
        ("isolated-chat__t1", 2, "caller", "Thanks!"),
    ]
    for item in bridged:
        ob.ScenarioTurnPayload.model_validate(item)


def test_outbound_adapter_spools_chat_turns_for_periodic_flush_within_2_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = VirtualClock()
    transport = RecordingTransport(clock=clock)
    adapter = _build_adapter(
        tmp_path,
        transport,
        clock=clock,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def fake_drive(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        actors: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del target, scenario, contract, bundle_dir, actors
        assert on_exchange is not None
        clock.advance(0.2)
        ex0 = Exchange("customer", "Need invoice copy")
        on_exchange(ex0)
        clock.advance(0.3)
        ex1 = Exchange("agent", "Sent your invoice copy.")
        on_exchange(ex1)
        return Transcript(exchanges=[ex0, ex1], ended=FINISHED)

    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_drive)

    async def exercise() -> tuple[int, list[dict[str, Any]], float]:
        loop = asyncio.get_running_loop()
        notify = asyncio.Event()
        clock.bind(loop)
        transport.bind_notify(loop, notify)

        adapter.start_background_loops()
        await clock.wait_until_waiter_count(1)

        context = replace(
            _chat_context(tmp_path),
            scenario_turn=adapter.scenario_turn,
            monotonic_clock=clock.monotonic,
        )
        await HostedChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(
                scenario_key="invoice-chat__t1",
                source_scenario_key="one",
                scenario_id="inv-1",
            ),
            _http_runtime(),
        )

        # Turns are spooled without forcing an immediate network POST.
        batches_before_tick = len(transport.event_batches)

        # Stepping to the periodic flush deadline (1.5 s <= 2.0 s) delivers both turns.
        flushed_at = await clock.step_to_next_deadline()
        await _wait_for_condition(
            lambda: len(transport.event_records) >= 2,
            notify,
        )
        await adapter.stop_background_loops()
        return batches_before_tick, list(transport.event_records), flushed_at

    batches_before_tick, records, flushed_at = asyncio.run(exercise())

    assert batches_before_tick == 0
    assert flushed_at <= 2.0
    assert [record["type"] for record in records] == ["scenario_turn", "scenario_turn"]
    assert [record["stage"] for record in records] == [
        HarnessStage.RUNNING.value,
        HarnessStage.RUNNING.value,
    ]
    assert [record["payload"]["turn"] for record in records] == [0, 1]
    assert [record["payload"]["role"] for record in records] == ["caller", "agent"]
    for record in records:
        ob.ScenarioTurnPayload.model_validate(record["payload"])


def test_outbound_adapter_scenario_turn_is_best_effort_on_invalid_payload(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    transport = RecordingTransport()
    adapter = _build_adapter(
        tmp_path,
        transport,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=None,
    )

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_entrypoint"):
        asyncio.run(adapter.scenario_turn({"scenario_key": "bad-shape"}))

    assert "scenario_turn_not_spooled" in caplog.text
    assert transport.event_records == []
    assert hasattr(hosted_entrypoint.OutboundAdapter, "scenario_turn")


def test_real_converse_loop_and_event_started_scenario_emit_turns_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.run import conversation as conv
    from fi.alk.harness.scenario import Scenario as ConversationScenario

    clock = _StepClock(10.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    class FakeCustomerStage:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self._replies = iter(
                [
                    "Hi, I need a refund for order 88.",
                    "Great, thank you!\n[DONE]",
                ]
            )

        async def __aenter__(self) -> "FakeCustomerStage":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def say(self, _prompt: str) -> Any:
            clock.advance(0.15)
            return SimpleNamespace(text=next(self._replies))

        spent_usd = 0.0
        simulator_tokens = (10, 5)

    class FakeTarget:
        world = _ToolWorld()
        spent_usd = 0.0

        async def open(self) -> None:
            return None

        async def say(self, _utterance: str) -> str:
            clock.advance(0.35)
            self.world.calls.append(
                Call(
                    name="issue_refund",
                    arguments={"order_id": "88"},
                    result={"refunded": True},
                    ok=True,
                    runtime_ids={"call_id": "ref-1"},
                )
            )
            return "Refund for order 88 has been processed."

        async def close(self) -> None:
            return None

    monkeypatch.setattr(conv, "Stage", FakeCustomerStage)
    contract = AgentContract.model_validate(
        {"agent": "refund-bot", "modality": "chat", "tools": []}
    )
    scenario = ConversationScenario.model_validate(
        {"name": "refund-88", "instruction": "Ask for a refund on order 88", "max_turns": 4}
    )

    async def run_normal() -> Transcript:
        target = FakeTarget()
        emitter = ChatTurnEmitter(
            scenario_key="refund-88__t1",
            emit=capture,
            agent_name=contract.agent,
            world_calls=target.world.calls,
            monotonic_clock=clock,
        )
        transcript = await conv.converse(
            target,
            scenario,
            contract,
            world_root=tmp_path,
            on_exchange=emitter.on_exchange,
        )
        await emitter.drain()
        return transcript

    transcript = asyncio.run(run_normal())
    assert transcript.ended == FINISHED
    assert [
        (item["turn"], item["role"], item["participant"], item["text"])
        for item in emitted
    ] == [
        (0, "caller", "caller", "Hi, I need a refund for order 88."),
        (1, "agent", "refund-bot", "Refund for order 88 has been processed."),
        (2, "caller", "caller", "Great, thank you!"),
    ]
    assert [(item["start_ms"], item["end_ms"]) for item in emitted] == [
        (0, 150),
        (150, 500),
        (500, 650),
    ]
    assert emitted[1]["tool_calls"][0]["name"] == "issue_refund"

    # Event-started scenario (`starts_with`) emits system task turn + agent reply.
    event_emitted: list[dict[str, Any]] = []

    async def capture_event(payload: Mapping[str, Any]) -> None:
        event_emitted.append(dict(payload))

    event_scenario = SimpleNamespace(
        starts_with=SimpleNamespace(actor=None, text="Daily reconciliation job started.")
    )

    async def run_event_started() -> None:
        target = FakeTarget()
        emitter = ChatTurnEmitter(
            scenario_key="reconcile__t1",
            emit=capture_event,
            agent_name="reconciler",
            monotonic_clock=clock,
        )
        await conv.converse(
            target,
            event_scenario,  # type: ignore[arg-type]
            contract,
            world_root=tmp_path,
            on_exchange=emitter.on_exchange,
        )
        await emitter.drain()

    asyncio.run(run_event_started())
    assert [(item["turn"], item["role"], item["participant"]) for item in event_emitted] == [
        (0, "system", "system"),
        (1, "agent", "reconciler"),
    ]
    for item in [*emitted, *event_emitted]:
        ob.ScenarioTurnPayload.model_validate(item)


def test_retell_chat_wrapper_real_completion_loop_emits_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.run import conversation as conv

    clock = _StepClock(300.0)
    emitted: list[dict[str, Any]] = []
    world = _ToolWorld()

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    def fake_retell_request(
        self: retell.RetellChatWrapper,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        del self, payload
        if method == "POST" and path == "/create-chat":
            return {"chat_id": "chat-retell-99"}
        if method == "POST" and path == "/create-chat-completion":
            clock.advance(0.25)
            return {
                "messages": [
                    {
                        "role": "tool_call_invocation",
                        "tool_call_id": "rt-1",
                        "name": "check_status",
                        "arguments": json.dumps({"id": "abc"}),
                    },
                    {
                        "role": "tool_call_result",
                        "tool_call_id": "rt-1",
                        "content": json.dumps({"state": "active"}),
                    },
                    {"role": "agent", "content": "Your account is active."},
                ],
                "call_ended": True,
            }
        return {}

    class FakeCustomer:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeCustomer":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def say(self, _prompt: str) -> Any:
            clock.advance(0.1)
            return SimpleNamespace(text="Is my account active?")

        spent_usd = 0.0
        simulator_tokens = (8, 4)

    monkeypatch.setattr(retell.RetellChatWrapper, "_request", fake_retell_request)
    monkeypatch.setattr(retell, "tool_world", lambda *_args: world)
    monkeypatch.setattr(conv, "Stage", FakeCustomer)

    context = _retell_context(
        tmp_path,
        scenario_turn=capture,
        monotonic_clock=clock,
    )
    outcome = asyncio.run(
        retell.RetellChatCallRunner(_Adapter(), context).run(
            SimpleNamespace(
                scenario_key="retell-real-loop__t1",
                source_scenario_key="one",
                scenario_id="rl-1",
            ),
            _retell_runtime(),
        )
    )

    assert outcome.turns == 2
    assert [(item["turn"], item["role"], item["text"]) for item in emitted] == [
        (0, "caller", "Is my account active?"),
        (1, "agent", "Your account is active."),
    ]
    assert emitted[1]["tool_calls"][0]["name"] == "check_status"
    assert emitted[1]["tool_calls"][0]["status"] == "ok"
    for item in emitted:
        ob.ScenarioTurnPayload.model_validate(item)


def test_external_cancellation_during_drain_cancels_worker_cleanly() -> None:
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_emit(_payload: Mapping[str, Any]) -> None:
        started.set()
        await gate.wait()

    async def exercise() -> None:
        emitter = ChatTurnEmitter(scenario_key="cancel-drain", emit=slow_emit)

        async def runner() -> None:
            try:
                emitter.on_exchange(Exchange("customer", "First"))
                await started.wait()
                await gate.wait()
            finally:
                await emitter.drain()

        task = asyncio.create_task(runner())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert emitter._worker is not None and emitter._worker.done()

    asyncio.run(exercise())


def test_hosted_entrypoint_run_job_wires_scenario_turn_onto_call_runner_context() -> None:
    import test_hosted_entrypoint as the

    class TurnEmittingCallRunner(the.FakeCallRunner):
        def __init__(
            self,
            adapter: hosted_entrypoint.OutboundAdapter,
            context: CallRunnerContext,
        ) -> None:
            super().__init__(adapter)
            self._context = context

        async def run(
            self,
            scenario: the.FakeScenario,
            runtime: EnvironmentRuntime,
        ) -> Any:
            assert self._context.scenario_turn is not None
            emitter = ChatTurnEmitter(
                scenario_key=scenario.scenario_key,
                emit=self._context.scenario_turn,
                agent_name="hosted-chat-bot",
                monotonic_clock=self._context.monotonic_clock,
            )
            emitter.on_exchange(Exchange("customer", "Hello from run_job"))
            emitter.on_exchange(Exchange("agent", "Hi back from run_job"))
            await emitter.drain()
            return await super().run(scenario, runtime)

    harness = the._build_harness(
        scenarios=[
            the.FakeScenario(
                "chat-0", "platform-chat-0", [the.FakeSubGoal("holds", True)]
            )
        ]
    )
    harness.deps.build_call_runner = TurnEmittingCallRunner
    assert the._run(harness) == hosted_entrypoint.EXIT_OK

    turn_payloads = [
        record["payload"]
        for record in harness.transport.event_records
        if record["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(turn_payloads) == 2
    assert [
        (item["scenario_key"], item["turn"], item["role"], item["text"])
        for item in turn_payloads
    ] == [
        ("chat-0", 0, "caller", "Hello from run_job"),
        ("chat-0", 1, "agent", "Hi back from run_job"),
    ]
    for item in turn_payloads:
        ob.ScenarioTurnPayload.model_validate(item)


def test_oversized_ipc_turn_is_preserved_bounded_and_redacted_end_to_end(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Oversized >8 MiB turns traverse emitter -> announcer -> socketpair -> bridge -> OutboundAdapter
    without dropping the turn, slicing secrets, or breaking subsequent turns (T23)."""
    clock = _StepClock(0.0)
    transport = RecordingTransport()
    declared_secret = "IPC_PARENT_ONLY_SECRET_9876543210ABCDEF"
    secret_prefix = "IPC_PARENT_"
    adapter = _build_adapter_with_secrets(
        tmp_path,
        transport,
        extra_secret_values=(declared_secret,),
    )

    world_calls: list[Call] = []
    worker_sock, parent_sock = socket.socketpair()
    observed_frame_sizes: list[int] = []

    async def exercise() -> bool:
        loop = asyncio.get_running_loop()
        bridge = chat_worker._ScenarioTurnBridge(
            adapter.scenario_turn, "oversized-ipc__t1", loop
        )
        announcer = chat_worker._ChatTurnAnnouncer(worker_sock.detach())

        def parent_server() -> None:
            try:
                while True:
                    request = receive_message(
                        parent_sock, limit=MAX_CHANNEL_MESSAGE_BYTES
                    )
                    observed_frame_sizes.append(len(encode_message(request)))
                    reply = bridge.serve(request)
                    send_message(parent_sock, encode_message(reply))
            except (EOFError, OSError):
                return

        server_thread = threading.Thread(target=parent_server, daemon=True)
        server_thread.start()
        try:
            emitter = ChatTurnEmitter(
                scenario_key="spoofed-by-worker",
                emit=announcer,
                agent_name="ipc-agent",
                secret_values=(),
                world_calls=world_calls,
                monotonic_clock=clock,
            )

            # Turn 0: > 8 MiB via 110 calls (100 selected * ~200 KB args/results) + normal text & call 0 with secrets.
            world_calls.append(
                Call(
                    name="lookup_secret",
                    arguments={"token": declared_secret},
                    result=("p" * 480) + declared_secret + ("q" * 100),
                    ok=True,
                    at=1.0,
                    ended_at=1.045,
                    runtime_ids={"call_id": "call-keep-0"},
                )
            )
            world_calls.extend(
                Call(
                    name=f"bulk_fetch_{index}",
                    arguments={"blob": ("x" * 100_000) + declared_secret},
                    result={"out": ("y" * 100_000) + declared_secret},
                    ok=(index % 2 == 0),
                    error=("upstream error" if index % 2 else ""),
                    at=1.0,
                    ended_at=1.012,
                    runtime_ids={"call_id": f"bulk-{index}"},
                )
                for index in range(1, 110)
            )
            clock.advance(0.1)
            emitter.on_exchange(
                Exchange("agent", ("a" * 3980) + declared_secret + ("b" * 1000))
            )

            # Turn 1: exact high-cardinality fixture (> 8 MiB) with long names/ids containing declared secret + emoji text.
            world_calls.extend(
                Call(
                    name=("tool_" + "n" * 240 + declared_secret + "m" * 40),
                    arguments={"blob": ("x" * 100_000) + declared_secret},
                    result={"output": ("y" * 100_000) + declared_secret},
                    ok=True,
                    runtime_ids={"call_id": ("id_" + "z" * 115 + declared_secret + "w" * 50)},
                )
                for _ in range(110)
            )
            clock.advance(0.2)
            emitter.on_exchange(Exchange("agent", "🎉" * 4500))

            # Turn 2: > 8 MiB raw text blob with declared secret + 1 normal tool call with declared secret.
            world_calls.append(
                Call(
                    name="audit_log",
                    arguments={"action": "read"},
                    result=f"ok token={declared_secret}",
                    ok=True,
                    at=2.0,
                    ended_at=2.007,
                    runtime_ids={"call_id": "audit-1"},
                )
            )
            clock.advance(0.2)
            emitter.on_exchange(
                Exchange("agent", ("m" * 9_000_000) + declared_secret)
            )

            # Turn 3: normal subsequent turn proves the IPC channel stays unbroken.
            clock.advance(0.1)
            emitter.on_exchange(
                Exchange("customer", f"Follow-up with {declared_secret}")
            )

            await emitter.drain()
            return announcer._broken
        finally:
            announcer.close()
            parent_sock.close()
            server_thread.join(timeout=2.0)
            await bridge.drain()
            await adapter.aflush_events()

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.chat_worker"):
        broken = asyncio.run(exercise())

    assert broken is False
    assert len(observed_frame_sizes) == 4
    assert all(size <= MAX_CHANNEL_MESSAGE_BYTES for size in observed_frame_sizes)

    ipc_trunc_logs = [
        record.getMessage()
        for record in caplog.records
        if "chat_worker_turn_payload_truncated_for_ipc" in record.getMessage()
    ]
    assert len(ipc_trunc_logs) == 3
    for message in ipc_trunc_logs:
        original_part = message.split("original_bytes=", 1)[1].split()[0]
        assert int(original_part) > MAX_CHANNEL_MESSAGE_BYTES

    records = [
        rec["payload"]
        for rec in transport.event_records
        if rec["type"] == ob.OutboundEventType.SCENARIO_TURN.value
    ]
    assert len(records) == 4
    assert [item["turn"] for item in records] == [0, 1, 2, 3]
    assert all(item["scenario_key"] == "oversized-ipc__t1" for item in records)

    for item in records:
        ob.ScenarioTurnPayload.model_validate(item)
        assert len(ob.canonical_bytes(item)) <= ob.EVENT_PAYLOAD_MAX_BYTES
        serialized = json.dumps(item)
        assert declared_secret not in serialized
        assert secret_prefix not in serialized

    # Turn 0: text + call 0 kept uncut for parent redaction; oversized calls 1..99 preserve metadata.
    turn_zero = records[0]
    assert turn_zero["truncated"] is True
    assert "***" in turn_zero["text"]
    assert len(turn_zero["tool_calls"]) == ob.SCENARIO_TURN_MAX_TOOL_CALLS
    assert turn_zero["tool_calls"][0]["name"] == "lookup_secret"
    assert turn_zero["tool_calls"][0]["latency_ms"] == 45
    assert "***" in turn_zero["tool_calls"][0]["args_preview"]
    assert "***" in turn_zero["tool_calls"][0]["result_preview"]
    assert turn_zero["tool_calls"][1]["name"] == "bulk_fetch_1"
    assert turn_zero["tool_calls"][1]["status"] == "error"
    assert turn_zero["tool_calls"][1]["latency_ms"] == 12
    assert turn_zero["tool_calls"][1]["args_preview"] == ob._LOG_TRUNCATION_MARKER
    assert turn_zero["tool_calls"][2]["name"] == "bulk_fetch_2"
    assert turn_zero["tool_calls"][2]["status"] == "ok"
    assert turn_zero["tool_calls"][2]["result_preview"] == ob._LOG_TRUNCATION_MARKER

    # Turn 1: high-cardinality fixture survives IPC and fits within 32 KB with secrets redacted.
    turn_one = records[1]
    assert turn_one["truncated"] is True
    assert len(turn_one["tool_calls"]) > 0

    # Turn 2: >8 MiB text replaced wholesale while intact normal tool call is redacted on parent.
    turn_two = records[2]
    assert turn_two["truncated"] is True
    assert turn_two["text"] == ob._LOG_TRUNCATION_MARKER
    assert len(turn_two["tool_calls"]) == 1
    assert turn_two["tool_calls"][0]["name"] == "audit_log"
    assert turn_two["tool_calls"][0]["latency_ms"] == 7
    assert "***" in turn_two["tool_calls"][0]["result_preview"]

    # Turn 3: subsequent turn delivered cleanly after oversized turns.
    turn_three = records[3]
    assert turn_three["truncated"] is False
    assert turn_three["text"] == "Follow-up with ***"


def test_ipc_turn_fitter_handles_oversized_metadata_and_tight_limits_without_slicing() -> None:
    secret = "META_SECRET_ZXCVBNM1234567890"
    secret_prefix = "META_SEC"

    oversized_meta_payload = {
        "scenario_key": "meta-test__t1",
        "turn": 4,
        "role": "agent",
        "participant": ("p" * 20_000) + secret,
        "start_ms": 10,
        "end_ms": 20,
        "text": "short intact message",
        "truncated": False,
        "interrupted": False,
        "tool_calls": [
            {
                "id": ("id_" * 5_000) + secret,
                "name": ("nm_" * 5_000) + secret,
                "status": "ok",
                "latency_ms": 15,
                "args_preview": "small args",
                "result_preview": "small result",
            }
        ],
        "handoff": {
            "from": ("from_" * 5_000) + secret,
            "to": ("to_" * 5_000) + secret,
        },
    }
    fitted_meta = chat_worker._fit_turn_payload_for_ipc(
        0, oversized_meta_payload, max_bytes=4096
    )
    assert fitted_meta is not None
    assert len(fitted_meta) <= 4096
    decoded_meta = json.loads(fitted_meta.decode("utf-8"))["payload"]
    ob.ScenarioTurnPayload.model_validate(decoded_meta)
    assert decoded_meta["truncated"] is True
    assert decoded_meta["text"] == "short intact message"
    assert decoded_meta["participant"] == "agent"
    assert decoded_meta["handoff"] == {"from": "unknown", "to": "unknown"}
    assert decoded_meta["tool_calls"][0]["id"] == "call-4-0"
    assert decoded_meta["tool_calls"][0]["name"] == "tool"
    assert decoded_meta["tool_calls"][0]["args_preview"] == "small args"
    assert secret_prefix not in fitted_meta.decode("utf-8")

    tight_calls_payload = {
        "scenario_key": "tight-test__t1",
        "turn": 5,
        "role": "agent",
        "participant": "agent",
        "start_ms": 10,
        "end_ms": 20,
        "text": "summary",
        "truncated": False,
        "interrupted": False,
        "tool_calls": [
            {
                "id": f"call-5-{index}",
                "name": f"tool_step_{index}",
                "status": "ok",
                "latency_ms": index,
                "args_preview": ("a" * 300) + secret,
                "result_preview": ("r" * 300) + secret,
            }
            for index in range(25)
        ],
        "handoff": None,
    }
    fitted_tight = chat_worker._fit_turn_payload_for_ipc(
        1, tight_calls_payload, max_bytes=1200
    )
    assert fitted_tight is not None
    assert len(fitted_tight) <= 1200
    decoded_tight = json.loads(fitted_tight.decode("utf-8"))["payload"]
    ob.ScenarioTurnPayload.model_validate(decoded_tight)
    assert decoded_tight["truncated"] is True
    assert 0 < len(decoded_tight["tool_calls"]) < 25
    assert secret_prefix not in fitted_tight.decode("utf-8")

    # Impossibly tiny limit drops gracefully without raising.
    assert (
        chat_worker._fit_turn_payload_for_ipc(2, tight_calls_payload, max_bytes=16)
        is None
    )


def test_chat_runners_tolerate_stub_job_without_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_job = SimpleNamespace(metadata={})
    stub_root = tmp_path / "stub"
    stub_root.mkdir()
    retell_root = tmp_path / "retell"
    retell_root.mkdir()
    base_context = _chat_context(stub_root)
    stub_context = replace(base_context, job=stub_job)

    isolated = chat_worker.IsolatedChatCallRunner(_Adapter(), stub_context)
    assert isolated.provider is None

    retell_isolated = chat_worker.IsolatedChatCallRunner(
        _Adapter(), _retell_context(retell_root)
    )
    assert retell_isolated.provider == "retell"

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def fake_drive(
        target: HostedChatTarget,
        scenario: Any,
        contract: Any,
        bundle_dir: Path,
        actors: Any = None,
        on_exchange: Any = None,
    ) -> Transcript:
        del target, scenario, contract, bundle_dir, actors, on_exchange
        return Transcript(
            exchanges=[
                Exchange("customer", "Hello"),
                Exchange("agent", "Hi there"),
            ],
            calls=[],
            ended=FINISHED,
        )

    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_a, **_kw: _ToolWorld())
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_drive)

    runner = HostedChatCallRunner(_Adapter(), stub_context)
    scenario = SimpleNamespace(scenario_key="one", scenario_id="scenario-one")
    outcome = asyncio.run(runner.run(scenario, _http_runtime()))
    assert outcome.turns == 2
