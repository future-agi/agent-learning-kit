"""Deterministic unit tests for LV-A3a (TH-12554): per-turn `scenario_turn` events
from the LiveKit voice engine across Vapi, Retell, LiveKit, and phone paths,
caller cut-in (`interrupted`), in-call tool calls, child->parent IPC, T23 4000-char
& 32 KB truncation with secret redaction, and best-effort error isolation."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("livekit")

from livekit.agents.llm import ChatMessage  # noqa: E402

from fi.alk.harness import call_runner, call_worker  # noqa: E402
from fi.alk.harness import hosted_entrypoint as he  # noqa: E402
from fi.alk.harness import outbound as ob  # noqa: E402
from fi.alk.harness.call_runner import _call_connected_server  # noqa: E402
from fi.alk.harness.call_worker import _WorkerChannel  # noqa: E402
from fi.alk.harness.isolated_process import (  # noqa: E402
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    encode_message,
    receive_message,
    send_message,
)
from fi.simulate.agent.definition import AgentDefinition  # noqa: E402
from fi.simulate.simulation import bridge as _bridge  # noqa: E402
from fi.simulate.simulation.bridge.connector import ConnectorConfig  # noqa: E402
from fi.simulate.simulation.bridge.retell import RetellWebCallConnector  # noqa: E402
from fi.simulate.simulation.bridge.vapi import VapiWebSocketConnector  # noqa: E402
from fi.simulate.simulation.engines import livekit  # noqa: E402
from fi.simulate.simulation.engines.caller_barge_in import CallerBargeIn  # noqa: E402
from fi.simulate.simulation.engines.livekit import (  # noqa: E402
    CALL_CONNECTED,
    SCENARIO_TURN,
    LiveKitEngine,
    _VoiceTurnEmitter,
)
from fi.simulate.simulation.models import Persona, Scenario  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_spool_registry() -> Any:
    yield
    ob.OutboundSpool._clear_registry_for_tests()


class _FakeClock:
    def __init__(self, start_mono: float = 100.0, start_epoch: float = 1_700_000_000.0) -> None:
        self.mono = start_mono
        self.epoch = start_epoch

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.epoch

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.epoch += seconds


class _VirtualPeriodicClock:
    """Zero-sleep virtual clock driving OutboundAdapter periodic flush."""

    def __init__(self) -> None:
        self._now = 0.0
        self._waiters: list[tuple[float, asyncio.Event]] = []
        self._waiter_added: asyncio.Event | None = None

    def bind(self) -> None:
        self._waiter_added = asyncio.Event()

    def monotonic(self) -> float:
        return self._now

    def utc(self) -> datetime:
        return datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc) + timedelta(
            seconds=self._now
        )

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
        target = self._now + max(0.0, delay)
        if target <= self._now + 1e-9:
            return False
        timer_event = asyncio.Event()
        self._waiters.append((target, timer_event))
        if self._waiter_added is not None:
            self._waiter_added.set()
        tasks = [
            asyncio.create_task(stop_event.wait()),
            asyncio.create_task(timer_event.wait()),
        ]
        if wake_event is not None:
            tasks.append(asyncio.create_task(wake_event.wait()))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._waiters = [w for w in self._waiters if w[1] is not timer_event]
        return stop_event.is_set()

    async def step_to_next_deadline(self) -> float:
        assert self._waiter_added is not None
        while not self._waiters:
            self._waiter_added.clear()
            await self._waiter_added.wait()
        next_target = min(target for target, _ in self._waiters)
        if next_target > self._now:
            self._now = next_target
        remaining: list[tuple[float, asyncio.Event]] = []
        for target, event in self._waiters:
            if target <= self._now + 1e-9:
                event.set()
            else:
                remaining.append((target, event))
        self._waiters = remaining
        await asyncio.sleep(0)
        return self._now


class _RecordingTransport:
    def __init__(self, *, reject_types: set[str] | None = None) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.events: list[dict[str, Any]] = []
        self.reject_types = set(reject_types or ())
        self.artifacts: list[bytes] = []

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
        del headers, json_body, timeout
        if "/events/" in url and method == "POST":
            decoded = json.loads(bytes(data).decode("utf-8"))
            batch = decoded.get("events", [])
            self.batches.append(batch)
            rejected: list[dict[str, Any]] = []
            highest = 0
            for item in batch:
                seq = int(item["sequence"])
                highest = max(highest, seq)
                if item["type"] in self.reject_types:
                    rejected.append(
                        {
                            "event_id": item["event_id"],
                            "sequence": seq,
                            "code": "event_type_unknown",
                            "message": f"unknown event type {item['type']}",
                        }
                    )
                else:
                    self.events.append(item)
            return ob.TransportResponse(
                200,
                {"acked_through_sequence": highest, "rejected": rejected},
                {},
            )
        if "/artifacts/" in url and method == "PUT":
            payload = data if isinstance(data, (bytes, bytearray)) else b"".join(data)
            self.artifacts.append(bytes(payload))
            return ob.TransportResponse(201, {}, {})
        return ob.TransportResponse(200, {}, {})


def _build_outbound_adapter(
    tmp_path: Path,
    transport: _RecordingTransport,
    *,
    extra_secret_values: tuple[str, ...] = (),
    clock: _VirtualPeriodicClock | None = None,
    flush_interval_seconds: float | None = None,
) -> he.OutboundAdapter:
    capabilities = ob.HostedCapabilities.model_validate(
        {
            "schema_version": ob.CAPABILITIES_SCHEMA_VERSION,
            "job_id": "11111111-1111-4111-8111-111111111111",
            "attempt_id": "22222222-2222-4222-8222-222222222222",
            "attempt_number": 1,
            "fence": "fence-token",
            "expires_at": "2099-01-01T00:00:00.000Z",
            "token": "bearer-token-value",
            "endpoints": {
                "events": "https://platform.example/simulate/api/harness/attempts/22222222-2222-4222-8222-222222222222/events/",
                "results": "https://platform.example/simulate/api/harness/attempts/22222222-2222-4222-8222-222222222222/results/",
                "artifacts": "https://platform.example/simulate/api/harness/attempts/22222222-2222-4222-8222-222222222222/artifacts/",
                "scenarios": "https://platform.example/simulate/api/harness/attempts/22222222-2222-4222-8222-222222222222/scenarios/",
            },
        }
    )
    channel_state = ob.ChannelState()
    retry_policy = ob.RetryPolicy(
        max_attempts=2, initial_backoff_seconds=0.0, max_backoff_seconds=0.0
    )
    monotonic_fn = clock.monotonic if clock is not None else (lambda: 0.0)
    spool = ob.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    events_client = ob.EventsClient(
        capabilities,
        spool,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _s: None,
        now=monotonic_fn,
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _s: None,
        channel_state=channel_state,
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        sleep=lambda _s: None,
        channel_state=channel_state,
    )
    return he.OutboundAdapter(
        capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
        extra_secret_values=extra_secret_values,
        clock=clock.utc if clock is not None else (lambda: datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)),
        monotonic_clock=monotonic_fn,
        heartbeat_interval_seconds=None,
        flush_interval_seconds=flush_interval_seconds,
        wait_for_tick=clock.wait_for_tick if clock is not None else None,
    )


class _FakeTranscriptionReader:
    def __init__(self, text: str, *, track_id: str | None = None) -> None:
        self._text = text
        self.info = SimpleNamespace(
            attributes={"lk.transcribed_track_id": track_id} if track_id else {}
        )
        self.closed = False

    async def read_all(self) -> str:
        return self._text

    def close(self) -> None:
        self.closed = True


class _FakeEventSession:
    def __init__(self) -> None:
        self.listeners: dict[str, list[Any]] = {}
        self.history = SimpleNamespace(items=[])
        self.current_speech = None
        self.user_state = "listening"
        self.agent_state = "listening"
        self.input = SimpleNamespace(set_audio_enabled=lambda _enabled: None)
        self.room_io = SimpleNamespace(set_participant=lambda _pid: None)

    def on(self, event: str, listener: Any) -> None:
        self.listeners.setdefault(event, []).append(listener)

    def emit(self, event: str, payload: Any) -> None:
        for listener in list(self.listeners.get(event, [])):
            listener(payload)

    def clear_user_turn(self) -> None:
        pass

    def generate_reply(self, *, user_input: str | None = None) -> None:
        if user_input is None:
            return
        msg = ChatMessage(role="user", content=[user_input])
        self.history.items.append(msg)
        self.emit("conversation_item_added", SimpleNamespace(item=msg))

    async def aclose(self) -> None:
        pass


class _FakeVoiceRoom:
    def __init__(self, target_identity: str) -> None:
        self.listeners: dict[str, list[Any]] = {}
        self.text_handlers: dict[str, Any] = {}
        self.remote_participants: dict[str, Any] = {
            target_identity: SimpleNamespace(
                identity=target_identity,
                sid="PA_target",
                attributes={},
                track_publications={},
            )
        }

    async def connect(self, _url: str, _token: str) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    def on(self, event: str, callback: Any = None) -> Any:
        if callback is not None:
            self.listeners.setdefault(event, []).append(callback)
        return callback

    def off(self, event: str, callback: Any) -> None:
        if event in self.listeners and callback in self.listeners[event]:
            self.listeners[event].remove(callback)

    def emit(self, event: str, *args: Any) -> None:
        for listener in list(self.listeners.get(event, [])):
            listener(*args)

    def register_text_stream_handler(self, topic: str, handler: Any) -> None:
        self.text_handlers[topic] = handler

    def unregister_text_stream_handler(self, topic: str) -> None:
        self.text_handlers.pop(topic, None)


def _fake_access_token() -> Any:
    class _Token:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def with_identity(self, *_args: Any) -> "_Token":
            return self

        def with_name(self, *_args: Any) -> "_Token":
            return self

        def with_grants(self, *_args: Any) -> "_Token":
            return self

        def to_jwt(self) -> str:
            return "jwt-token"

    return _Token


def _scenario(name: str = "Avery Caller") -> Scenario:
    return Scenario(
        name="voice-live-turns",
        dataset=[
            Persona(
                persona={"name": name},
                situation="Check order status.",
                outcome="Order status confirmed.",
            )
        ],
    )


def _agent(**updates: Any) -> AgentDefinition:
    values: dict[str, Any] = {
        "name": "Support Voice Agent",
        "url": "wss://livekit.example.com",
        "room_name": "support-room-{test_case_id}",
        "room_mode": "managed",
        "system_prompt": "Help the caller.",
    }
    values.update(updates)
    return AgentDefinition(**values)


# ---------------------------------------------------------------------------
# 1. All 4 voice paths (Vapi, Retell, LiveKit native, Phone SIP outbound/inbound)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "voice_path",
    ["vapi_websocket", "retell_webcall", "livekit", "sip_outbound", "sip_inbound"],
)
def test_voice_turns_emitted_across_all_four_voice_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, voice_path: str
) -> None:
    monkeypatch.setenv("LIVEKIT_API_KEY", "lk-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "lk-secret")
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")

    target_identity = (
        f"fagi-{voice_path}-target" if voice_path != "livekit" else "native-agent-1"
    )
    room = _FakeVoiceRoom(target_identity)
    session = _FakeEventSession()
    connector_holder: dict[str, Any] = {}

    class _Api:
        def __init__(self) -> None:
            self.room = SimpleNamespace(
                create_room=self._noop,
                delete_room=self._noop,
            )
            self.agent_dispatch = SimpleNamespace(create_dispatch=self._noop)
            self.sip = SimpleNamespace(
                create_sip_participant=self._noop,
                list_sip_dispatch_rule=self._list_rules,
                create_sip_dispatch_rule=self._noop,
                delete_sip_dispatch_rule=self._noop,
            )

        async def _noop(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def _list_rules(self, _req: Any) -> Any:
            return SimpleNamespace(items=[])

        async def aclose(self) -> None:
            return None

    class _FakeCustomerAgent:
        def __init__(self) -> None:
            self.end_requested = asyncio.Event()
            self._min_turn_messages = 2
            self._prompt_opening = None
            self._caller_barge_in = None
            self._call_actor_turn = None
            self._on_suppressed_user_turn = None
            self.model_usage: list[dict[str, Any]] = []

        async def start_session(self, _room: Any, **_kwargs: Any) -> _FakeEventSession:
            return session

        def open_conversation(self) -> None:
            pass

        def end_of_call(self) -> None:
            pass

        async def _stop_background_audio(self) -> None:
            pass

    class _FakeBridge:
        def __init__(self, *, connector: Any, **_kwargs: Any) -> None:
            self.connector = connector
            self.call_id = f"call-{voice_path}-1"
            self._closed = asyncio.Event()

        async def connect(self) -> None:
            pass

        async def run(self) -> None:
            await self._closed.wait()

        async def aclose(self) -> None:
            self._closed.set()

    async def _wait_for_target(_room: Any, *, excluded_identities: Any, target_identity: Any, timeout: float):
        del excluded_identities, timeout
        return livekit._TargetParticipant(
            identity=target_identity or "target-agent",
            sid="PA_target",
            audio_track_sid="TR_target_audio",
        )

    async def _drive_conversation(*_args: Any, **_kwargs: Any) -> str:
        base_epoch = datetime.now(timezone.utc).timestamp() + 1.0
        if voice_path == "vapi_websocket":
            connector = connector_holder["connector"]
            connector._dispatch_tool_events(
                json.dumps(
                    {
                        "type": "tool-calls",
                        "toolCallList": [
                            {
                                "id": "tc-vapi-1",
                                "name": "lookup_order",
                                "arguments": {"order_id": "ORD-42"},
                            }
                        ],
                    }
                )
            )
            connector._dispatch_tool_events(
                json.dumps(
                    {
                        "type": "tool-call-result",
                        "toolCallId": "tc-vapi-1",
                        "name": "lookup_order",
                        "result": {"status": "shipped"},
                    }
                )
            )
        elif voice_path == "retell_webcall":
            connector = connector_holder["connector"]
            connector._handle_control(
                json.dumps(
                    {
                        "type": "tool_call_invocation",
                        "tool_call_id": "tc-retell-1",
                        "name": "lookup_order",
                        "arguments": {"order_id": "ORD-42"},
                    }
                )
            )
            connector._handle_control(
                json.dumps(
                    {
                        "type": "tool_call_result",
                        "tool_call_id": "tc-retell-1",
                        "name": "lookup_order",
                        "content": {"status": "shipped"},
                    }
                )
            )
        elif voice_path == "livekit":
            room.emit(
                "data_received",
                SimpleNamespace(
                    participant=SimpleNamespace(identity="native-agent-1"),
                    data=json.dumps(
                        {
                            "type": "tool_call",
                            "id": "tc-lk-1",
                            "name": "lookup_order",
                            "status": "ok",
                            "latency_ms": 85,
                            "arguments": {"order_id": "ORD-42"},
                            "result": {"status": "shipped"},
                        }
                    ).encode("utf-8"),
                ),
            )

        # Turn 0: caller speaks (LiveKit role="assistant" -> scenario_turn role="caller")
        caller_msg = ChatMessage(
            id="msg-caller-0",
            role="assistant",
            content=["[laughter] Hi, can you check order forty-two?"],
            created_at=base_epoch,
            metrics={
                "started_speaking_at": base_epoch,
                "stopped_speaking_at": base_epoch + 1.2,
            },
        )
        session.history.items.append(caller_msg)
        session.emit("conversation_item_added", SimpleNamespace(item=caller_msg))

        # Turn 1: target agent replies
        if voice_path == "livekit":
            # Native LiveKit target speaks via authoritative lk.transcription stream;
            # generate_reply echoes into conversation_item_added and MUST NOT duplicate.
            handler = room.text_handlers[livekit.TOPIC_TRANSCRIPTION]
            handler(
                _FakeTranscriptionReader(
                    "Order forty-two shipped yesterday.", track_id="TR_target_audio"
                ),
                "native-agent-1",
            )
            # Let the transcription forwarding task complete deterministically.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        else:
            agent_msg = ChatMessage(
                id="msg-agent-1",
                role="user",
                content=["Order forty-two shipped yesterday."],
                created_at=base_epoch + 1.5,
                metrics={
                    "started_speaking_at": base_epoch + 1.5,
                    "stopped_speaking_at": base_epoch + 3.1,
                },
            )
            session.history.items.append(agent_msg)
            session.emit("conversation_item_added", SimpleNamespace(item=agent_msg))
        return "target_disconnected"

    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_a: _Api())
    monkeypatch.setattr(livekit, "AccessToken", _fake_access_token())
    monkeypatch.setattr(livekit, "_wait_for_target_audio", _wait_for_target)
    monkeypatch.setattr(livekit, "_wait_for_conversation_end", _drive_conversation)
    monkeypatch.setattr(livekit, "LiveKitAudioBridge", _FakeBridge)
    monkeypatch.setattr(
        livekit,
        "_await_target_last_words",
        lambda **_kwargs: asyncio.sleep(0, result=0.0),
    )

    if voice_path == "vapi_websocket":
        vapi_connector = VapiWebSocketConnector(
            ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api.vapi.ai/call")
        )
        connector_holder["connector"] = vapi_connector
        monkeypatch.setattr(
            _bridge.VapiWebSocketConnector,
            "from_target",
            classmethod(lambda *_a, **_k: vapi_connector),
        )
        agent = _agent(
            transport={"kind": "vapi_websocket"},
            target={"provider": "vapi", "assistant_id": "asst_1", "api_key_env": "VAPI_API_KEY"},
        )
    elif voice_path == "retell_webcall":
        retell_connector = RetellWebCallConnector(
            ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api.retellai.com/v2/create-web-call")
        )
        connector_holder["connector"] = retell_connector
        monkeypatch.setattr(
            _bridge.RetellWebCallConnector,
            "from_target",
            classmethod(lambda *_a, **_k: retell_connector),
        )
        agent = _agent(
            transport={"kind": "retell_webcall"},
            target={"provider": "retell", "agent_id": "agent_1", "api_key_env": "RETELL_API_KEY"},
        )
    elif voice_path == "livekit":
        agent = _agent(
            agent_name="native-agent-1",
            target_participant_identity="native-agent-1",
            transport={"kind": "webrtc"},
        )
    elif voice_path == "sip_outbound":
        monkeypatch.setattr(
            livekit,
            "_dial_sip_participant",
            lambda *_a, **_k: asyncio.sleep(0),
        )
        agent = _agent(
            target_participant_identity=target_identity,
            transport={
                "kind": "sip_outbound",
                "sip_trunk_id": "ST_1",
                "sip_number": "+12065550100",
                "sip_call_to": "+14155550199",
            },
        )
    else:
        async def _ensure_dispatch(*_a: Any, **_k: Any) -> tuple[str, bool]:
            return "SD_1", False

        monkeypatch.setattr(livekit, "_ensure_sip_inbound_dispatch", _ensure_dispatch)
        agent = _agent(
            target_participant_identity=target_identity,
            transport={"kind": "sip_inbound", "dispatch_rule_name": "rule-1"},
        )

    engine = LiveKitEngine()

    async def _fake_create(_p: Any, _s: Any, **_kwargs: Any) -> tuple[_FakeCustomerAgent, None]:
        return _FakeCustomerAgent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)

    emitted: list[dict[str, Any]] = []

    async def on_turn(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def run() -> Any:
        token = SCENARIO_TURN.set(on_turn)
        try:
            return await engine.run(
                agent_definition=agent,
                scenario=_scenario("Avery Caller"),
                run_id=f"run_{voice_path}",
                min_turn_messages=2,
                conversation_direction="simulator_first",
                recording_root=tmp_path,
            )
        finally:
            SCENARIO_TURN.reset(token)

    report = asyncio.run(run())
    assert report.results[0].metadata["status"] == "completed"
    assert [turn["turn"] for turn in emitted] == [0, 1]

    # Validate caller turn (turn 0)
    assert emitted[0]["role"] == "caller"
    assert emitted[0]["participant"] == "Avery Caller"
    assert emitted[0]["text"] == "Hi, can you check order forty-two?"
    assert emitted[0]["truncated"] is False
    assert emitted[0]["interrupted"] is False
    assert emitted[0]["tool_calls"] == []
    assert emitted[0]["handoff"] is None
    assert isinstance(emitted[0]["start_ms"], int) and emitted[0]["start_ms"] >= 0
    assert isinstance(emitted[0]["end_ms"], int) and emitted[0]["end_ms"] >= emitted[0]["start_ms"]

    # Validate agent turn (turn 1)
    assert emitted[1]["role"] == "agent"
    assert emitted[1]["participant"] == "Support Voice Agent"
    assert emitted[1]["text"] == "Order forty-two shipped yesterday."
    assert emitted[1]["interrupted"] is False
    assert isinstance(emitted[1]["start_ms"], int) and emitted[1]["start_ms"] >= 0
    assert isinstance(emitted[1]["end_ms"], int) and emitted[1]["end_ms"] >= emitted[1]["start_ms"]

    if voice_path in {"vapi_websocket", "retell_webcall", "livekit"}:
        assert len(emitted[1]["tool_calls"]) == 1
        call_entry = emitted[1]["tool_calls"][0]
        assert call_entry["name"] == "lookup_order"
        assert call_entry["status"] == "ok"
        assert "ORD-42" in call_entry["args_preview"]
        assert "shipped" in call_entry["result_preview"]
    else:
        assert emitted[1]["tool_calls"] == []

    # Every emitted turn validates strictly against outbound.ScenarioTurnPayload
    for raw_turn in emitted:
        ob.ScenarioTurnPayload.model_validate({"scenario_key": "trial-1", **raw_turn})


# ---------------------------------------------------------------------------
# 2. Caller cut-in (`interrupted: true`) — STT path, native LiveKit, agent barge-in
# ---------------------------------------------------------------------------


def test_caller_cut_in_marks_agent_turn_interrupted_on_stt_path_and_emits_interjection() -> None:
    clock = _FakeClock(start_mono=50.0, start_epoch=1_700_000_000.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def exercise() -> None:
        emitter = _VoiceTurnEmitter(
            capture,
            caller_participant="Jordan",
            agent_participant="SupportBot",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
        )

        # 1. CallerBargeIn plays a cut-in interjection while agent is talking.
        class _FakeAudioOut:
            async def play(self, _frames: Any, on_started: Any) -> None:
                await on_started()

            async def close(self) -> None:
                pass

        fake_chat_ctx = SimpleNamespace(
            items=[],
            copy=lambda: SimpleNamespace(
                items=[],
                add_message=lambda role, content: ChatMessage(role=role, content=[content]),
            ),
        )
        fake_session = SimpleNamespace(
            history=SimpleNamespace(
                items=[],
                add_message=lambda role, content: ChatMessage(role=role, content=[content]),
                insert=lambda msg: None,
            )
        )
        fake_agent_stub = SimpleNamespace(
            instructions="Be a caller",
            chat_ctx=fake_chat_ctx,
            update_chat_ctx=lambda _ctx: asyncio.sleep(0),
        )
        barge_in = CallerBargeIn(
            session=fake_session,
            agent=fake_agent_stub,
            model=None,
            tts=None,
            audio_output=_FakeAudioOut(),
            language="en",
            seed="seed-1",
            on_turn_completed=emitter.emit_caller_interjection,
        )
        barge_in._target_active = True
        barge_in._turn_index = 1
        event = {"target_turn": 1, "attempted_at": None, "text": "Wait, hold on!"}
        barge_in.events.append(event)
        await barge_in._play("Wait, hold on!", [], event)

        # 2. Target STT turn completes -> on_user_turn_completed detects cut-in and raises StopResponse.
        runner_agent = livekit._TestRunnerAgent(
            persona=_scenario("Jordan").dataset[0],
            instructions="Be a caller.",
        )
        runner_agent._session = fake_session
        runner_agent._caller_barge_in = SimpleNamespace(
            target_ended=lambda: None,
            wait_for_interjection=lambda: asyncio.sleep(0),
            dialogue_started=lambda: None,
            interjected_current_turn=True,
        )
        runner_agent._on_suppressed_user_turn = (
            lambda msg, interrupted: emitter.emit_session_message(
                msg, interrupted_override=interrupted
            )
        )
        agent_msg = ChatMessage(
            id="agent-cut-1",
            role="user",
            content=["Let me read you the entire twenty page policy..."],
            created_at=clock.time() + 1.0,
            metrics={
                "started_speaking_at": clock.time() + 1.0,
                "stopped_speaking_at": clock.time() + 3.5,
            },
        )
        with pytest.raises(livekit.StopResponse):
            await runner_agent.on_user_turn_completed(None, agent_msg)

        # 3. Agent interrupts caller -> ChatMessage.interrupted=True on role="assistant".
        caller_interrupted = ChatMessage(
            id="caller-cut-2",
            role="assistant",
            content=["Actually I wanted to—"],
            interrupted=True,
            created_at=clock.time() + 4.0,
            metrics={
                "started_speaking_at": clock.time() + 4.0,
                "stopped_speaking_at": clock.time() + 4.6,
            },
        )
        emitter.emit_session_message(caller_interrupted)
        await emitter.aclose(1.0)

    asyncio.run(exercise())

    assert [t["turn"] for t in emitted] == [0, 1, 2]
    assert emitted[0]["role"] == "caller"
    assert emitted[0]["text"] == "Wait, hold on!"
    assert emitted[0]["interrupted"] is False
    assert emitted[1]["role"] == "agent"
    assert emitted[1]["interrupted"] is True
    assert emitted[1]["start_ms"] == 1000
    assert emitted[1]["end_ms"] == 3500
    assert emitted[2]["role"] == "caller"
    assert emitted[2]["interrupted"] is True
    assert emitted[2]["start_ms"] == 4000
    assert emitted[2]["end_ms"] == 4600


def test_caller_cut_in_marks_agent_turn_interrupted_on_native_livekit_transcription() -> None:
    clock = _FakeClock(start_mono=200.0, start_epoch=1_700_000_000.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def exercise() -> None:
        emitter = _VoiceTurnEmitter(
            capture,
            caller_participant="Jordan",
            agent_participant="NativeAgent",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
        )
        session = _FakeEventSession()
        session.history = SimpleNamespace(
            items=[],
            add_message=lambda role, content: ChatMessage(role=role, content=[content]),
        )
        barge_in = SimpleNamespace(
            target_text=lambda _t: None,
            target_ended=lambda: None,
            dialogue_started=lambda: None,
            wait_for_interjection=lambda: asyncio.sleep(0),
            interjected_current_turn=True,
        )
        replies: list[str] = []
        session.generate_reply = lambda *, user_input=None: replies.append(str(user_input or ""))

        # Opening legal disclosure does not trigger a simulator reply, but still emits a live turn.
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("This call may be recorded for quality assurance."),
            session,
            opening_turn=True,
            on_target_turn=emitter.emit_agent_turn,
            record_forwarded_target_text=emitter.record_forwarded_target_text,
        )
        # Interrupted native agent turn emits with interrupted=True.
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("Sure, let me explain all the terms—"),
            session,
            caller_barge_in=barge_in,
            on_target_turn=emitter.emit_agent_turn,
            record_forwarded_target_text=emitter.record_forwarded_target_text,
        )
        await emitter.aclose(1.0)
        assert replies == []

    asyncio.run(exercise())
    assert [t["turn"] for t in emitted] == [0, 1]
    assert emitted[0]["role"] == "agent"
    assert emitted[0]["text"] == "This call may be recorded for quality assurance."
    assert emitted[0]["interrupted"] is False
    assert isinstance(emitted[0]["end_ms"], int)
    assert emitted[1]["role"] == "agent"
    assert emitted[1]["text"] == "Sure, let me explain all the terms—"
    assert emitted[1]["interrupted"] is True
    assert isinstance(emitted[1]["end_ms"], int)


# ---------------------------------------------------------------------------
# 3. In-call tool calls, latency_ms, pending->result across turns, room data & handoffs
# ---------------------------------------------------------------------------


def test_tool_calls_merge_and_preserve_metadata_across_turns_and_flush_at_close() -> None:
    clock = _FakeClock(start_mono=10.0, start_epoch=1_700_000_000.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def exercise() -> None:
        emitter = _VoiceTurnEmitter(
            capture,
            caller_participant="Alex",
            agent_participant="BillingAgent",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
        )
        # Invocation at t=1000ms (pending), agent speaks filler at t=1200ms
        clock.advance(1.0)
        emitter.record_tool_call(
            {
                "id": "tc-split",
                "name": "refund_payment",
                "status": "pending",
                "args": {"invoice_id": "INV-9"},
            }
        )
        clock.advance(0.2)
        emitter.emit_agent_turn(
            "One moment while I process that refund.",
            started_mono=clock.monotonic() - 0.1,
            stopped_mono=clock.monotonic(),
        )
        # Tool result arrives at t=1650ms (omitting name/args) -> preserves name & args, latency_ms=650
        clock.advance(0.45)
        emitter.record_tool_call(
            {
                "id": "tc-split",
                "name": "",
                "status": "error",
                "result": "gateway_timeout",
            }
        )
        # Agent handoff + worker line
        emitter.emit_session_message(
            SimpleNamespace(
                type="agent_handoff",
                old_agent_id="BillingAgent",
                new_agent_id="EscalationAgent",
            )
        )
        emitter.emit_agent_turn(
            "That timed out; transferring you to escalations.",
            started_mono=clock.monotonic(),
            stopped_mono=clock.monotonic() + 0.5,
        )
        # Worker turn on the line emits handoff from caller -> worker
        emitter.emit_worker_turn(
            "Spouse",
            "Tell them the order was yesterday.",
            started_mono=clock.monotonic() + 0.6,
            stopped_mono=clock.monotonic() + 1.1,
            on_line=True,
        )
        # Trailing tool call right before hangup with no subsequent agent utterance
        clock.advance(1.5)
        emitter.record_tool_call(
            {
                "id": "tc-trailing",
                "name": "close_ticket",
                "status": "ok",
                "latency_ms": 42,
                "args": {"ticket": "T-1"},
                "result": "closed",
            }
        )
        await emitter.aclose(1.0)

    asyncio.run(exercise())

    assert [t["turn"] for t in emitted] == [0, 1, 2, 3]
    assert emitted[0]["tool_calls"] == [
        {
            "id": "tc-split",
            "name": "refund_payment",
            "status": "pending",
            "latency_ms": None,
            "args_preview": '{"invoice_id":"INV-9"}',
            "result_preview": "",
        }
    ]
    assert emitted[1]["tool_calls"] == [
        {
            "id": "tc-split",
            "name": "refund_payment",
            "status": "error",
            "latency_ms": 650,
            "args_preview": '{"invoice_id":"INV-9"}',
            "result_preview": "gateway_timeout",
        }
    ]
    assert emitted[1]["handoff"] == {"from": "BillingAgent", "to": "EscalationAgent"}
    assert emitted[2]["role"] == "worker"
    assert emitted[2]["participant"] == "Spouse"
    assert emitted[2]["handoff"] == {"from": "Alex", "to": "Spouse"}
    assert emitted[3]["role"] == "agent"
    assert emitted[3]["text"] == ""
    assert emitted[3]["tool_calls"][0]["id"] == "tc-trailing"
    assert emitted[3]["tool_calls"][0]["latency_ms"] == 42


def test_room_data_received_ignores_excluded_and_malformed_packets() -> None:
    clock = _FakeClock()
    emitted: list[dict[str, Any]] = []

    async def capture(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def exercise() -> None:
        emitter = _VoiceTurnEmitter(
            capture,
            caller_participant="Caller",
            agent_participant="Agent",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
        )
        # Simulator packet ignored
        emitter.handle_room_data(
            SimpleNamespace(
                participant=SimpleNamespace(identity="sim-1"),
                data=b'{"type":"tool_call","name":"sim_tool","status":"ok"}',
            ),
            "target-1",
            excluded_identities={"sim-1", "rec-1"},
        )
        # Malformed binary/JSON ignored
        emitter.handle_room_data(
            SimpleNamespace(participant=SimpleNamespace(identity="target-1"), data=b"\xff\xfe"),
            "target-1",
            excluded_identities={"sim-1", "rec-1"},
        )
        # Valid target packet captured
        emitter.handle_room_data(
            SimpleNamespace(
                participant=SimpleNamespace(identity="target-1"),
                data=b'{"type":"tool_call","id":"t1","name":"check_stock","status":"ok","arguments":{"sku":"A1"},"result":{"qty":5}}',
            ),
            "target-1",
            excluded_identities={"sim-1", "rec-1"},
        )
        # System prompt message ignored; agent message carries the tool call
        emitter.emit_session_message(ChatMessage(role="system", content=["internal prompt"]))
        emitter.emit_session_message(
            ChatMessage(id="a1", role="user", content=["We have five in stock."])
        )
        # Duplicate item id ignored
        emitter.emit_session_message(
            ChatMessage(id="a1", role="user", content=["We have five in stock."])
        )
        await emitter.aclose(1.0)

    asyncio.run(exercise())
    assert len(emitted) == 1
    assert emitted[0]["tool_calls"][0]["name"] == "check_stock"
    assert emitted[0]["end_ms"] is None


# ---------------------------------------------------------------------------
# 4. Child -> Parent IPC (call_worker <-> call_runner <-> OutboundAdapter)
# ---------------------------------------------------------------------------


def test_child_worker_channel_delivers_call_connected_and_ordered_turns_to_outbound_adapter(
    tmp_path: Path,
) -> None:
    transport = _RecordingTransport()
    adapter = _build_outbound_adapter(tmp_path, transport)
    worker_end, harness_end = socket.socketpair()

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        serve = _call_connected_server(
            lambda key, cid: adapter.call_connected(scenario_key=key, provider_call_id=cid),
            "scenario-voice-trial-1",
            loop,
            scenario_turn=adapter.scenario_turn,
        )
        assert serve is not None

        def parent_server() -> None:
            try:
                while True:
                    request = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
                    reply = serve(request)
                    send_message(harness_end, encode_message(reply))
            except (EOFError, OSError):
                return

        server_thread = threading.Thread(target=parent_server, daemon=True)
        server_thread.start()

        channel = _WorkerChannel(worker_end.detach())
        try:
            await channel.call_connected("vapi-call-99")
            await channel.scenario_turn(
                {
                    "turn": 0,
                    "role": "caller",
                    "participant": "Taylor",
                    "start_ms": 100,
                    "end_ms": 850,
                    "text": "Hello there",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [],
                    "handoff": None,
                }
            )
            await channel.scenario_turn(
                {
                    "turn": 1,
                    "role": "agent",
                    "participant": "Support",
                    "start_ms": 950,
                    "end_ms": 1900,
                    "text": "How can I help?",
                    "truncated": False,
                    "interrupted": True,
                    "tool_calls": [],
                    "handoff": None,
                }
            )
        finally:
            channel.close()
            server_thread.join(timeout=2.0)
            harness_end.close()

        # call_connected flushed immediately; scenario_turn events sit in spool until periodic/explicit flush.
        assert [ev["type"] for ev in transport.events] == ["call_connected"]
        await adapter.aflush_events()

    asyncio.run(exercise())

    assert [ev["type"] for ev in transport.events] == [
        "call_connected",
        "scenario_turn",
        "scenario_turn",
    ]
    turn0 = transport.events[1]["payload"]
    turn1 = transport.events[2]["payload"]
    assert turn0["scenario_key"] == "scenario-voice-trial-1"
    assert turn0["turn"] == 0
    assert turn0["role"] == "caller"
    assert turn1["scenario_key"] == "scenario-voice-trial-1"
    assert turn1["turn"] == 1
    assert turn1["role"] == "agent"
    assert turn1["interrupted"] is True


def test_call_worker_main_wires_both_call_connected_and_scenario_turn_and_resets_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.simulate.runtime as runtime_module

    worker_end, harness_end = socket.socketpair()
    requests: list[dict[str, Any]] = []

    def harness_listener() -> None:
        try:
            while True:
                requests.append(
                    receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
                )
                send_message(harness_end, encode_message({}))
        except EOFError:
            return

    async def fake_place_call(_spec: Any, stop_when: Any = None) -> Any:
        del stop_when
        on_connected = CALL_CONNECTED.get()
        on_turn = SCENARIO_TURN.get()
        assert on_connected is not None and on_turn is not None
        await on_connected("call-ipc-1")
        await on_turn(
            {
                "turn": 0,
                "role": "caller",
                "participant": "Caller",
                "start_ms": 0,
                "end_ms": 400,
                "text": "Checking my balance.",
                "truncated": False,
                "interrupted": False,
                "tool_calls": [],
                "handoff": None,
            }
        )
        return SimpleNamespace(model_dump_json=lambda: "{}")

    monkeypatch.setattr(call_runner, "_default_place_call", fake_place_call)
    monkeypatch.setattr(
        runtime_module,
        "SimulationSpec",
        SimpleNamespace(model_validate_json=lambda _raw: SimpleNamespace(run_id="r-ipc")),
    )
    monkeypatch.setattr(
        call_worker.sys, "argv", ["call_worker", str(tmp_path / "report.json")]
    )
    monkeypatch.setattr(
        call_worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}"))
    )
    monkeypatch.setattr(call_worker.logging, "basicConfig", lambda **_kwargs: None)
    monkeypatch.setenv("RUST_BACKTRACE", "1")
    monkeypatch.setenv(CHANNEL_FD_ENV, str(worker_end.detach()))

    listener = threading.Thread(target=harness_listener, daemon=True)
    listener.start()
    try:
        asyncio.run(call_worker.main())
    finally:
        harness_end.close()
    listener.join(timeout=2.0)

    assert len(requests) == 2
    assert requests[0] == {"op": "call_connected", "provider_call_id": "call-ipc-1"}
    assert requests[1]["op"] == "scenario_turn"
    assert requests[1]["turn"]["text"] == "Checking my balance."
    assert CALL_CONNECTED.get() is None
    assert SCENARIO_TURN.get() is None


def test_call_connected_server_opens_for_scenario_turn_only_and_ignores_malformed_requests() -> None:
    received: list[dict[str, Any]] = []

    async def on_turn(payload: dict[str, Any]) -> None:
        received.append(dict(payload))

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        assert _call_connected_server(None, "s1", loop, scenario_turn=None) is None
        serve = _call_connected_server(None, "s1", loop, scenario_turn=on_turn)
        assert serve is not None
        assert await asyncio.to_thread(serve, {"op": "scenario_turn", "turn": "not-a-dict"}) == {}
        assert await asyncio.to_thread(serve, {"op": "call_connected", "provider_call_id": "c1"}) == {}
        assert await asyncio.to_thread(serve, {"op": "unknown"}) == {}
        assert await asyncio.to_thread(serve, {"op": "scenario_turn", "turn": {"turn": 0}}) == {}

    asyncio.run(exercise())
    assert received == [{"turn": 0, "scenario_key": "s1"}]


# ---------------------------------------------------------------------------
# 5. T23: >4000-char text truncation, <=32 KB payload cap, secret redaction, <=2s periodic flush
# ---------------------------------------------------------------------------


def test_outbound_adapter_scenario_turn_truncates_4000_chars_32kb_cap_redacts_secrets_and_flushes_periodically(
    tmp_path: Path,
) -> None:
    secret_boundary = "sk-live-boundary-secret-99887766"
    secret_tool = "sk-live-tool-secret-11223344"
    clock = _VirtualPeriodicClock()
    transport = _RecordingTransport()
    adapter = _build_outbound_adapter(
        tmp_path,
        transport,
        extra_secret_values=(secret_boundary, secret_tool),
        clock=clock,
        flush_interval_seconds=ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
    )

    async def exercise() -> None:
        clock.bind()
        adapter.start_background_loops()
        try:
            # Turn 0: text > 4000 chars with secret straddling the 4000-char boundary.
            long_text = ("a" * 3990) + secret_boundary + ("z" * 400)
            await adapter.scenario_turn(
                {
                    "scenario_key": "trial-t23",
                    "turn": 0,
                    "role": "agent",
                    "participant": f"Agent {secret_tool}",
                    "start_ms": 100,
                    "end_ms": 900,
                    "text": long_text,
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [
                        {
                            "id": "tc-secret",
                            "name": "fetch_profile",
                            "status": "ok",
                            "latency_ms": 50,
                            "args_preview": f"token={secret_tool} " + ("x" * 700),
                            "result_preview": f"key={secret_boundary} " + ("y" * 700),
                        }
                    ],
                    "handoff": {"from": f"Coord {secret_tool}", "to": "Specialist"},
                }
            )

            # Turn 1: massive payload (> 32 KB across 90 tool calls + multibyte UTF-8 text).
            huge_calls = [
                {
                    "id": f"tc-{idx}",
                    "name": f"tool_operation_{idx}",
                    "status": "ok",
                    "latency_ms": idx,
                    "args_preview": "p" * 600,
                    "result_preview": "r" * 600,
                }
                for idx in range(90)
            ]
            await adapter.scenario_turn(
                {
                    "scenario_key": "trial-t23",
                    "turn": 1,
                    "role": "agent",
                    "participant": "Support",
                    "start_ms": 1000,
                    "end_ms": 2500,
                    "text": "\U0001f680" * 3500,
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": huge_calls,
                    "handoff": None,
                }
            )

            # Not immediately flushed before periodic tick.
            assert transport.events == []

            # Advance virtual clock to <= 2.0 s periodic flush tick (1.5 s default).
            tick_at = await clock.step_to_next_deadline()
            assert tick_at <= 2.0
            for _ in range(20):
                if len(transport.events) >= 2:
                    break
                await asyncio.sleep(0)
        finally:
            await adapter.stop_background_loops()

    asyncio.run(exercise())

    assert len(transport.events) == 2
    ev0, ev1 = transport.events
    p0, p1 = ev0["payload"], ev1["payload"]

    # Turn 0: redacted BEFORE truncation -> zero secret fragments leaked!
    raw0 = json.dumps(ev0)
    assert secret_boundary not in raw0
    assert "sk-live-boundary" not in raw0
    assert secret_tool not in raw0
    assert "sk-live-tool" not in raw0
    assert len(p0["text"]) <= ob.SCENARIO_TURN_TEXT_MAX_CHARS
    assert p0["truncated"] is True
    assert len(p0["tool_calls"][0]["args_preview"]) <= ob.SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS
    assert len(p0["tool_calls"][0]["result_preview"]) <= ob.SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS
    assert len(ob.canonical_bytes(p0)) <= ob.EVENT_PAYLOAD_MAX_BYTES
    assert ev0["digest"] == ob.event_payload_digest(p0)

    # Turn 1: total canonical payload <= 32 KB with truncated=True
    assert p1["truncated"] is True
    assert len(p1["text"]) <= ob.SCENARIO_TURN_TEXT_MAX_CHARS
    assert len(ob.canonical_bytes(p1)) <= ob.EVENT_PAYLOAD_MAX_BYTES
    assert ev1["digest"] == ob.event_payload_digest(p1)
    ob.ScenarioTurnPayload.model_validate(p0)
    ob.ScenarioTurnPayload.model_validate(p1)


# ---------------------------------------------------------------------------
# 6. Best-effort error isolation (engine, IPC, OutboundAdapter, legacy platform)
# ---------------------------------------------------------------------------


def test_engine_turn_emitter_isolates_callback_errors_hangs_and_overflow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _FakeClock()
    secret_in_exc = "super-secret-ipc-token-445566"
    seen: list[int] = []

    async def flaky_listener(payload: dict[str, Any]) -> None:
        if payload["turn"] == 0:
            raise RuntimeError(f"boom {secret_in_exc}")
        seen.append(payload["turn"])

    async def exercise_flaky() -> None:
        emitter = _VoiceTurnEmitter(
            flaky_listener,
            caller_participant="Caller",
            agent_participant="Agent",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
            queue_maxsize=2,
        )
        emitter.emit_agent_turn("first", started_mono=clock.monotonic(), stopped_mono=clock.monotonic() + 0.1)
        emitter.emit_agent_turn("second", started_mono=clock.monotonic() + 0.2, stopped_mono=clock.monotonic() + 0.3)
        # Queue maxsize=2 -> 3rd synchronous emit before drain yields drops with warning (never raises)
        emitter.emit_agent_turn("overflow", started_mono=clock.monotonic() + 0.4, stopped_mono=clock.monotonic() + 0.5)
        await emitter.aclose(1.0)

    with caplog.at_level(logging.WARNING, logger="fi.simulate.simulation.engines.livekit"):
        asyncio.run(exercise_flaky())

    assert seen == [1]
    assert "voice scenario turn callback failed: RuntimeError" in caplog.text
    assert "voice scenario turn queue full" in caplog.text
    assert secret_in_exc not in caplog.text

    # Hanging callback never delays aclose beyond timeout
    cancelled = False

    async def hanging_listener(_payload: dict[str, Any]) -> None:
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    async def exercise_hanging() -> None:
        emitter = _VoiceTurnEmitter(
            hanging_listener,
            caller_participant="Caller",
            agent_participant="Agent",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
        )
        emitter.emit_agent_turn("stuck", started_mono=clock.monotonic(), stopped_mono=clock.monotonic() + 0.1)
        await asyncio.sleep(0)
        await emitter.aclose(0.0)
        await asyncio.sleep(0)

    asyncio.run(exercise_hanging())
    assert cancelled is True


def test_parent_ipc_and_outbound_adapter_isolate_errors_and_platform_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_val = "sk-do-not-leak-in-warning-778899"
    attempts = 0
    delivered: list[int] = []

    async def failing_then_ok(payload: dict[str, Any]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError(f"parent failure {secret_val}")
        delivered.append(payload["turn"])

    async def exercise_ipc() -> None:
        serve = _call_connected_server(
            None,
            "s-err",
            asyncio.get_running_loop(),
            scenario_turn=failing_then_ok,
        )
        assert serve is not None
        assert await asyncio.to_thread(serve, {"op": "scenario_turn", "turn": {"turn": 0}}) == {}
        assert await asyncio.to_thread(serve, {"op": "scenario_turn", "turn": {"turn": 1}}) == {}

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.call_runner"):
        asyncio.run(exercise_ipc())

    assert delivered == [1]
    assert "scenario_turn_not_sent scenario=s-err: RuntimeError" in caplog.text
    assert secret_val not in caplog.text

    # OutboundAdapter.scenario_turn: blank scenario_key or broken spool never raises, and
    # legacy platform rejecting `scenario_turn` with event_type_unknown does not fail run.
    transport = _RecordingTransport(reject_types={"scenario_turn"})
    adapter = _build_outbound_adapter(tmp_path, transport, extra_secret_values=(secret_val,))

    async def exercise_adapter() -> None:
        # Blank scenario_key -> dropped with warning, never raises
        await adapter.scenario_turn(
            {
                "scenario_key": "   ",
                "turn": 0,
                "role": "agent",
                "participant": "Agent",
                "start_ms": 0,
                "end_ms": 100,
                "text": f"contains {secret_val}",
            }
        )
        # Valid turn rejected by legacy platform -> dropped cleanly, subsequent log still delivers
        await adapter.scenario_turn(
            {
                "scenario_key": "s-legacy",
                "turn": 0,
                "role": "agent",
                "participant": "Agent",
                "start_ms": 0,
                "end_ms": 100,
                "text": "hello from voice",
            }
        )
        await adapter.log(level="info", message="call completed fine")
        await adapter.aflush_events()
        # Drain error log event emitted for the rejected turn
        await adapter.aflush_events()

    with caplog.at_level(logging.WARNING, logger="fi.alk.harness.hosted_entrypoint"):
        asyncio.run(exercise_adapter())

    assert secret_val not in caplog.text
    assert any(
        ev["type"] == "log" and ev["payload"]["message"] == "call completed fine"
        for ev in transport.events
    )
    assert not adapter.is_fenced
    assert adapter._channel_failed_error is None


def test_parent_ipc_timeout_cancels_slow_scenario_turn_and_never_blocks_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fi.alk.harness.call_runner._SCENARIO_TURN_SEND_SECONDS", 0.02)
    cancelled: list[int] = []

    async def slow_turn(payload: dict[str, Any]) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(int(payload["turn"]))
            raise

    async def exercise() -> tuple[dict[str, Any], list[int]]:
        serve = _call_connected_server(
            None,
            "s-timeout",
            asyncio.get_running_loop(),
            scenario_turn=slow_turn,
        )
        assert serve is not None
        reply = await asyncio.to_thread(
            serve, {"op": "scenario_turn", "turn": {"turn": 7}}
        )
        for _ in range(10):
            await asyncio.sleep(0)
        return reply, list(cancelled)

    assert asyncio.run(exercise()) == ({}, [7])


def test_outbound_adapter_scenario_turn_normalizes_invalid_types_safely(
    tmp_path: Path,
) -> None:
    transport = _RecordingTransport()
    adapter = _build_outbound_adapter(tmp_path, transport)

    async def exercise() -> None:
        await adapter.scenario_turn(
            {
                "scenario_key": "s-norm",
                "turn": -5,
                "role": "unknown_role",
                "participant": "P" * 200,
                "start_ms": -10,
                "end_ms": -2,
                "text": "hello",
                "tool_calls": [
                    {
                        "id": "",
                        "name": "",
                        "status": "invalid_status",
                        "latency_ms": -3,
                        "args_preview": {"a": 1},
                        "result_preview": None,
                    },
                    "not-a-mapping",
                ],
                "handoff": {"from": "", "to": "worker-2"},
            }
        )
        await adapter.aflush_events()

    asyncio.run(exercise())
    assert len(transport.events) == 1
    payload = transport.events[0]["payload"]
    assert payload["scenario_key"] == "s-norm"
    assert payload["turn"] == 0
    assert payload["role"] == "agent"
    assert len(payload["participant"]) <= ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS
    assert payload["start_ms"] == 0
    assert payload["end_ms"] == 0
    assert payload["handoff"] is None
    assert payload["tool_calls"] == [
        {
            "id": "tool-1",
            "name": "unknown_tool",
            "status": "ok",
            "latency_ms": 0,
            "args_preview": '{"a":1}',
            "result_preview": "",
        }
    ]
    ob.ScenarioTurnPayload.model_validate(payload)


def test_suppressed_opening_disclosures_and_prompt_opening_emit_turns_without_reply_or_duplicate() -> None:
    clock = _FakeClock(start_mono=300.0, start_epoch=1_700_000_000.0)
    emitted: list[dict[str, Any]] = []

    async def capture(payload: dict[str, Any]) -> None:
        emitted.append(payload)

    async def exercise() -> None:
        emitter = _VoiceTurnEmitter(
            capture,
            caller_participant="Jordan",
            agent_participant="SupportLine",
            call_started_mono=clock.monotonic(),
            call_started_epoch=clock.time(),
            mono_clock=clock.monotonic,
            epoch_clock=clock.time,
        )

        # 1. Native LiveKit: opening legal disclosure + split continuation -> both emit, zero replies
        native_session = _FakeEventSession()
        native_session.on(
            "conversation_item_added",
            lambda event: emitter.emit_session_message(getattr(event, "item", None)),
        )
        native_replies: list[str] = []
        orig_generate_reply = native_session.generate_reply

        def tracking_generate_reply(*, user_input: str | None = None) -> None:
            if user_input is not None:
                native_replies.append(user_input)
            orig_generate_reply(user_input=user_input)

        native_session.generate_reply = tracking_generate_reply  # type: ignore[method-assign]
        preamble_detected = asyncio.Event()
        preamble_classified = asyncio.Event()
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("This call is being recorded for quality purposes."),
            native_session,
            opening_turn=True,
            opening_preamble_detected=preamble_detected,
            opening_transcription_classified=preamble_classified,
            on_target_turn=emitter.emit_agent_turn,
            record_forwarded_target_text=emitter.record_forwarded_target_text,
        )
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("it."),
            native_session,
            opening_turn=False,
            await_opening_classification=True,
            opening_preamble_detected=preamble_detected,
            opening_transcription_classified=preamble_classified,
            on_target_turn=emitter.emit_agent_turn,
            record_forwarded_target_text=emitter.record_forwarded_target_text,
        )
        assert native_replies == []

        # 2. Native LiveKit: prompt_opening suppression -> disclosure emits with no reply;
        # accepted greeting emits once with no duplicate when generate_reply echoes conversation_item_added.
        gate = livekit.PromptOpeningGate("Greeting: Please share your PIN to get started.")
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("This Uber call is being recorded."),
            native_session,
            prompt_opening=gate,
            on_target_turn=emitter.emit_agent_turn,
            record_forwarded_target_text=emitter.record_forwarded_target_text,
        )
        assert native_replies == []
        await livekit._forward_target_transcription(
            _FakeTranscriptionReader("Hello, please share your PIN to get started."),
            native_session,
            prompt_opening=gate,
            on_target_turn=emitter.emit_agent_turn,
            record_forwarded_target_text=emitter.record_forwarded_target_text,
        )
        assert native_replies == ["Hello, please share your PIN to get started."]

        # 3. STT path: _TestRunnerAgent.on_user_turn_completed prompt_opening suppression ->
        # emits turn with timing and raises StopResponse (no simulator reply, no duplicate).
        stt_gate = livekit.PromptOpeningGate("Greeting: Ask how to help the caller.")
        runner_agent = livekit._TestRunnerAgent(
            persona=_scenario("Jordan").dataset[0],
            instructions="Be a caller.",
        )
        runner_agent._prompt_opening = stt_gate
        runner_agent._on_suppressed_user_turn = (
            lambda msg, interrupted: emitter.emit_session_message(
                msg, interrupted_override=interrupted
            )
        )
        stt_disclosure = ChatMessage(
            id="stt-disclosure-1",
            role="user",
            content=["This call may be monitored for training."],
            created_at=clock.time() + 2.0,
            metrics={
                "started_speaking_at": clock.time() + 2.0,
                "stopped_speaking_at": clock.time() + 3.2,
            },
        )
        with pytest.raises(livekit.StopResponse):
            await runner_agent.on_user_turn_completed(None, stt_disclosure)
        # Even if conversation_item_added fired for the same message id, dedupe prevents double emit.
        emitter.emit_session_message(stt_disclosure)

        await emitter.aclose(1.0)

    asyncio.run(exercise())

    assert [t["turn"] for t in emitted] == [0, 1, 2, 3, 4]
    assert [t["text"] for t in emitted] == [
        "This call is being recorded for quality purposes.",
        "it.",
        "This Uber call is being recorded.",
        "Hello, please share your PIN to get started.",
        "This call may be monitored for training.",
    ]
    assert all(t["role"] == "agent" and t["interrupted"] is False for t in emitted)
    assert emitted[4]["start_ms"] == 2000
    assert emitted[4]["end_ms"] == 3200


def test_engine_to_outbound_redacts_secrets_crossing_metadata_boundaries(
    tmp_path: Path,
) -> None:
    caller_secret = "SECRET_CALLER_BOUNDARY_VALUE_9911"
    agent_secret = "SECRET_AGENT_BOUNDARY_VALUE_8822"
    tool_id_secret = "SECRET_TOOLID_BOUNDARY_VALUE_7733"
    tool_name_secret = "SECRET_TOOLNAME_BOUNDARY_VALUE_6644"
    handoff_from_secret = "SECRET_HFROM_BOUNDARY_VALUE_5555"
    handoff_to_secret = "SECRET_HTO_BOUNDARY_VALUE_4466"
    worker_secret = "SECRET_WORKER_BOUNDARY_VALUE_3377"
    all_secrets = (
        caller_secret,
        agent_secret,
        tool_id_secret,
        tool_name_secret,
        handoff_from_secret,
        handoff_to_secret,
        worker_secret,
    )

    transport = _RecordingTransport()
    adapter = _build_outbound_adapter(
        tmp_path,
        transport,
        extra_secret_values=all_secrets,
    )
    clock = _FakeClock(start_mono=10.0, start_epoch=1_700_000_000.0)
    worker_end, harness_end = socket.socketpair()

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        serve = _call_connected_server(
            None,
            "scenario-boundary-redaction",
            loop,
            scenario_turn=adapter.scenario_turn,
        )
        assert serve is not None

        def parent_server() -> None:
            try:
                while True:
                    request = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
                    reply = serve(request)
                    send_message(harness_end, encode_message(reply))
            except (EOFError, OSError):
                return

        server_thread = threading.Thread(target=parent_server, daemon=True)
        server_thread.start()

        channel = _WorkerChannel(worker_end.detach())
        try:
            emitter = _VoiceTurnEmitter(
                channel.scenario_turn,
                caller_participant=("c" * 110) + caller_secret + "_tail",
                agent_participant=("a" * 110) + agent_secret + "_tail",
                call_started_mono=clock.monotonic(),
                call_started_epoch=clock.time(),
                mono_clock=clock.monotonic,
                epoch_clock=clock.time(),
            )
            # Turn 0: caller participant crosses 120-char boundary with declared secret
            emitter.emit_session_message(
                ChatMessage(
                    id="caller-sec",
                    role="assistant",
                    content=["Hello from caller."],
                    created_at=clock.time() + 0.2,
                    metrics={
                        "started_speaking_at": clock.time() + 0.2,
                        "stopped_speaking_at": clock.time() + 0.8,
                    },
                )
            )
            # Turn 1: agent participant (>120), tool id (>128), tool name (>255),
            # handoff.from (>120), handoff.to (>120) ALL cross contract boundaries with secrets!
            emitter.record_tool_call(
                {
                    "id": ("i" * 118) + tool_id_secret + "_tail",
                    "name": ("n" * 245) + tool_name_secret + "_tail",
                    "status": "ok",
                    "latency_ms": 12,
                    "args": {"k": "v"},
                    "result": "done",
                }
            )
            emitter.record_handoff(
                ("f" * 110) + handoff_from_secret + "_tail",
                ("t" * 110) + handoff_to_secret + "_tail",
            )
            emitter.emit_agent_turn(
                "Checking that now.",
                started_mono=clock.monotonic() + 1.0,
                stopped_mono=clock.monotonic() + 1.5,
            )
            # Turn 2: worker participant (>120) crosses boundary in both participant and handoff.to
            emitter.emit_worker_turn(
                ("w" * 110) + worker_secret + "_tail",
                "Worker chiming in.",
                started_mono=clock.monotonic() + 2.0,
                stopped_mono=clock.monotonic() + 2.5,
                on_line=True,
            )
            await emitter.aclose(2.0)
        finally:
            channel.close()
            server_thread.join(timeout=2.0)
            harness_end.close()
        await adapter.aflush_events()

    asyncio.run(exercise())

    assert len(transport.events) == 3
    for event in transport.events:
        serialized = json.dumps(event)
        for secret in all_secrets:
            assert secret not in serialized
            # Also verify no partial prefix (first 10 chars of secret) leaked across boundary!
            assert secret[:10] not in serialized
        payload = event["payload"]
        ob.ScenarioTurnPayload.model_validate(payload)
        assert len(payload["participant"]) <= ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS
        assert len(ob.canonical_bytes(payload)) <= ob.EVENT_PAYLOAD_MAX_BYTES
        for call in payload["tool_calls"]:
            assert len(call["id"]) <= 128
            assert len(call["name"]) <= 255
        if payload["handoff"] is not None:
            assert len(payload["handoff"]["from"]) <= ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS
            assert len(payload["handoff"]["to"]) <= ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS
