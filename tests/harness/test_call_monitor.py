from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from fi.alk.harness import call_runner, call_worker, hosted_entrypoint as he
from fi.alk.harness.call_runner import _call_connected_server
from fi.alk.harness.call_worker import _call_monitor_announcer
from fi.alk.harness.isolated_process import (
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    encode_message,
    receive_message,
    send_message,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.outbound import (
    CallMonitorPayload,
    CallMonitorProvider,
    EventsClient,
    HostedCapabilities,
    OutboundEventType,
    OutboundSpool,
    TransportResponse,
    build_event_record,
)
from fi.simulate.agent.definition import AgentDefinition
from fi.simulate.simulation.bridge import vapi
from fi.simulate.simulation.bridge.connector import ConnectorConfig
from fi.simulate.simulation.bridge.vapi import VapiWebSocketConnector
from fi.simulate.simulation.engines import livekit
from fi.simulate.simulation.engines.livekit import (
    CALL_CONNECTED,
    CALL_MONITOR,
    _announce_call_monitor,
    _announce_in_background,
    _settle_announcement,
)
from fi.simulate.simulation.models import Persona, Scenario

SECRET_LISTEN_URL = "wss://phone-call-websocket.vapi.ai/call-secret-999/listen?token=cap_topsecret_xyz"


def _build_monitor_event(payload: dict) -> dict:
    return build_event_record(
        event_id="event_monitor_1",
        job_id="job-1",
        attempt_id="attempt-1",
        attempt_number=1,
        emitted_at=datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc),
        stage=HarnessStage.RUNNING,
        type=OutboundEventType.CALL_MONITOR,
        payload=payload,
    )


def _capabilities() -> HostedCapabilities:
    return HostedCapabilities.model_validate(
        {
            "schema_version": "futureagi.harness-capabilities.v1",
            "job_id": "job-1",
            "attempt_id": "attempt-1",
            "attempt_number": 1,
            "fence": "fence-1",
            "expires_at": "2026-12-05T12:00:00.000Z",
            "token": "bearer-secret",
            "endpoints": {
                "events": "https://platform.example/simulate/api/harness/attempts/attempt-1/events/",
                "results": "https://platform.example/simulate/api/harness/attempts/attempt-1/results/",
                "artifacts": "https://platform.example/simulate/api/harness/attempts/attempt-1/artifacts/",
                "scenarios": "https://platform.example/simulate/api/harness/attempts/attempt-1/scenarios/",
            },
        }
    )


# --------------------------------------------------------------------------- #
# 1. Payload schema & validation redaction
# --------------------------------------------------------------------------- #


def test_call_monitor_payload_accepts_valid_v1_4_shapes() -> None:
    record_null = _build_monitor_event(
        {
            "scenario_key": "billing-refund__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": SECRET_LISTEN_URL,
            "expires_at": None,
        }
    )
    assert record_null["type"] == "call_monitor"
    assert record_null["payload"] == {
        "scenario_key": "billing-refund__t1",
        "provider": "vapi",
        "listen_url": SECRET_LISTEN_URL,
        "expires_at": None,
    }

    record_ts = _build_monitor_event(
        {
            "scenario_key": "billing-refund__t1",
            "provider": "vapi",
            "listen_url": "ws://listen.local:8080/live",
            "expires_at": "2026-12-04T12:30:00.000Z",
        }
    )
    assert record_ts["payload"]["expires_at"] == "2026-12-04T12:30:00.000Z"


def test_call_monitor_payload_repr_never_exposes_listen_url() -> None:
    model = CallMonitorPayload(
        scenario_key="s1",
        provider=CallMonitorProvider.VAPI,
        listen_url=SECRET_LISTEN_URL,
        expires_at=None,
    )
    assert SECRET_LISTEN_URL not in repr(model)
    assert "cap_topsecret_xyz" not in repr(model)


@pytest.mark.parametrize(
    "payload",
    [
        {"scenario_key": "", "provider": "vapi", "listen_url": SECRET_LISTEN_URL, "expires_at": None},
        {"scenario_key": "  ", "provider": "vapi", "listen_url": SECRET_LISTEN_URL, "expires_at": None},
        {"scenario_key": "k" * 256, "provider": "vapi", "listen_url": SECRET_LISTEN_URL, "expires_at": None},
        {"scenario_key": "s1", "provider": "retell", "listen_url": SECRET_LISTEN_URL, "expires_at": None},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": "https://not-ws.example/secret_abc", "expires_at": None},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": "wss://", "expires_at": None},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": "wss://example.com/" + "a" * 2048, "expires_at": None},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": "wss://example.com/a b", "expires_at": None},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": SECRET_LISTEN_URL},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": SECRET_LISTEN_URL, "expires_at": "not-a-date"},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": SECRET_LISTEN_URL, "expires_at": "2026-12-04"},
        {"scenario_key": "s1", "provider": "vapi", "listen_url": SECRET_LISTEN_URL, "expires_at": "2026-12-04T12:00:00"},
        {
            "scenario_key": "s1",
            "provider": "vapi",
            "listen_url": SECRET_LISTEN_URL,
            "expires_at": None,
            "extra": "nope",
        },
    ],
)
def test_call_monitor_payload_rejects_invalid_shapes_without_leaking_url(payload: dict) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _build_monitor_event(payload)
    error_text = str(exc_info.value)
    assert SECRET_LISTEN_URL not in error_text
    assert "cap_topsecret_xyz" not in error_text
    assert "secret_abc" not in error_text


# --------------------------------------------------------------------------- #
# 2. VapiWebSocketConnector requests monitorPlan.listenEnabled and extracts listenUrl
# --------------------------------------------------------------------------- #


class _VapiResponse:
    def __init__(self, body: dict) -> None:
        self.status = 201
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self):
        return self._body


class _VapiWS:
    closed = False

    async def close(self) -> None:
        self.closed = True


class _VapiSession:
    closed = False

    def __init__(self, response_body: dict) -> None:
        self._response_body = response_body
        self.request: dict[str, object] = {}

    def post(self, url, *, headers, json):
        self.request = {"url": url, "headers": headers, "json": json}
        return _VapiResponse(self._response_body)

    async def ws_connect(self, url):
        self.request["websocket_url"] = url
        return _VapiWS()

    async def close(self) -> None:
        self.closed = True


def test_vapi_connector_requests_listen_enabled_and_extracts_listen_url_without_logging(
    monkeypatch, caplog
) -> None:
    session = _VapiSession(
        {
            "id": "vapi_call_1",
            "transport": {"websocketCallUrl": "wss://vapi.example/ws/call-1"},
            "monitor": {
                "listenUrl": SECRET_LISTEN_URL,
                "controlUrl": "https://vapi.example/control/call-1",
            },
        }
    )
    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: session)
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="vapi-key",
            assistant_id="asst_1",
            api_url="https://api.vapi.ai/call",
        )
    )

    async def _noop_monitor(_provider: str, _url: str, _expires: str | None) -> None:
        return None

    token = CALL_MONITOR.set(_noop_monitor)
    try:
        with caplog.at_level(logging.DEBUG):
            asyncio.run(connector.connect())
            assert connector.call_id == "vapi_call_1"
            assert connector.listen_url == SECRET_LISTEN_URL
            asyncio.run(connector.disconnect())
    finally:
        CALL_MONITOR.reset(token)

    assert session.request["json"]["assistantOverrides"] == {
        "monitorPlan": {"listenEnabled": True},
    }
    assert connector.listen_url is None
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text


@pytest.mark.parametrize(
    "monitor_block",
    [
        None,
        {},
        {"listenUrl": ""},
        {"listenUrl": "https://not-websocket.example/listen"},
        {"listenUrl": "wss://"},
    ],
)
def test_vapi_connector_omits_absent_or_invalid_listen_url(monkeypatch, monitor_block) -> None:
    body = {
        "id": "vapi_call_2",
        "transport": {"websocketCallUrl": "wss://vapi.example/ws/call-2"},
    }
    if monitor_block is not None:
        body["monitor"] = monitor_block
    session = _VapiSession(body)
    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: session)
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="vapi-key",
            assistant_id="asst_1",
            api_url="https://api.vapi.ai/call",
        )
    )

    asyncio.run(connector.connect())
    assert connector.call_id == "vapi_call_2"
    assert connector.listen_url is None
    asyncio.run(connector.disconnect())


# --------------------------------------------------------------------------- #
# 3. LiveKitEngine emits call_monitor right after call_connected (Vapi only)
# --------------------------------------------------------------------------- #


def _install_bridge_engine(
    monkeypatch,
    *,
    bridge_call_id: str,
    bridge_listen_url: str | None,
):
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    monkeypatch.setenv("VAPI_API_KEY", "vapi-key")
    monkeypatch.setenv("RETELL_API_KEY", "retell-key")
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")

    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO

    class _FakeBridge:
        def __init__(self, *, room_name: str, identity: str, connector, **_kwargs) -> None:
            self._identity = identity
            self.call_id = bridge_call_id
            self.listen_url = bridge_listen_url

        async def connect(self) -> None:
            room.remote_participants[self._identity] = SimpleNamespace(
                identity=self._identity,
                sid="participant-bridge",
                attributes={},
                track_publications={
                    "track-bridge": SimpleNamespace(sid="track-bridge", kind=audio_kind)
                },
            )

        async def run(self) -> None:
            await asyncio.sleep(0)

        async def close(self) -> None:
            pass

    class _FakeRoom:
        def __init__(self) -> None:
            self.remote_participants: dict = {}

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

    class _FakeApi:
        def __init__(self) -> None:
            self.room = SimpleNamespace(
                create_room=lambda _r: asyncio.sleep(0),
                delete_room=lambda _r: asyncio.sleep(0),
            )
            self.agent_dispatch = SimpleNamespace(create_dispatch=lambda _r: asyncio.sleep(0))
            self.sip = SimpleNamespace()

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

    monkeypatch.setattr(livekit, "LiveKitAudioBridge", _FakeBridge)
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
    return engine, scenario


def test_engine_emits_call_monitor_immediately_after_call_connected_for_vapi(
    monkeypatch, caplog
) -> None:
    engine, scenario = _install_bridge_engine(
        monkeypatch,
        bridge_call_id="vapi-call-77",
        bridge_listen_url=SECRET_LISTEN_URL,
    )
    events: list[tuple] = []

    async def on_connected(provider_call_id: str) -> None:
        events.append(("call_connected", provider_call_id))

    async def on_monitor(provider: str, listen_url: str, expires_at: str | None) -> None:
        events.append(("call_monitor", provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="vapi-target",
        url="wss://livekit.example.com",
        room_name="vapi-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        target={"provider": "vapi", "assistant_id": "asst_1"},
        transport={"kind": "vapi_websocket"},
    )

    async def run() -> object:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR.set(on_monitor)
        try:
            return await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_vapi_mon",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR.reset(t2)

    with caplog.at_level(logging.DEBUG):
        report = asyncio.run(run())

    assert events == [
        ("call_connected", "vapi-call-77"),
        ("call_monitor", "vapi", SECRET_LISTEN_URL, None),
    ]
    # Listen URL must never be written into logs or the serialized SimulationReport.
    assert SECRET_LISTEN_URL not in caplog.text
    assert SECRET_LISTEN_URL not in report.model_dump_json()


def test_engine_omits_call_monitor_when_vapi_listen_url_absent(monkeypatch) -> None:
    engine, scenario = _install_bridge_engine(
        monkeypatch,
        bridge_call_id="vapi-call-no-mon",
        bridge_listen_url=None,
    )
    events: list[tuple] = []

    async def on_connected(provider_call_id: str) -> None:
        events.append(("call_connected", provider_call_id))

    async def on_monitor(provider: str, listen_url: str, expires_at: str | None) -> None:
        events.append(("call_monitor", provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="vapi-target",
        url="wss://livekit.example.com",
        room_name="vapi-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        target={"provider": "vapi", "assistant_id": "asst_1"},
        transport={"kind": "vapi_websocket"},
    )

    async def run() -> None:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR.set(on_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_vapi_no_mon",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR.reset(t2)

    asyncio.run(run())
    assert events == [("call_connected", "vapi-call-no-mon")]


def test_engine_never_emits_call_monitor_for_retell(monkeypatch) -> None:
    engine, scenario = _install_bridge_engine(
        monkeypatch,
        bridge_call_id="retell-call-1",
        bridge_listen_url=SECRET_LISTEN_URL,
    )
    events: list[tuple] = []

    async def on_connected(provider_call_id: str) -> None:
        events.append(("call_connected", provider_call_id))

    async def on_monitor(provider: str, listen_url: str, expires_at: str | None) -> None:
        events.append(("call_monitor", provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="retell-target",
        url="wss://livekit.example.com",
        room_name="retell-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        target={"provider": "retell", "agent_id": "agent_1"},
        transport={"kind": "retell_webcall"},
    )

    async def run() -> None:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR.set(on_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_retell_no_mon",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR.reset(t2)

    asyncio.run(run())
    assert events == [("call_connected", "retell-call-1")]


def test_engine_failing_monitor_callback_never_fails_call_or_logs_url(caplog) -> None:
    async def broken(provider: str, listen_url: str, expires_at: str | None) -> None:
        raise RuntimeError(f"boom for {listen_url}")

    async def run() -> None:
        token = CALL_MONITOR.set(broken)
        try:
            await _announce_call_monitor("vapi", SECRET_LISTEN_URL, None)
        finally:
            CALL_MONITOR.reset(token)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert "voice call monitor callback failed: RuntimeError" in caplog.text
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text


# --------------------------------------------------------------------------- #
# 4. Worker <-> parent channel and _call_connected_server
# --------------------------------------------------------------------------- #


def test_worker_sends_call_connected_then_call_monitor_over_shared_channel(
    tmp_path: Path, monkeypatch
) -> None:
    import fi.simulate.runtime as runtime_module

    worker_end, harness_end = socket.socketpair()
    requests: list[dict] = []

    def harness() -> None:
        for _ in range(2):
            requests.append(receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES))
            send_message(harness_end, encode_message({}))

    async def place_call(spec, stop_when=None):
        task = _announce_in_background(
            "vapi-call-88",
            monitor_provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        await _settle_announcement(task, 2.0)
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
    listener.join(2)

    assert requests == [
        {"op": "call_connected", "provider_call_id": "vapi-call-88"},
        {
            "op": "call_monitor",
            "provider": "vapi",
            "listen_url": SECRET_LISTEN_URL,
            "expires_at": None,
        },
    ]


def test_call_monitor_server_forwards_and_never_logs_url_on_failure(caplog) -> None:
    received: list[tuple] = []

    async def on_monitor(
        scenario_key: str, provider: str, listen_url: str, expires_at: str | None
    ) -> None:
        received.append((scenario_key, provider, listen_url, expires_at))

    async def run_ok() -> dict:
        serve = _call_connected_server(
            None,
            "s1",
            asyncio.get_running_loop(),
            call_monitor=on_monitor,
        )
        assert serve is not None
        return await asyncio.to_thread(
            serve,
            {
                "op": "call_monitor",
                "provider": "vapi",
                "listen_url": SECRET_LISTEN_URL,
                "expires_at": None,
            },
        )

    assert asyncio.run(run_ok()) == {}
    assert received == [("s1", "vapi", SECRET_LISTEN_URL, None)]

    async def failing_monitor(
        scenario_key: str, provider: str, listen_url: str, expires_at: str | None
    ) -> None:
        raise RuntimeError(f"platform rejected {listen_url}")

    async def run_fail() -> dict:
        serve = _call_connected_server(
            None,
            "s1",
            asyncio.get_running_loop(),
            call_monitor=failing_monitor,
        )
        assert serve is not None
        return await asyncio.to_thread(
            serve,
            {
                "op": "call_monitor",
                "provider": "vapi",
                "listen_url": SECRET_LISTEN_URL,
                "expires_at": None,
            },
        )

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(run_fail()) == {}

    assert "call_monitor_not_sent scenario=s1: RuntimeError" in caplog.text
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text


def test_call_monitor_announcer_sends_single_message() -> None:
    worker_end, harness_end = socket.socketpair()
    announce = _call_monitor_announcer(worker_end.detach())

    async def exchange() -> dict:
        def read_and_reply() -> dict:
            request = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
            send_message(harness_end, encode_message({}))
            return request

        reader = asyncio.create_task(asyncio.to_thread(read_and_reply))
        await announce("vapi", SECRET_LISTEN_URL, None)
        return await reader

    try:
        assert asyncio.run(exchange()) == {
            "op": "call_monitor",
            "provider": "vapi",
            "listen_url": SECRET_LISTEN_URL,
            "expires_at": None,
        }
    finally:
        harness_end.close()


# --------------------------------------------------------------------------- #
# 5. OutboundAdapter + EventsClient: immediate flush, spool scrub, rejection safety
# --------------------------------------------------------------------------- #


class _RecordingTransport:
    def __init__(self, *, reject_call_monitor: bool = False, echo_url_in_rejection: bool = False) -> None:
        self.reject_call_monitor = reject_call_monitor
        self.echo_url_in_rejection = echo_url_in_rejection
        self.event_batches: list[list[dict]] = []
        self.artifact_uploads: list[tuple[str, bytes]] = []

    def request(self, method: str, url: str, *, headers: dict, data: bytes | None = None, **_kwargs):
        if method == "POST" and url.endswith("/events/"):
            parsed = json.loads((data or b"{}").decode("utf-8"))
            events = parsed.get("events", [])
            self.event_batches.append(events)
            rejected = []
            max_seq = 0
            for event in events:
                seq = event["sequence"]
                max_seq = max(max_seq, seq)
                if self.reject_call_monitor and event["type"] == "call_monitor":
                    msg = (
                        f"unknown event type for {event['payload']['listen_url']}"
                        if self.echo_url_in_rejection
                        else "unknown event type: call_monitor"
                    )
                    rejected.append(
                        {
                            "event_id": event["event_id"],
                            "sequence": seq,
                            "code": "event_type_unknown",
                            "message": msg,
                        }
                    )
            return TransportResponse(
                status_code=200,
                headers={},
                body={"acked_through_sequence": max_seq, "rejected": rejected},
            )
        if method == "PUT" and "/artifacts/" in url:
            self.artifact_uploads.append((headers.get("X-Artifact-Kind", ""), data or b""))
            return TransportResponse(status_code=201, headers={}, body={})
        return TransportResponse(status_code=200, headers={}, body={})


def _make_adapter(tmp_path: Path, transport: _RecordingTransport) -> tuple[he.OutboundAdapter, OutboundSpool]:
    from fi.alk.harness.outbound import ArtifactsClient, ChannelState, ResultsClient

    capabilities = _capabilities()
    channel_state = ChannelState()
    spool = OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    events_client = EventsClient(capabilities, spool, transport=transport, channel_state=channel_state)
    results_client = ResultsClient(capabilities, transport=transport, channel_state=channel_state)
    artifacts_client = ArtifactsClient(capabilities, transport=transport, channel_state=channel_state)
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
    )
    return adapter, spool


def test_outbound_adapter_call_monitor_flushes_immediately_and_scrubs_spool(
    tmp_path: Path, caplog
) -> None:
    transport = _RecordingTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-call-1")
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert len(transport.event_batches) == 2
    assert [e["type"] for e in transport.event_batches[0]] == ["call_connected"]
    assert [e["type"] for e in transport.event_batches[1]] == ["call_monitor"]
    assert transport.event_batches[1][0]["payload"] == {
        "scenario_key": "s1",
        "provider": "vapi",
        "listen_url": SECRET_LISTEN_URL,
        "expires_at": None,
    }
    # After delivery, the spool on disk must not retain the capability listen_url.
    spool_file = tmp_path / "spool" / "events.spool.jsonl"
    assert SECRET_LISTEN_URL not in spool_file.read_text(encoding="utf-8")
    assert SECRET_LISTEN_URL not in caplog.text
    spool.close()


def test_rejected_call_monitor_is_best_effort_and_never_leaks_url_to_logs_or_artifacts(
    tmp_path: Path, caplog
) -> None:
    transport = _RecordingTransport(reject_call_monitor=True, echo_url_in_rejection=True)
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-call-1")
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        await adapter.aflush_events()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    # Rejection did not raise; the error log event was emitted and redacted.
    emitted_types = [e["type"] for batch in transport.event_batches for e in batch]
    assert emitted_types == ["call_connected", "call_monitor", "log"]

    log_events = [
        e for batch in transport.event_batches for e in batch if e["type"] == "log"
    ]
    assert len(log_events) == 1
    assert "event_type_unknown" in log_events[0]["payload"]["message"]
    assert SECRET_LISTEN_URL not in log_events[0]["payload"]["message"]
    assert "cap_topsecret_xyz" not in log_events[0]["payload"]["message"]

    # Best-effort event_type_unknown skips LOG artifact upload and suppresses further call_monitor emission.
    assert transport.artifact_uploads == []
    assert OutboundEventType.CALL_MONITOR.value in adapter._suppressed_v14_event_types

    # No file anywhere under tmp_path (spool or local artifact cache) may contain listen_url.
    for file_path in tmp_path.rglob("*"):
        if file_path.is_file():
            raw = file_path.read_bytes()
            assert SECRET_LISTEN_URL.encode("utf-8") not in raw, f"leaked in {file_path}"
            assert b"cap_topsecret_xyz" not in raw, f"leaked in {file_path}"

    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text
    spool.close()


def test_call_monitor_flushes_immediately_behind_over_100_event_backlog(
    tmp_path: Path, caplog
) -> None:
    transport = _RecordingTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        for index in range(105):
            await adapter.log(level="info", message=f"backlog-{index}")
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    emitted_types = [event["type"] for batch in transport.event_batches for event in batch]
    assert len(transport.event_batches) == 2
    assert emitted_types[-1] == "call_monitor"
    assert spool.pending_since_watermark() == []
    spool_file = tmp_path / "spool" / "events.spool.jsonl"
    assert SECRET_LISTEN_URL not in spool_file.read_text(encoding="utf-8")
    assert SECRET_LISTEN_URL not in caplog.text
    spool.close()


def test_http_422_batch_rejection_of_call_monitor_never_strands_terminal_or_leaks_url(
    tmp_path: Path, caplog
) -> None:
    class _Legacy422Transport:
        def __init__(self) -> None:
            self.event_batches: list[list[dict]] = []
            self.artifact_uploads: list[tuple[str, bytes]] = []

        def request(self, method: str, url: str, *, headers: dict, data: bytes | None = None, **_kwargs):
            if method == "POST" and url.endswith("/events/"):
                parsed = json.loads((data or b"{}").decode("utf-8"))
                events = parsed.get("events", [])
                self.event_batches.append(events)
                if any(event["type"] == "call_monitor" for event in events):
                    return TransportResponse(
                        status_code=422,
                        headers={},
                        body={
                            "error": "event_type_unknown",
                            "message": f"unsupported call_monitor for {SECRET_LISTEN_URL}",
                            "retryable": False,
                        },
                    )
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": max_seq, "rejected": []},
                )
            if method == "PUT" and "/artifacts/" in url:
                self.artifact_uploads.append((headers.get("X-Artifact-Kind", ""), data or b""))
                return TransportResponse(status_code=201, headers={}, body={})
            return TransportResponse(status_code=200, headers={}, body={})

    transport = _Legacy422Transport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-call-1")
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.aflush_events()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert not adapter.terminal_undelivered
    assert spool.pending_since_watermark() == []
    delivered_types = [
        event["type"]
        for batch in transport.event_batches
        if not any(item["type"] == "call_monitor" for item in batch)
        for event in batch
    ]
    assert "call_connected" in delivered_types
    assert "terminal" in delivered_types
    assert transport.artifact_uploads == []
    assert OutboundEventType.CALL_MONITOR.value in adapter._suppressed_v14_event_types
    for file_path in tmp_path.rglob("*"):
        if file_path.is_file():
            raw = file_path.read_bytes()
            assert SECRET_LISTEN_URL.encode("utf-8") not in raw, f"leaked in {file_path}"
            assert b"cap_topsecret_xyz" not in raw, f"leaked in {file_path}"
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text
    spool.close()


def test_http_422_mixed_batch_drops_call_monitor_and_delivers_remaining_events(
    tmp_path: Path,
) -> None:
    class _Mixed422Transport:
        def __init__(self) -> None:
            self.batches: list[list[dict]] = []

        def request(self, method: str, url: str, *, headers: dict, data: bytes | None = None, **_kwargs):
            parsed = json.loads((data or b"{}").decode("utf-8"))
            events = parsed.get("events", [])
            self.batches.append(events)
            if any(event["type"] == "call_monitor" for event in events):
                return TransportResponse(
                    status_code=422,
                    headers={},
                    body={"error": "event_type_unknown", "message": "unsupported", "retryable": False},
                )
            max_seq = max(event["sequence"] for event in events)
            return TransportResponse(
                status_code=200,
                headers={},
                body={"acked_through_sequence": max_seq, "rejected": []},
            )

    transport = _Mixed422Transport()
    capabilities = _capabilities()
    spool = OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    builder = capabilities.event_builder()
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    spool.append(
        builder(
            event_id="e1",
            emitted_at=now,
            stage=HarnessStage.RUNNING,
            type=OutboundEventType.CALL_CONNECTED,
            payload={"scenario_key": "s1", "provider_call_id": "vapi-call-1"},
        )
    )
    spool.append(
        builder(
            event_id="e2",
            emitted_at=now,
            stage=HarnessStage.RUNNING,
            type=OutboundEventType.CALL_MONITOR,
            payload={
                "scenario_key": "s1",
                "provider": "vapi",
                "listen_url": SECRET_LISTEN_URL,
                "expires_at": None,
            },
        )
    )
    client = EventsClient(capabilities, spool, transport=transport)
    result = client.flush()
    assert result.error is None
    assert result.delivered_count == 1
    assert result.acked_through_sequence == 2
    assert spool.watermark() == 2
    assert spool.pending_since_watermark() == []
    assert [e["type"] for e in transport.batches[0]] == ["call_connected", "call_monitor"]
    assert [e["type"] for e in transport.batches[1]] == ["call_connected"]
    spool_text = (tmp_path / "spool" / "events.spool.jsonl").read_text(encoding="utf-8")
    assert SECRET_LISTEN_URL not in spool_text
    spool.close()


# --------------------------------------------------------------------------- #
# 6. Round 2 hardening: strictly in-memory monitor URL, malformed URLs, originator
# --------------------------------------------------------------------------- #


def _assert_secret_absent_from_disk(root_dir: Path, *secrets: str) -> None:
    for file_path in root_dir.rglob("*"):
        if not file_path.is_file():
            continue
        raw = file_path.read_bytes()
        for secret in secrets:
            assert secret.encode("utf-8") not in raw, f"secret leaked in {file_path}"


def test_call_monitor_never_touches_disk_before_during_or_after_ack(
    tmp_path: Path, caplog
) -> None:
    inspected_during_request: list[bool] = []

    class _InspectingTransport(_RecordingTransport):
        def request(self, method: str, url: str, *, headers: dict, data: bytes | None = None, **_kwargs):
            if method == "POST" and url.endswith("/events/"):
                # Inspect disk BEFORE the platform acknowledges the batch.
                _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")
                inspected_during_request.append(True)
            return super().request(method, url, headers=headers, data=data, **_kwargs)

    transport = _InspectingTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        # Emit call_connected (durable) and call_monitor (strictly in-memory) BEFORE flushing.
        await adapter._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=OutboundEventType.CALL_CONNECTED,
            payload={"scenario_key": "s1", "provider_call_id": "vapi-call-inmem"},
        )
        await adapter._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=OutboundEventType.CALL_MONITOR,
            payload={
                "scenario_key": "s1",
                "provider": "vapi",
                "listen_url": SECRET_LISTEN_URL,
                "expires_at": None,
            },
        )
        # Durable event is on disk; capability URL is NOT on disk before flush/ack.
        spool_file = tmp_path / "spool" / "events.spool.jsonl"
        assert "vapi-call-inmem" in spool_file.read_text(encoding="utf-8")
        _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")

        await adapter.aflush_events()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert inspected_during_request == [True]
    emitted = [
        (event["sequence"], event["type"])
        for batch in transport.event_batches
        for event in batch
    ]
    assert emitted == [(1, "call_connected"), (2, "call_monitor")]
    assert spool.pending_since_watermark() == []
    _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text
    spool.close()


def test_call_monitor_never_touches_disk_after_exhausted_network_failure(
    tmp_path: Path, caplog
) -> None:
    from fi.alk.harness.outbound import (
        ArtifactsClient,
        ChannelState,
        ResultsClient,
        RetryPolicy,
        TransportError,
    )

    class _FlakyTransport:
        def __init__(self) -> None:
            self.fail_events = True
            self.delivered_batches: list[list[dict]] = []

        def request(self, method: str, url: str, *, headers: dict, data: bytes | None = None, **_kwargs):
            if method == "POST" and url.endswith("/events/"):
                if self.fail_events:
                    raise TransportError("connection reset")
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                self.delivered_batches.append(events)
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": max_seq, "rejected": []},
                )
            return TransportResponse(status_code=200, headers={}, body={})

    transport = _FlakyTransport()
    capabilities = _capabilities()
    channel_state = ChannelState()
    spool = OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    retry = RetryPolicy(initial_backoff_seconds=0.0, max_backoff_seconds=0.0, max_attempts=2)
    events_client = EventsClient(
        capabilities,
        spool,
        transport=transport,
        retry_policy=retry,
        sleep=lambda _s: None,
        channel_state=channel_state,
    )
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=ResultsClient(capabilities, transport=transport, channel_state=channel_state),
        artifacts_client=ArtifactsClient(capabilities, transport=transport, channel_state=channel_state),
        channel_state=channel_state,
    )

    async def run() -> None:
        transport.fail_events = False
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-net-1")
        # Network fails during call_monitor delivery and retries exhaust.
        transport.fail_events = True
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")
        # Network recovers before terminal: contiguous sequence delivery succeeds.
        transport.fail_events = False
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.aflush_events()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert not adapter.terminal_undelivered
    assert spool.pending_since_watermark() == []
    delivered = [
        (event["sequence"], event["type"])
        for batch in transport.delivered_batches
        for event in batch
    ]
    assert delivered == [(1, "call_connected"), (2, "call_monitor"), (3, "terminal")]
    _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text
    spool.close()


def test_call_monitor_never_touches_disk_and_clears_memory_on_fence(
    tmp_path: Path, caplog
) -> None:
    class _FencingTransport:
        def __init__(self) -> None:
            self.fence_now = False

        def request(self, method: str, url: str, *, headers: dict, data: bytes | None = None, **_kwargs):
            if method == "POST" and url.endswith("/events/"):
                if self.fence_now:
                    return TransportResponse(
                        status_code=403,
                        headers={},
                        body={"error": "attempt_fenced", "message": "superseded", "retryable": False},
                    )
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": max_seq, "rejected": []},
                )
            return TransportResponse(status_code=200, headers={}, body={})

    transport = _FencingTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-fence-1")
        transport.fence_now = True
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert adapter.is_fenced is True
    assert spool._ephemeral_records == {}
    remaining_records = [record.decode() for record in spool.pending_since_watermark()]
    assert [record["type"] for record in remaining_records] == ["heartbeat"]
    assert remaining_records[0]["payload"] == {"active": [], "queued": 0}
    _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")
    assert SECRET_LISTEN_URL not in caplog.text
    assert "cap_topsecret_xyz" not in caplog.text
    spool.close()


@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://[broken_secret/listen",
        "wss://vapi.example:badport_secret/listen",
    ],
)
def test_call_monitor_payload_rejects_malformed_url_parser_errors_without_leaking(
    bad_url: str,
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _build_monitor_event(
            {
                "scenario_key": "s1",
                "provider": "vapi",
                "listen_url": bad_url,
                "expires_at": None,
            }
        )
    error_text = str(exc_info.value)
    assert bad_url not in error_text
    assert "broken_secret" not in error_text
    assert "badport_secret" not in error_text


@pytest.mark.parametrize(
    "bad_url",
    [
        "wss://[broken_bridge_secret/listen",
        "wss://vapi.example:badport_bridge_secret/listen",
    ],
)
def test_vapi_bridge_malformed_monitor_url_still_connects_and_emits_call_connected(
    monkeypatch, caplog, bad_url: str
) -> None:
    session = _VapiSession(
        {
            "id": "vapi_bad_mon_1",
            "transport": {"websocketCallUrl": "wss://vapi.example/ws/bad-mon"},
            "monitor": {"listenUrl": bad_url},
        }
    )
    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: session)
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="vapi-key",
            assistant_id="asst_1",
            api_url="https://api.vapi.ai/call",
        )
    )

    with caplog.at_level(logging.DEBUG):
        asyncio.run(connector.connect())
        assert connector.call_id == "vapi_bad_mon_1"
        assert connector.listen_url is None
        asyncio.run(connector.disconnect())

    engine, scenario = _install_bridge_engine(
        monkeypatch,
        bridge_call_id="vapi_bad_mon_1",
        bridge_listen_url=connector.listen_url,
    )
    events: list[tuple] = []

    async def on_connected(provider_call_id: str) -> None:
        events.append(("call_connected", provider_call_id))

    async def on_monitor(provider: str, listen_url: str, expires_at: str | None) -> None:
        events.append(("call_monitor", provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="vapi-target",
        url="wss://livekit.example.com",
        room_name="vapi-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        target={"provider": "vapi", "assistant_id": "asst_1"},
        transport={"kind": "vapi_websocket"},
    )

    async def run_engine() -> None:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR.set(on_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_vapi_bad_mon",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR.reset(t2)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run_engine())

    assert events == [("call_connected", "vapi_bad_mon_1")]
    assert bad_url not in caplog.text
    assert "broken_bridge_secret" not in caplog.text
    assert "badport_bridge_secret" not in caplog.text


def _install_originator_engine(monkeypatch, *, originator):
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")

    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO

    class _FakeRoom:
        def __init__(self) -> None:
            self.remote_participants = {
                "sip-in": SimpleNamespace(
                    identity="sip-in-caller",
                    sid="participant-sip-in",
                    attributes={"sip.callStatus": "active"},
                    track_publications={
                        "track-sip-in": SimpleNamespace(sid="track-sip-in", kind=audio_kind)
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

    room_names: list[str] = []

    class _FakeRoomApi:
        async def create_room(self, request):
            room_names.append(request.name)

        async def delete_room(self, _request):
            pass

    class _FakeSipApi:
        async def list_sip_dispatch_rule(self, _request):
            expected_room = room_names[-1] if room_names else ""
            item = SimpleNamespace(
                name="inbound-rule",
                sip_dispatch_rule_id="SD_in",
                trunk_ids=["ST_in"],
                rule=SimpleNamespace(
                    dispatch_rule_direct=SimpleNamespace(room_name=expected_room)
                ),
            )
            return SimpleNamespace(items=[item])

        async def delete_sip_dispatch_rule(self, _request):
            pass

    class _FakeApi:
        def __init__(self) -> None:
            self.room = _FakeRoomApi()
            self.agent_dispatch = SimpleNamespace(create_dispatch=lambda _r: asyncio.sleep(0))
            self.sip = _FakeSipApi()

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

    monkeypatch.setattr(livekit.rtc, "Room", lambda: _FakeRoom())
    monkeypatch.setattr(livekit.api, "LiveKitAPI", lambda *_args: _FakeApi())
    monkeypatch.setattr(livekit, "AccessToken", _FakeToken)
    async def _fake_evidence(**_kwargs):
        return None, []

    async def _fake_dispatch(*_args, **_kwargs):
        return "SD_reused", False

    monkeypatch.setattr(livekit, "_ensure_sip_inbound_dispatch", _fake_dispatch)
    monkeypatch.setattr(livekit, "build_call_originator", lambda _transport: originator)
    monkeypatch.setattr(livekit, "_collect_provider_evidence", _fake_evidence)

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
    return engine, scenario


def test_vapi_originator_requests_listen_enabled_and_engine_emits_call_monitor(
    monkeypatch, caplog
) -> None:
    import httpx

    from fi.simulate.endpoints.vapi import VapiCallOriginator

    captured_post: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/assistant/asst_1":
            return httpx.Response(200, json={"monitorPlan": {"controlAuthenticationEnabled": False}})
        if request.url.path == "/phone-number/phone_1":
            return httpx.Response(200, json={})
        if request.method == "POST" and request.url.path == "/call":
            captured_post["body"] = json.loads(request.content)
            return httpx.Response(
                201,
                json={
                    "id": "vapi_orig_77",
                    "status": "queued",
                    "monitor": {"listenUrl": SECRET_LISTEN_URL},
                },
            )
        if request.method == "GET" and request.url.path == "/call/vapi_orig_77":
            return httpx.Response(
                200,
                json={
                    "id": "vapi_orig_77",
                    "status": "ended",
                    "name": originator._call_marker,
                    "assistantId": "asst_1",
                    "phoneNumberId": "phone_1",
                    "customer": {"number": "+12065550100"},
                },
            )
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(base_url="https://api.vapi.ai", transport=httpx.MockTransport(handler))
    originator = VapiCallOriginator(
        api_key="vapi-key",
        assistant_id="asst_1",
        phone_number_id="phone_1",
        destination="+12065550100",
        client=client,
    )
    originator._POLL_INTERVAL_SECONDS = 0

    engine, scenario = _install_originator_engine(monkeypatch, originator=originator)
    events: list[tuple] = []

    async def on_connected(provider_call_id: str) -> None:
        events.append(("call_connected", provider_call_id))

    async def on_monitor(provider: str, listen_url: str, expires_at: str | None) -> None:
        events.append(("call_monitor", provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="vapi-originated-target",
        url="wss://livekit.example.com",
        room_name="vapi-orig-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        transport={
            "kind": "sip_inbound",
            "sip_trunk_id": "ST_in",
            "dispatch_rule_name": "inbound-rule",
            "inbound_call_originator": "vapi",
        },
        provider_evidence={
            "provider": "vapi",
            "call_id_source": "originator_response",
        },
    )

    async def run() -> object:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR.set(on_monitor)
        try:
            return await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_vapi_orig",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR.reset(t2)
            await client.aclose()

    with caplog.at_level(logging.DEBUG):
        report = asyncio.run(run())

    assert captured_post["body"]["assistantOverrides"]["monitorPlan"] == {
        "listenEnabled": True,
        "controlEnabled": True,
        "controlAuthenticationEnabled": False,
    }
    assert events == [
        ("call_connected", "vapi_orig_77"),
        ("call_monitor", "vapi", SECRET_LISTEN_URL, None),
    ]
    assert SECRET_LISTEN_URL not in caplog.text
    assert SECRET_LISTEN_URL not in report.model_dump_json()


def test_vapi_originator_malformed_bracketed_monitor_url_still_connects_and_emits_call_connected(
    monkeypatch, caplog
) -> None:
    import httpx
    from fi.simulate.endpoints.vapi import VapiCallOriginator

    bad_url = "wss://[broken_originator_secret/listen"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/assistant/asst_1":
            return httpx.Response(200, json={"monitorPlan": {"controlAuthenticationEnabled": False}})
        if request.url.path == "/phone-number/phone_1":
            return httpx.Response(200, json={})
        if request.method == "POST" and request.url.path == "/call":
            return httpx.Response(
                201,
                json={
                    "id": "vapi_orig_bad_1",
                    "status": "queued",
                    "monitor": {"listenUrl": bad_url},
                },
            )
        if request.method == "GET" and request.url.path == "/call/vapi_orig_bad_1":
            return httpx.Response(
                200,
                json={
                    "id": "vapi_orig_bad_1",
                    "status": "ended",
                    "name": originator._call_marker,
                    "assistantId": "asst_1",
                    "phoneNumberId": "phone_1",
                    "customer": {"number": "+12065550100"},
                },
            )
        return httpx.Response(200, json={})

    client = httpx.AsyncClient(base_url="https://api.vapi.ai", transport=httpx.MockTransport(handler))
    originator = VapiCallOriginator(
        api_key="vapi-key",
        assistant_id="asst_1",
        phone_number_id="phone_1",
        destination="+12065550100",
        client=client,
    )
    originator._POLL_INTERVAL_SECONDS = 0

    engine, scenario = _install_originator_engine(monkeypatch, originator=originator)
    events: list[tuple] = []

    async def on_connected(provider_call_id: str) -> None:
        events.append(("call_connected", provider_call_id))

    async def on_monitor(provider: str, listen_url: str, expires_at: str | None) -> None:
        events.append(("call_monitor", provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="vapi-originated-target",
        url="wss://livekit.example.com",
        room_name="vapi-orig-bad-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        transport={
            "kind": "sip_inbound",
            "sip_trunk_id": "ST_in",
            "dispatch_rule_name": "inbound-rule",
            "inbound_call_originator": "vapi",
        },
        provider_evidence={
            "provider": "vapi",
            "call_id_source": "originator_response",
        },
    )

    async def run() -> None:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR.set(on_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_vapi_orig_bad",
                min_turn_messages=2,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR.reset(t2)
            await client.aclose()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert events == [("call_connected", "vapi_orig_bad_1")]
    assert bad_url not in caplog.text
    assert "broken_originator_secret" not in caplog.text


def test_cleared_unacked_call_monitor_with_150_subsequent_events_advances_watermark_and_finalizes(
    tmp_path: Path, caplog
) -> None:
    """BLOCKER regression: clearing an un-acked call_monitor on scenario_grading/receipt
    must never leave a sequence hole even with >100 subsequent events behind it."""
    from fi.alk.harness.outbound import (
        ArtifactsClient,
        ChannelState,
        ResultsClient,
        RetryPolicy,
    )

    class _StrictGapHoldingTransport:
        def __init__(self) -> None:
            self.fail_events = False
            self.received_by_seq: dict[int, dict] = {}
            self.watermark = 0

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict,
            data: bytes | None = None,
            **_kwargs,
        ):
            del headers
            if method == "POST" and url.endswith("/events/"):
                if self.fail_events:
                    return TransportResponse(
                        status_code=503,
                        headers={},
                        body={"error": "service_unavailable", "message": "busy", "retryable": True},
                    )
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                for event in events:
                    seq = event["sequence"]
                    self.received_by_seq.setdefault(seq, event)
                while (self.watermark + 1) in self.received_by_seq:
                    self.watermark += 1
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": self.watermark, "rejected": []},
                )
            return TransportResponse(status_code=200, headers={}, body={})

    transport = _StrictGapHoldingTransport()
    capabilities = _capabilities()
    channel_state = ChannelState()
    spool = OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    retry = RetryPolicy(initial_backoff_seconds=0.0, max_backoff_seconds=0.0, max_attempts=1)
    events_client = EventsClient(
        capabilities,
        spool,
        transport=transport,
        retry_policy=retry,
        sleep=lambda _s: None,
        channel_state=channel_state,
    )
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=ResultsClient(capabilities, transport=transport, channel_state=channel_state),
        artifacts_client=ArtifactsClient(capabilities, transport=transport, channel_state=channel_state),
        channel_state=channel_state,
    )

    async def run() -> None:
        await adapter.call_connected(scenario_key="s1", provider_call_id="vapi-gap-1")
        # Platform outage spans call_monitor emission and trial end.
        transport.fail_events = True
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        # Clearing on scenario_grading purges raw URL from memory while retaining seq 2 placeholder.
        await adapter.scenario_grading(scenario_key="s1")
        assert spool._ephemeral_records == {}

        # Emit 150 subsequent events (>100 max batch size!) plus terminal.
        for _ in range(150):
            await adapter._aemit_event(
                stage=HarnessStage.RUNNING,
                type_=OutboundEventType.HEARTBEAT,
                payload={"active": [], "queued": 0},
            )
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)

        # Platform recovers: drain must advance past seq 2 and deliver terminal (seq 154).
        transport.fail_events = False
        await adapter.drain(complete=True)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert not adapter.terminal_undelivered
    assert spool.pending_since_watermark() == []
    assert transport.watermark == 154
    assert sorted(transport.received_by_seq) == list(range(1, 155))
    assert transport.received_by_seq[2]["type"] == "heartbeat"
    assert transport.received_by_seq[2]["payload"] == {"active": [], "queued": 0}
    assert transport.received_by_seq[154]["type"] == "terminal"
    _assert_secret_absent_from_disk(tmp_path, SECRET_LISTEN_URL, "cap_topsecret_xyz")
    assert SECRET_LISTEN_URL not in caplog.text
    spool.close()


def test_offline_spool_replay_after_call_monitor_has_zero_secrets_and_zero_sequence_holes(
    tmp_path: Path,
) -> None:
    """MAJOR 1 regression: raw events.spool.jsonl stays 100% contiguous with valid digests
    and zero capability URLs/room names for Daytona offline delivery replay."""
    from fi.alk.harness.outbound import whole_object_digest

    transport = _RecordingTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=OutboundEventType.CALL_CONNECTED,
            payload={"scenario_key": "s1", "provider_call_id": "vapi-off-1"},
        )
        await adapter._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=OutboundEventType.CALL_MONITOR,
            payload={
                "scenario_key": "s1",
                "provider": "vapi",
                "listen_url": SECRET_LISTEN_URL,
                "expires_at": None,
            },
        )
        await adapter._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=OutboundEventType.CALL_MONITOR,
            payload={
                "scenario_key": "s1",
                "provider": "livekit",
                "room_name": "secret-lk-room-99",
                "livekit_url": "wss://secret.livekit.example",
                "expires_at": None,
            },
        )
        await adapter._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=OutboundEventType.SCENARIO_GRADING,
            payload={"scenario_key": "s1"},
        )
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)

    asyncio.run(run())

    spool_file = tmp_path / "spool" / "events.spool.jsonl"
    raw_text = spool_file.read_text(encoding="utf-8")
    assert SECRET_LISTEN_URL not in raw_text
    assert "cap_topsecret_xyz" not in raw_text
    assert "secret-lk-room-99" not in raw_text
    assert "secret.livekit.example" not in raw_text

    records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert [record["sequence"] for record in records] == [1, 2, 3, 4, 5]
    assert [record["type"] for record in records] == [
        "call_connected",
        "heartbeat",
        "heartbeat",
        "scenario_grading",
        "terminal",
    ]
    for record in records:
        assert record["digest"] == whole_object_digest(record["payload"])
    spool.close()


def test_vapi_connector_and_originator_omit_listen_enabled_when_call_monitor_unset(
    monkeypatch,
) -> None:
    """Minor 3 regression: local/CLI Vapi runs (CALL_MONITOR unset) do not inject
    monitorPlan.listenEnabled."""
    import httpx

    from fi.simulate.endpoints.vapi import VapiCallOriginator

    session = _VapiSession(
        {
            "id": "vapi_local_1",
            "transport": {"websocketCallUrl": "wss://vapi.example/ws/local-1"},
        }
    )
    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: session)
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="vapi-key",
            assistant_id="asst_local",
            api_url="https://api.vapi.ai/call",
        )
    )
    assert CALL_MONITOR.get() is None
    asyncio.run(connector.connect())
    asyncio.run(connector.disconnect())
    assert "assistantOverrides" not in session.request["json"]

    captured_post: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/assistant/"):
            return httpx.Response(200, json={"monitorPlan": {}})
        if request.url.path.startswith("/phone-number/"):
            return httpx.Response(200, json={})
        if request.method == "POST" and request.url.path == "/call":
            captured_post["body"] = json.loads(request.content)
            return httpx.Response(201, json={"id": "call_local_phone"})
        return httpx.Response(200, json={"id": "call_local_phone", "status": "ended"})

    async def run_originator() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.vapi.ai",
            transport=httpx.MockTransport(handler),
        ) as client:
            originator = VapiCallOriginator(
                api_key="vapi-key",
                assistant_id="asst_local",
                phone_number_id="pn_local",
                destination="+15551234567",
                client=client,
            )
            await originator.start()

    asyncio.run(run_originator())
    assert "listenEnabled" not in captured_post["body"]["assistantOverrides"]["monitorPlan"]


@pytest.mark.parametrize("conflict_code", ["event_id_conflict", "event_sequence_conflict"])
def test_cleared_placeholder_event_id_or_sequence_conflict_is_benign_without_error_log_or_artifact(
    tmp_path: Path, conflict_code: str
) -> None:
    """Minor 3 regression: if a live call_monitor was stored before its ack was lost and the
    cleared durable heartbeat placeholder at the same (sequence, event_id) later hits
    event_id_conflict or event_sequence_conflict, OutboundAdapter treats it as benign (no
    error log event, no LOG artifact upload) while advancing the watermark."""
    from fi.alk.harness.outbound import (
        ArtifactsClient,
        ChannelState,
        ResultsClient,
        RetryPolicy,
    )

    class _LostAckConflictTransport:
        def __init__(self) -> None:
            self.attempt = 0
            self.delivered_batches: list[list[dict]] = []
            self.artifact_uploads: list[tuple[str, bytes]] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict,
            data: bytes | None = None,
            **_kwargs,
        ):
            if method == "PUT" and "/artifacts/" in url:
                self.artifact_uploads.append(
                    (headers.get("X-Artifact-Kind", ""), bytes(data or b""))
                )
                return TransportResponse(201, {}, {})
            if method == "POST" and url.endswith("/events/"):
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                self.attempt += 1
                if self.attempt == 1:
                    # Simulate platform storing call_monitor (seq 1) then losing the HTTP response.
                    assert [e["type"] for e in events] == ["call_monitor"]
                    return TransportResponse(
                        503,
                        {"error": "service_unavailable", "message": "ack lost", "retryable": True},
                        {},
                    )
                self.delivered_batches.append(events)
                rejected = []
                for event in events:
                    if event["sequence"] == 1 and event["type"] == "heartbeat":
                        rejected.append(
                            {
                                "event_id": event["event_id"],
                                "sequence": event["sequence"],
                                "code": conflict_code,
                                "message": "already persisted with original call_monitor digest",
                            }
                        )
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    200,
                    {"acked_through_sequence": max_seq, "rejected": rejected},
                    {},
                )
            return TransportResponse(200, {}, {})

    transport = _LostAckConflictTransport()
    capabilities = _capabilities()
    channel_state = ChannelState()
    spool = OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    retry = RetryPolicy(initial_backoff_seconds=0.0, max_backoff_seconds=0.0, max_attempts=1)
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=EventsClient(
            capabilities, spool, transport=transport, retry_policy=retry, sleep=lambda _: None, channel_state=channel_state
        ),
        results_client=ResultsClient(capabilities, transport=transport, channel_state=channel_state),
        artifacts_client=ArtifactsClient(capabilities, transport=transport, channel_state=channel_state),
        channel_state=channel_state,
    )

    async def run() -> None:
        await adapter.call_monitor(
            scenario_key="s1",
            provider="vapi",
            listen_url=SECRET_LISTEN_URL,
            expires_at=None,
        )
        # Trial enters grading -> clears ephemeral monitor; retry delivers durable heartbeat placeholder.
        await adapter.scenario_grading(scenario_key="s1")
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.drain(complete=True)

    asyncio.run(run())

    assert not adapter.terminal_undelivered
    assert spool.pending_since_watermark() == []
    delivered_types = [
        event["type"] for batch in transport.delivered_batches for event in batch
    ]
    assert "log" not in delivered_types
    assert delivered_types == ["heartbeat", "scenario_grading", "terminal"]
    assert transport.artifact_uploads == []
    spool.close()
