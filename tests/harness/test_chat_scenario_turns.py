"""Deterministic unit tests for LV-A3b chat per-turn `scenario_turn` emission (T23)."""

from __future__ import annotations

import asyncio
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
from fi.alk.harness.chat_call_runner import (
    ChatTurnEmitter,
    HostedChatCallRunner,
    HostedChatTarget,
)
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
        metadata={"provider_target_id": "agent_retell_1"},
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


def test_hosted_agent_runner_emits_turns_and_drains_partial_turns_on_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _StepClock(50.0)
    emitted: list[dict[str, Any]] = []
    stopped = {"value": False}

    async def capture_turn(payload: Mapping[str, Any]) -> None:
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
        stopped["value"] = True
        exc = asyncio.CancelledError()
        setattr(exc, "partial_transcript", Transcript(exchanges=[ex0, ex1]))
        raise exc

    monkeypatch.setattr(hosted_agent, "converse", fake_converse)
    context = replace(
        _hosted_agent_context(tmp_path, usage=None),
        stop_requested=lambda: stopped["value"],
        scenario_turn=capture_turn,
        monotonic_clock=clock,
    )
    runner = hosted_agent.HostedAgentCallRunner(_Adapter(), context)

    with pytest.raises(CallCancelled) as raised:
        asyncio.run(
            runner.run(
                SimpleNamespace(scenario_key="hosted-agent__t1", source_scenario_key="one", scenario_id="id-1"),
                _hosted_agent_runtime(),
            )
        )

    assert raised.value.partial is not None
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
                        "content": '{"balance": 124}',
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


def test_truncation_enforces_4000_char_limit_32kb_cap_and_secret_boundary_redaction() -> None:
    clock = _StepClock(0.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: Mapping[str, Any]) -> None:
        emitted.append(dict(payload))

    secret = "sk_live_boundary_secret_9876543210"
    boundary_text = ("a" * 3990) + secret + ("b" * 1000)

    many_calls = [
        Call(
            name=("tool_" + "n" * 300),
            arguments={"blob": "x" * 1500},
            result={"output": "y" * 1500},
            ok=True,
            runtime_ids={"call_id": "id_" + "z" * 200},
        )
        for _ in range(110)
    ]

    async def run() -> None:
        emitter = ChatTurnEmitter(
            scenario_key="truncation-case__t1",
            emit=capture,
            agent_name="A" * 180,
            secret_values=(secret,),
            world_calls=many_calls,
            monotonic_clock=clock,
        )
        # Rewind seen cursor so all 110 calls attach to the next agent turn.
        emitter._seen_calls = 0

        clock.advance(0.1)
        emitter.on_exchange(Exchange("customer", boundary_text))
        clock.advance(0.2)
        emitter.on_exchange(Exchange("agent", "🎉" * 4500))
        await emitter.drain()

    asyncio.run(run())

    assert len(emitted) == 2

    caller_turn = emitted[0]
    assert caller_turn["truncated"] is True
    assert len(caller_turn["text"]) <= ob.SCENARIO_TURN_TEXT_MAX_CHARS
    assert secret not in caller_turn["text"]
    assert "sk_live_boundary" not in caller_turn["text"]
    assert len(ob.canonical_bytes(caller_turn)) <= ob.EVENT_PAYLOAD_MAX_BYTES
    ob.ScenarioTurnPayload.model_validate(caller_turn)

    agent_turn = emitted[1]
    assert agent_turn["truncated"] is True
    assert len(agent_turn["participant"]) <= ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS
    assert len(agent_turn["text"]) <= ob.SCENARIO_TURN_TEXT_MAX_CHARS
    assert len(agent_turn["tool_calls"]) <= ob.SCENARIO_TURN_MAX_TOOL_CALLS
    assert len(ob.canonical_bytes(agent_turn)) <= ob.EVENT_PAYLOAD_MAX_BYTES
    ob.ScenarioTurnPayload.model_validate(agent_turn)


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

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.chat_call_runner"):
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


def test_chat_worker_ipc_bridges_turns_pins_scenario_key_and_isolates_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Direct socketpair round-trip: pins scenario_key and ignores unknown ops.
    worker_end, harness_end = socket.socketpair()
    received: list[dict[str, Any]] = []

    async def parent_emit(payload: Mapping[str, Any]) -> None:
        if payload.get("turn") == 1:
            raise RuntimeError("transient parent failure")
        received.append(dict(payload))

    async def run_socketpair() -> None:
        loop = asyncio.get_running_loop()
        serve = chat_worker._scenario_turn_server(parent_emit, "pinned-key__t1", loop)
        assert serve is not None
        announcer = chat_worker._ChatTurnAnnouncer(worker_end.detach())

        def server_thread() -> None:
            try:
                while True:
                    req = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
                    reply = serve(req)
                    send_message(harness_end, encode_message(reply))
            except (EOFError, OSError):
                return

        thread = threading.Thread(target=server_thread, daemon=True)
        thread.start()
        try:
            await announcer({"scenario_key": "spoofed-key", "turn": 0, "text": "hello"})
            await announcer({"scenario_key": "spoofed-key", "turn": 1, "text": "boom"})
            await announcer({"scenario_key": "spoofed-key", "turn": 2, "text": "after-boom"})
            # Unknown op directly on server is ignored.
            assert serve({"op": "other", "payload": {"turn": 99}}) == {}
        finally:
            announcer.close()
            harness_end.close()
            thread.join(timeout=2.0)

    asyncio.run(run_socketpair())
    assert [(item["scenario_key"], item["turn"]) for item in received] == [
        ("pinned-key__t1", 0),
        ("pinned-key__t1", 2),
    ]

    # 2. Closed channel never fails chat_worker emission.
    closed_worker, closed_parent = socket.socketpair()
    closed_parent.close()
    broken_announcer = chat_worker._ChatTurnAnnouncer(closed_worker.detach())
    asyncio.run(broken_announcer({"scenario_key": "x", "turn": 0}))
    assert broken_announcer._broken is True
    broken_announcer.close()

    # 3. Full IsolatedChatCallRunner -> chat_worker.main -> HostedChatCallRunner via socketpair.
    bridged: list[dict[str, Any]] = []

    async def capture_bridged(payload: Mapping[str, Any]) -> None:
        bridged.append(dict(payload))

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
            with contextlib.suppress(OSError):
                parent_sock.shutdown(socket.SHUT_RDWR)
            parent_sock.close()
            listener.join(timeout=2.0)
        return json.loads(result_path.read_text(encoding="utf-8"))

    class FakeWrapper:
        def __init__(self, **_kwargs: Any) -> None:
            pass

    async def two_turn_drive(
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
        ]
        for exchange in exchanges:
            on_exchange(exchange)
        return Transcript(exchanges=exchanges, ended=FINISHED)

    monkeypatch.setattr(chat_call_runner, "HTTPAgentWrapper", FakeWrapper)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat_call_runner, "_drive_conversation", two_turn_drive)
    monkeypatch.setattr(chat_worker, "run_json_worker", in_process_worker_with_ipc)

    iso_context = replace(_chat_context(tmp_path), scenario_turn=capture_bridged)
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

    assert outcome.turns == 2
    assert [(item["scenario_key"], item["turn"], item["role"], item["text"]) for item in bridged] == [
        ("isolated-chat__t1", 0, "caller", "Hi over IPC"),
        ("isolated-chat__t1", 1, "agent", "Hello back over IPC"),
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
    contract = AgentContract.model_validate({"agent": "refund-bot", "modality": "chat", "tools": []})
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
    assert [(item["turn"], item["role"], item["participant"], item["text"]) for item in emitted] == [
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
    assert [(item["scenario_key"], item["turn"], item["role"], item["text"]) for item in turn_payloads] == [
        ("chat-0", 0, "caller", "Hello from run_job"),
        ("chat-0", 1, "agent", "Hi back from run_job"),
    ]
    for item in turn_payloads:
        ob.ScenarioTurnPayload.model_validate(item)
