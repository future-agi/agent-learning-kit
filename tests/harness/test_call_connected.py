from __future__ import annotations

import asyncio
import contextlib
import io
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from fi.alk.harness import call_runner, call_worker
from fi.alk.harness.call_runner import _call_connected_server
from fi.alk.harness.call_worker import _call_announcer
from fi.alk.harness.isolated_process import (
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    encode_message,
    receive_message,
    send_message,
)
from fi.simulate.simulation.engines import livekit
from fi.simulate.simulation.engines.livekit import (
    CALL_CONNECTED,
    _announce_call,
    _announce_in_background,
    _settle_announcement,
)


def test_the_worker_sends_each_placed_call_to_the_harness_and_waits_for_its_answer() -> None:
    worker_end, harness_end = socket.socketpair()
    try:
        announce = _call_announcer(worker_end.detach())

        async def both() -> dict:
            sent = asyncio.create_task(announce("call-1"))
            request = await asyncio.to_thread(
                receive_message, harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES
            )
            assert not sent.done()
            send_message(harness_end, encode_message({}))
            await sent
            return request

        assert asyncio.run(both()) == {"op": "call_connected", "provider_call_id": "call-1"}
    finally:
        harness_end.close()


def test_the_harness_tells_the_platform_the_call_under_its_scenario_before_answering() -> None:
    told: list[tuple[str, str]] = []

    async def call_connected(scenario_key: str, provider_call_id: str) -> None:
        told.append((scenario_key, provider_call_id))

    async def run() -> dict:
        serve = _call_connected_server(call_connected, "s1", asyncio.get_running_loop())
        return await asyncio.to_thread(
            serve, {"op": "call_connected", "provider_call_id": "call-1"}
        )

    assert asyncio.run(run()) == {}
    assert told == [("s1", "call-1")]


@pytest.mark.parametrize(
    "request_",
    [{"op": "other", "provider_call_id": "call-1"}, {"op": "call_connected", "provider_call_id": ""}],
)
def test_the_harness_ignores_anything_but_a_named_call(request_) -> None:
    told: list[str] = []

    async def call_connected(scenario_key: str, provider_call_id: str) -> None:
        told.append(provider_call_id)

    async def run() -> dict:
        serve = _call_connected_server(call_connected, "s1", asyncio.get_running_loop())
        return await asyncio.to_thread(serve, request_)

    assert asyncio.run(run()) == {}
    assert told == []


def test_a_platform_that_cannot_be_told_never_holds_the_call(monkeypatch) -> None:
    monkeypatch.setattr("fi.alk.harness.call_runner._CALL_CONNECTED_SEND_SECONDS", 0.05)
    cancelled: list[str] = []

    async def call_connected(scenario_key: str, provider_call_id: str) -> None:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(provider_call_id)
            raise

    async def run() -> tuple[dict, list[str]]:
        serve = _call_connected_server(call_connected, "s1", asyncio.get_running_loop())
        answer = await asyncio.to_thread(
            serve, {"op": "call_connected", "provider_call_id": "call-1"}
        )
        for _ in range(10):
            await asyncio.sleep(0)
        return answer, list(cancelled)

    assert asyncio.run(run()) == ({}, ["call-1"])


def test_a_cancelled_announcement_never_holds_the_worker_s_exit() -> None:
    worker_end, harness_end = socket.socketpair()
    late_answer = threading.Timer(2.0, send_message, (harness_end, encode_message({})))
    try:
        announce = _call_announcer(worker_end.detach())

        async def cancelled() -> None:
            sent = asyncio.create_task(announce("call-1"))
            await asyncio.to_thread(receive_message, harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
            sent.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sent

        late_answer.start()
        started = time.monotonic()
        asyncio.run(cancelled())
        assert time.monotonic() - started < 1.0
    finally:
        late_answer.cancel()
        harness_end.close()


def test_a_closed_channel_fails_the_announcement_not_the_call() -> None:
    worker_end, harness_end = socket.socketpair()
    announce = _call_announcer(worker_end.detach())
    harness_end.close()
    with pytest.raises(OSError):
        asyncio.run(announce("call-1"))


def test_the_call_worker_names_the_engine_s_placed_call_over_its_channel(tmp_path, monkeypatch) -> None:
    import fi.simulate.runtime as runtime_module

    worker_end, harness_end = socket.socketpair()
    requests: list[dict] = []

    def harness() -> None:
        requests.append(receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES))
        send_message(harness_end, encode_message({}))

    async def place_call(spec, stop_when=None):
        await _announce_call("call-1")
        return SimpleNamespace(model_dump_json=lambda: "{}")

    monkeypatch.setattr(call_runner, "_default_place_call", place_call)
    monkeypatch.setattr(
        runtime_module,
        "SimulationSpec",
        SimpleNamespace(model_validate_json=lambda _raw: SimpleNamespace(run_id="r1")),
    )
    monkeypatch.setattr(call_worker.sys, "argv", ["call_worker", str(tmp_path / "report.json")])
    monkeypatch.setattr(call_worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}")))
    monkeypatch.setattr(call_worker.logging, "basicConfig", lambda **_kwargs: None)
    monkeypatch.setenv("RUST_BACKTRACE", "1")
    monkeypatch.setenv(CHANNEL_FD_ENV, str(worker_end.detach()))
    listener = threading.Thread(target=harness, daemon=True)
    listener.start()
    try:
        asyncio.run(call_worker.main())
    finally:
        harness_end.close()
    listener.join(1)
    assert requests == [{"op": "call_connected", "provider_call_id": "call-1"}]


def test_no_hook_serves_no_channel() -> None:
    async def run() -> object:
        return _call_connected_server(None, "s1", asyncio.get_running_loop())

    assert asyncio.run(run()) is None


def test_the_engine_names_a_placed_call_to_whoever_listens() -> None:
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    async def run() -> None:
        CALL_CONNECTED.set(listen)
        await _announce_call("call-1")
        await _announce_call(None)

    asyncio.run(run())
    assert heard == ["call-1"]


def test_a_listener_that_fails_never_fails_the_call(caplog) -> None:
    async def broken(provider_call_id: str) -> None:
        raise RuntimeError("channel closed")

    async def run() -> None:
        CALL_CONNECTED.set(broken)
        await _announce_call("call-1")

    asyncio.run(run())
    assert "voice call connected callback failed" in caplog.text


def test_with_no_listener_the_engine_says_nothing() -> None:
    assert asyncio.run(_announce_call("call-1")) is None
    assert livekit.CALL_CONNECTED.get() is None


def test_a_slow_platform_never_holds_up_the_call() -> None:
    answered = asyncio.Event()
    heard: list[str] = []

    async def slow(provider_call_id: str) -> None:
        await answered.wait()
        heard.append(provider_call_id)

    async def run() -> tuple[bool, bool]:
        CALL_CONNECTED.set(slow)
        task = _announce_in_background("call-1")
        await asyncio.sleep(0)
        pending = not task.done()
        answered.set()
        await _settle_announcement(task, 1.0)
        return pending, task.done()

    assert asyncio.run(run()) == (True, True)
    assert heard == ["call-1"]


def test_an_announcement_still_waiting_at_cleanup_is_cancelled() -> None:
    async def never(provider_call_id: str) -> None:
        await asyncio.Event().wait()

    async def run() -> bool:
        CALL_CONNECTED.set(never)
        task = _announce_in_background("call-1")
        await _settle_announcement(task, 0.05)
        await asyncio.sleep(0)
        return task.cancelled()

    assert asyncio.run(run()) is True


def _make_engine_fakes(
    monkeypatch,
    *,
    target_identity: str = "target-agent",
    sip_response: object = None,
    sip_participant_attrs: dict[str, str] | None = None,
    sip_error: Exception | None = None,
    dispatch_error: Exception | None = None,
):
    from fi.simulate.agent.definition import AgentDefinition
    from fi.simulate.simulation.models import Persona, Scenario

    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")

    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO

    class _FakeRoom:
        def __init__(self) -> None:
            self.remote_participants = {
                "target": SimpleNamespace(
                    identity=target_identity,
                    sid="participant-target",
                    attributes={},
                    track_publications={
                        "track-target": SimpleNamespace(sid="track-target", kind=audio_kind)
                    },
                )
            }

        async def connect(self, _url, _token):
            pass

        async def disconnect(self):
            pass

        def on(self, _event, callback=None):
            return callback

        def off(self, _event, _callback):
            pass

        def register_text_stream_handler(self, _topic, handler=None):
            return handler

        def unregister_text_stream_handler(self, _topic):
            pass

    room = _FakeRoom()

    class _FakeSession:
        def __init__(self) -> None:
            self.history = SimpleNamespace(
                items=[
                    SimpleNamespace(type="message", role="user", text_content="hi"),
                    SimpleNamespace(type="message", role="assistant", text_content="ok"),
                ]
            )

        def on(self, event, callback):
            if event == "close":
                asyncio.get_running_loop().call_soon(callback, None)

        def shutdown(self, *, drain=True):
            pass

        async def wait_for_inactive(self):
            pass

    class _FakeCustomerAgent:
        def __init__(self) -> None:
            self.end_requested = asyncio.Event()
            self.end_requested.set()

        def end_of_call(self):
            pass

        async def start_session(self, _room, **_kwargs):
            return _FakeSession()

        def open_conversation(self):
            pass

    class _FakeSip:
        async def create_sip_participant(self, request):
            if sip_error is not None:
                raise sip_error
            attributes = {"sip.callStatus": "active", **(sip_participant_attrs or {})}
            room.remote_participants[request.participant_identity] = SimpleNamespace(
                identity=request.participant_identity,
                sid="participant-sip",
                attributes=attributes,
                track_publications={
                    "track-sip": SimpleNamespace(sid="track-sip", kind=audio_kind)
                },
            )
            return sip_response

    class _FakeRoomApi:
        async def create_room(self, _request):
            pass

        async def delete_room(self, _request):
            pass

    class _FakeDispatch:
        async def create_dispatch(self, _request):
            if dispatch_error is not None:
                raise dispatch_error
            return SimpleNamespace(id="AD_dispatch_1")

    class _FakeApi:
        def __init__(self) -> None:
            self.room = _FakeRoomApi()
            self.agent_dispatch = _FakeDispatch()
            self.sip = _FakeSip()

        async def aclose(self):
            pass

    class _FakeToken:
        def __init__(self, *_args):
            pass

        def with_identity(self, _identity):
            return self

        def with_grants(self, _grants):
            return self

        def to_jwt(self):
            return "jwt-token"

    monkeypatch.setattr(livekit.rtc, "Room", lambda: room)
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_args: _FakeApi())
    monkeypatch.setattr(livekit, "AccessToken", _FakeToken)
    engine = livekit.LiveKitEngine()

    async def _fake_create(_persona, _scenario, **_kwargs):
        return _FakeCustomerAgent(), None

    monkeypatch.setattr(engine, "_create_customer_agent", _fake_create)

    scenario = Scenario(
        name="voice",
        dataset=[
            Persona(
                persona={"name": "Caller"},
                situation="Need help.",
                outcome="Resolved.",
            )
        ],
    )
    return engine, AgentDefinition, scenario


def test_phone_sip_outbound_emits_call_connected_with_sip_call_id(monkeypatch) -> None:
    engine, AgentDefinition, scenario = _make_engine_fakes(
        monkeypatch,
        target_identity="sip-target",
        sip_response=SimpleNamespace(sip_call_id="SCL_phone_123", participant_id="PA_1"),
    )
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    agent = AgentDefinition(
        name="phone-target",
        url="wss://livekit.example.com",
        room_name="phone-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Answer calls.",
        target_participant_identity="sip-target",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_trunk",
            "sip_number": "+12065550100",
            "sip_call_to": "+14155550199",
        },
    )

    async def run() -> None:
        token = CALL_CONNECTED.set(listen)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_phone_1",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    asyncio.run(run())
    assert heard == ["SCL_phone_123"]


def test_phone_sip_outbound_falls_back_to_participant_attribute_then_room_name(monkeypatch) -> None:
    engine, AgentDefinition, scenario = _make_engine_fakes(
        monkeypatch,
        target_identity="sip-target",
        sip_response=None,
        sip_participant_attrs={"sip.callID": "sip-attr-call-42"},
    )
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    agent = AgentDefinition(
        name="phone-target",
        url="wss://livekit.example.com",
        room_name="phone-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Answer calls.",
        target_participant_identity="sip-target",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_trunk",
            "sip_number": "+12065550100",
            "sip_call_to": "+14155550199",
        },
    )

    async def run() -> None:
        token = CALL_CONNECTED.set(listen)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_phone_attr",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    asyncio.run(run())
    assert heard == ["sip-attr-call-42"]

    engine2, AgentDefinition2, scenario2 = _make_engine_fakes(
        monkeypatch,
        target_identity="sip-target",
        sip_response=None,
        sip_participant_attrs={},
    )
    heard_fallback: list[str] = []

    async def listen_fallback(provider_call_id: str) -> None:
        heard_fallback.append(provider_call_id)

    agent2 = AgentDefinition2(
        name="phone-target",
        url="wss://livekit.example.com",
        room_name="phone-fallback-{test_case_id}",
        room_mode="managed",
        system_prompt="Answer calls.",
        target_participant_identity="sip-target",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_trunk",
            "sip_number": "+12065550100",
            "sip_call_to": "+14155550199",
        },
    )

    async def run_fallback() -> object:
        token = CALL_CONNECTED.set(listen_fallback)
        try:
            return await engine2.run(
                agent_definition=agent2,
                scenario=scenario2,
                run_id="run_phone_room",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    report = asyncio.run(run_fallback())
    assert heard_fallback == [report.results[0].metadata["room_name"]]


def test_phone_sip_outbound_failure_does_not_emit_call_connected(monkeypatch) -> None:
    engine, AgentDefinition, scenario = _make_engine_fakes(
        monkeypatch,
        target_identity="sip-target",
        sip_error=RuntimeError("dial refused"),
    )
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    agent = AgentDefinition(
        name="phone-target",
        url="wss://livekit.example.com",
        room_name="phone-fail-{test_case_id}",
        room_mode="managed",
        system_prompt="Answer calls.",
        target_participant_identity="sip-target",
        transport={
            "kind": "sip_outbound",
            "sip_trunk_id": "ST_trunk",
            "sip_number": "+12065550100",
            "sip_call_to": "+14155550199",
        },
    )

    async def run() -> None:
        token = CALL_CONNECTED.set(listen)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_phone_fail",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    asyncio.run(run())
    assert heard == []


def test_livekit_managed_emits_call_connected_with_room_name(monkeypatch) -> None:
    engine, AgentDefinition, scenario = _make_engine_fakes(monkeypatch)
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    agent = AgentDefinition(
        name="lk-target",
        url="wss://livekit.example.com",
        room_name="harness-lk-room",
        room_mode="managed",
        system_prompt="Help caller.",
        transport={"kind": "webrtc"},
    )

    async def run() -> object:
        token = CALL_CONNECTED.set(listen)
        try:
            return await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_lk_1",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    report = asyncio.run(run())
    room_name = report.results[0].metadata["room_name"]
    assert room_name.startswith("harness-lk-room")
    assert heard == [room_name]


def test_livekit_managed_dispatch_failure_does_not_emit_call_connected(monkeypatch) -> None:
    engine, AgentDefinition, scenario = _make_engine_fakes(
        monkeypatch,
        dispatch_error=RuntimeError("dispatch failed"),
    )
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    agent = AgentDefinition(
        name="lk-target",
        url="wss://livekit.example.com",
        room_name="harness-lk-fail",
        room_mode="managed",
        system_prompt="Help caller.",
        transport={"kind": "webrtc"},
    )

    async def run() -> None:
        token = CALL_CONNECTED.set(listen)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_lk_fail",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    asyncio.run(run())
    assert heard == []


def test_livekit_external_room_emits_call_connected_with_room_name(monkeypatch) -> None:
    engine, AgentDefinition, scenario = _make_engine_fakes(monkeypatch)
    heard: list[str] = []

    async def listen(provider_call_id: str) -> None:
        heard.append(provider_call_id)

    agent = AgentDefinition(
        name="lk-external",
        url="wss://livekit.example.com",
        room_name="external-livekit-room",
        room_mode="external",
        system_prompt="Help caller.",
        transport={"kind": "webrtc"},
    )

    async def run() -> None:
        token = CALL_CONNECTED.set(listen)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_lk_ext",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(token)

    asyncio.run(run())
    assert heard == ["external-livekit-room"]
