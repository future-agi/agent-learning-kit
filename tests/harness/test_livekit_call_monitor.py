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

import pytest
from pydantic import ValidationError

from fi.alk.harness import call_runner, call_worker, hosted_entrypoint as he
from fi.alk.harness.call_runner import _call_connected_server
from fi.alk.harness.call_worker import _livekit_call_monitor_announcer
from fi.alk.harness.hosted_scheduler import ResultReceipt
from fi.alk.harness.isolated_process import (
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    encode_message,
    receive_message,
    send_message,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.outbound import (
    ArtifactsClient,
    CallMonitorPayload,
    CallMonitorProvider,
    ChannelState,
    EventsClient,
    HostedCapabilities,
    OutboundEventType,
    OutboundSpool,
    ResultsClient,
    RetryPolicy,
    TransportError,
    TransportResponse,
    build_event_record,
)
from fi.simulate.agent.definition import AgentDefinition
from fi.simulate.simulation.engines import livekit
from fi.simulate.simulation.engines.livekit import (
    CALL_CONNECTED,
    CALL_MONITOR,
    CALL_MONITOR_LIVEKIT,
    _announce_livekit_call_monitor,
    _format_monitor_expires_at,
    _sanitize_livekit_monitor_url,
)
from fi.simulate.simulation.models import Persona, Scenario

SECRET_VAPI_LISTEN_URL = (
    "wss://phone-call-websocket.vapi.ai/call-secret-999/listen?token=cap_vapi_secret"
)
LIVEKIT_ORIGIN = "wss://livekit.example.com"


def _build_monitor_event(payload: dict) -> dict:
    return build_event_record(
        event_id="event_livekit_monitor_1",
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


def _make_adapter(tmp_path: Path, transport: object) -> tuple[he.OutboundAdapter, OutboundSpool]:
    capabilities = _capabilities()
    channel_state = ChannelState()
    spool = OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    retry = RetryPolicy(initial_backoff_seconds=0.0, max_backoff_seconds=0.0, max_attempts=2)
    events_client = EventsClient(
        capabilities,
        spool,
        transport=transport,
        retry_policy=retry,
        sleep=lambda _seconds: None,
        channel_state=channel_state,
    )
    adapter = he.OutboundAdapter(
        capabilities=capabilities,
        events_spool=spool,
        events_client=events_client,
        results_client=ResultsClient(
            capabilities, transport=transport, channel_state=channel_state
        ),
        artifacts_client=ArtifactsClient(
            capabilities, transport=transport, channel_state=channel_state
        ),
        channel_state=channel_state,
    )
    return adapter, spool


def _assert_absent_from_disk(root: Path, *needles: str) -> None:
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in needles:
            assert needle not in text, f"{needle!r} leaked to {path}"


def _install_voice_engine(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bridge_call_id: str | None = None,
    bridge_listen_url: str | None = None,
    connect_error: Exception | None = None,
    room_server_name: str | None = None,
    remote_identity: str = "target-agent",
):
    monkeypatch.setenv("LIVEKIT_API_KEY", "lk_key_secret_do_not_log")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "lk_api_secret_do_not_log")
    monkeypatch.setenv("VAPI_API_KEY", "vapi_test_key_secret")
    monkeypatch.setenv("RETELL_API_KEY", "retell_test_key_secret")
    monkeypatch.setenv("HARNESS_CALLER_BARGE_IN_RATE", "0")
    monkeypatch.setenv("HARNESS_AGENT_FIRST_SILENCE_TIMEOUT_SECONDS", "0.5")

    audio_kind = livekit.rtc.TrackKind.KIND_AUDIO

    def _remote_participant(identity: str, attributes: dict[str, str] | None = None):
        return SimpleNamespace(
            identity=identity,
            sid=f"PA_{identity}",
            attributes=attributes or {},
            track_publications={
                f"track-{identity}": SimpleNamespace(
                    sid=f"track-{identity}", kind=audio_kind
                )
            },
        )

    class _FakeBridge:
        def __init__(self, *, identity: str = "fagi-provider-bridge", **_kwargs) -> None:
            self._identity = identity
            self.call_id = bridge_call_id
            self.listen_url = bridge_listen_url

        async def connect(self) -> None:
            room.remote_participants[self._identity] = _remote_participant(self._identity)

        async def run(self) -> None:
            await asyncio.sleep(0)

        async def close(self) -> None:
            pass

    class _FakeRoom:
        def __init__(self) -> None:
            self.remote_participants: dict[str, object] = {}
            self.connected_url: str | None = None
            self.connected_token: str | None = None
            if room_server_name is not None:
                self.name = room_server_name

        async def connect(self, url: str, token: str) -> None:
            if connect_error is not None:
                raise connect_error
            self.connected_url = url
            self.connected_token = token

        async def disconnect(self) -> None:
            pass

        def on(self, _event: str, callback=None):
            return callback

        def off(self, _event: str, _callback) -> None:
            pass

        def register_text_stream_handler(self, _topic: str, handler=None):
            return handler

        def unregister_text_stream_handler(self, _topic: str) -> None:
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

        def on(self, event: str, callback) -> None:
            if event == "close":
                asyncio.get_running_loop().call_soon(callback, None)

        def shutdown(self, *, drain: bool = True) -> None:
            pass

        async def wait_for_inactive(self) -> None:
            pass

    class _FakeCustomerAgent:
        def __init__(self) -> None:
            self.end_requested = asyncio.Event()
            self.end_requested.set()

        def end_of_call(self) -> None:
            pass

        async def start_session(self, _room, **_kwargs):
            return _FakeSession()

        def open_conversation(self) -> None:
            pass

        async def _stop_background_audio(self) -> None:
            pass

    room_names: list[str] = []

    class _FakeApi:
        def __init__(self) -> None:
            async def create_room(request) -> None:
                room_names.append(request.name)

            async def create_dispatch(_request):
                room.remote_participants[remote_identity] = _remote_participant(remote_identity)
                return SimpleNamespace(id="AD_livekit_1")

            async def create_sip_participant(request):
                identity = getattr(request, "participant_identity", "") or "sip-target"
                room.remote_participants[identity] = _remote_participant(
                    identity,
                    attributes={
                        "sip.callID": "SCL_outbound_1",
                        "sip.callStatus": "active",
                    },
                )
                return SimpleNamespace(sip_call_id="SCL_outbound_1")

            async def create_sip_dispatch_rule(_request):
                room.remote_participants["sip-inbound"] = _remote_participant(
                    "sip-inbound",
                    attributes={
                        "sip.callID": "SCL_inbound_1",
                        "sip.callStatus": "active",
                    },
                )
                return SimpleNamespace(sip_dispatch_rule_id="SDR_inbound_1")

            async def list_sip_dispatch_rule(_request):
                expected_room = room_names[-1] if room_names else ""
                room.remote_participants["sip-inbound"] = _remote_participant(
                    "sip-inbound",
                    attributes={
                        "sip.callID": "SCL_inbound_1",
                        "sip.callStatus": "active",
                    },
                )
                return SimpleNamespace(
                    items=[
                        SimpleNamespace(
                            sip_dispatch_rule_id="SDR_inbound_1",
                            name="inbound-rule",
                            trunk_ids=["ST_inbound"],
                            rule=SimpleNamespace(
                                dispatch_rule_direct=SimpleNamespace(
                                    room_name=expected_room
                                )
                            ),
                        )
                    ]
                )

            async def delete_sip_dispatch_rule(_request):
                return None

            self.room = SimpleNamespace(
                create_room=create_room,
                delete_room=lambda _request: asyncio.sleep(0),
            )
            self.agent_dispatch = SimpleNamespace(create_dispatch=create_dispatch)
            self.sip = SimpleNamespace(
                create_sip_participant=create_sip_participant,
                create_sip_dispatch_rule=create_sip_dispatch_rule,
                list_sip_dispatch_rule=list_sip_dispatch_rule,
                delete_sip_dispatch_rule=delete_sip_dispatch_rule,
            )

        async def aclose(self) -> None:
            pass

    class _FakeToken:
        def __init__(self, *_args) -> None:
            pass

        def with_identity(self, _identity: str):
            return self

        def with_grants(self, _grants):
            return self

        def to_jwt(self) -> str:
            return "jwt_simulator_secret_do_not_log"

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
    return engine, scenario, room


# --------------------------------------------------------------------------- #
# 1. Outbound CallMonitorPayload validation & 400/422 compatibility
# --------------------------------------------------------------------------- #


def test_call_monitor_payload_accepts_livekit_and_vapi_shapes() -> None:
    livekit_record = _build_monitor_event(
        {
            "scenario_key": "billing-refund__t1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "sim-room-abc123",
            "livekit_url": "wss://livekit.example.com:7880",
            "expires_at": "2026-12-04T12:15:00.000Z",
        }
    )
    assert livekit_record["type"] == OutboundEventType.CALL_MONITOR.value
    assert livekit_record["payload"] == {
        "scenario_key": "billing-refund__t1",
        "provider": "livekit",
        "room_name": "sim-room-abc123",
        "livekit_url": "wss://livekit.example.com:7880",
        "expires_at": "2026-12-04T12:15:00.000Z",
    }

    local_ws_record = _build_monitor_event(
        {
            "scenario_key": "local__t1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room_local",
            "livekit_url": "ws://127.0.0.1:7880",
            "expires_at": None,
        }
    )
    assert local_ws_record["payload"]["livekit_url"] == "ws://127.0.0.1:7880"

    ipv6_model = CallMonitorPayload(
        scenario_key="ipv6__t1",
        provider=CallMonitorProvider.LIVEKIT,
        room_name="room-ipv6",
        livekit_url="wss://[::1]:7880",
        expires_at="2026-12-04T12:15:00+00:00",
    )
    assert ipv6_model.provider is CallMonitorProvider.LIVEKIT

    vapi_record = _build_monitor_event(
        {
            "scenario_key": "vapi__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": SECRET_VAPI_LISTEN_URL,
            "expires_at": None,
        }
    )
    assert vapi_record["payload"]["provider"] == "vapi"
    assert vapi_record["payload"]["listen_url"] == SECRET_VAPI_LISTEN_URL


@pytest.mark.parametrize(
    "payload",
    [
        # Missing or invalid room_name
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": None,
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "",
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "   ",
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room with spaces",
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "r" * 256,
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        # Missing or invalid livekit_url (must be ws/wss origin without credentials/tokens/paths)
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": None,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "https://livekit.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "http://livekit.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://api_key:secret_pass_123@livekit.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://@livekit.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com?token=secret_jwt_456",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com/rtc/secret_path",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com#secret_frag",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com?",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://[broken_secret_789",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com:0",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com:70000",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": "wss://livekit.example.com\\@evil.example",
            "expires_at": None,
        },
        # Cross-provider field mismatches
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": LIVEKIT_ORIGIN,
            "listen_url": SECRET_VAPI_LISTEN_URL,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "vapi",
            "listen_url": SECRET_VAPI_LISTEN_URL,
            "room_name": "room-1",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "vapi",
            "listen_url": SECRET_VAPI_LISTEN_URL,
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "vapi",
            "expires_at": None,
        },
        # Missing or naive expires_at
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": LIVEKIT_ORIGIN,
        },
        {
            "scenario_key": "s1",
            "provider": "livekit",
            "room_name": "room-1",
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": "2026-12-04T12:00:00",
        },
    ],
)
def test_call_monitor_payload_rejects_invalid_livekit_shapes_without_leaking(
    payload: dict,
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _build_monitor_event(payload)
    error_text = str(exc_info.value)
    assert "secret_pass_123" not in error_text
    assert "secret_jwt_456" not in error_text
    assert "broken_secret_789" not in error_text
    assert "cap_vapi_secret" not in error_text


@pytest.mark.parametrize("reject_status", [400, 422])
def test_livekit_call_monitor_best_effort_drop_on_older_platform_400_and_422(
    tmp_path: Path, reject_status: int
) -> None:
    class _OlderPlatformTransport:
        def __init__(self) -> None:
            self.delivered: list[tuple[int, str]] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict,
            data: bytes | None = None,
            **_kwargs,
        ) -> TransportResponse:
            if method == "POST" and url.endswith("/events/"):
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                if any(
                    event["type"] == "call_monitor"
                    and event["payload"].get("provider") == "livekit"
                    for event in events
                ):
                    return TransportResponse(
                        status_code=reject_status,
                        headers={},
                        body={
                            "error": "event_type_unknown",
                            "message": "unsupported call_monitor provider: livekit",
                        },
                    )
                for event in events:
                    self.delivered.append((event["sequence"], event["type"]))
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": max_seq, "rejected": []},
                )
            return TransportResponse(status_code=200, headers={}, body={})

    transport = _OlderPlatformTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter.call_connected(scenario_key="s1", provider_call_id="retell-1")
        await adapter.call_monitor(
            scenario_key="s1",
            provider=CallMonitorProvider.LIVEKIT,
            room_name="retell-room-42",
            livekit_url=LIVEKIT_ORIGIN,
            expires_at="2026-12-04T12:15:00.000Z",
        )
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.aflush_events()

    asyncio.run(run())

    assert not adapter.terminal_undelivered
    assert spool.pending_since_watermark() == []
    non_log = [item for item in transport.delivered if item[1] != "log"]
    assert [event_type for _seq, event_type in non_log] == ["call_connected", "terminal"]
    assert all(event_type != "call_monitor" for _seq, event_type in transport.delivered)
    spool_file = tmp_path / "spool" / "events.spool.jsonl"
    assert "retell-room-42" not in spool_file.read_text(encoding="utf-8")
    spool.close()


# --------------------------------------------------------------------------- #
# 2. LiveKit URL sanitization & expires_at formatting
# --------------------------------------------------------------------------- #


def test_sanitize_livekit_monitor_url_strips_credentials_and_normalizes_scheme() -> None:
    assert (
        _sanitize_livekit_monitor_url(
            "wss://api_key:secret_pw@livekit.example.com:7880/rtc?access_token=jwt_xyz#frag"
        )
        == "wss://livekit.example.com:7880"
    )
    assert (
        _sanitize_livekit_monitor_url("https://livekit.example.com/path?x=1")
        == "wss://livekit.example.com"
    )
    assert (
        _sanitize_livekit_monitor_url("http://127.0.0.1:7880/")
        == "ws://127.0.0.1:7880"
    )
    assert (
        _sanitize_livekit_monitor_url("wss://[::1]:7880/rtc")
        == "wss://[::1]:7880"
    )
    for invalid in (
        None,
        "",
        "   ",
        "ftp://livekit.example.com",
        "wss://[broken_secret",
        "wss://livekit.example.com:0",
        "wss://livekit.example.com:99999",
        "wss://livekit.example.com\\@evil.example",
    ):
        assert _sanitize_livekit_monitor_url(invalid) is None

    assert _format_monitor_expires_at(0.0) is None
    assert _format_monitor_expires_at(-5.0) is None
    assert _format_monitor_expires_at(float("inf")) is None


# --------------------------------------------------------------------------- #
# 3. LiveKitEngine emits LiveKit room monitor across Retell, LiveKit, Phone/SIP, Vapi
# --------------------------------------------------------------------------- #


def test_engine_emits_livekit_monitor_for_retell_with_sanitized_origin_and_expiry(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    engine, scenario, _room = _install_voice_engine(
        monkeypatch,
        bridge_call_id="retell-call-1",
        bridge_listen_url=SECRET_VAPI_LISTEN_URL,
    )
    livekit_events: list[tuple[str, str, str | None]] = []
    vapi_events: list[tuple[str, str, str | None]] = []

    async def on_livekit_monitor(
        room_name: str, livekit_url: str, expires_at: str | None
    ) -> None:
        livekit_events.append((room_name, livekit_url, expires_at))

    async def on_vapi_monitor(
        provider: str, listen_url: str, expires_at: str | None
    ) -> None:
        vapi_events.append((provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="retell-target",
        url="wss://lk_user:lk_url_secret@livekit.example.com:7880/rtc?token=url_jwt_secret",
        room_name="retell-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        target={"provider": "retell", "agent_id": "agent_1"},
        transport={"kind": "retell_webcall"},
    )

    before = datetime.now(timezone.utc)

    async def run() -> None:
        t1 = CALL_MONITOR_LIVEKIT.set(on_livekit_monitor)
        t2 = CALL_MONITOR.set(on_vapi_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_retell_lk",
                min_turn_messages=2,
                max_seconds=120.0,
            )
        finally:
            CALL_MONITOR_LIVEKIT.reset(t1)
            CALL_MONITOR.reset(t2)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    after = datetime.now(timezone.utc)
    assert len(livekit_events) == 1
    room_name, livekit_url, expires_at = livekit_events[0]
    assert room_name.startswith("retell-room-")
    assert livekit_url == "wss://livekit.example.com:7880"
    assert expires_at is not None
    parsed_expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    assert before + timedelta(seconds=115) <= parsed_expiry <= after + timedelta(seconds=125)
    assert vapi_events == []
    assert "jwt_simulator_secret_do_not_log" not in caplog.text
    assert "lk_api_secret_do_not_log" not in caplog.text
    assert "lk_url_secret" not in caplog.text
    assert "url_jwt_secret" not in caplog.text


def test_engine_emits_livekit_monitor_for_native_livekit_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, scenario, _room = _install_voice_engine(
        monkeypatch,
        remote_identity="agent-native",
    )
    livekit_events: list[tuple[str, str, str | None]] = []
    connected: list[str] = []

    async def on_connected(provider_call_id: str) -> None:
        connected.append(provider_call_id)

    async def on_livekit_monitor(
        room_name: str, livekit_url: str, expires_at: str | None
    ) -> None:
        livekit_events.append((room_name, livekit_url, expires_at))

    agent = AgentDefinition(
        name="agent-native",
        url="wss://livekit.example.com",
        room_name="native-lk-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
    )

    async def run() -> None:
        t1 = CALL_CONNECTED.set(on_connected)
        t2 = CALL_MONITOR_LIVEKIT.set(on_livekit_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_native_lk",
                min_turn_messages=2,
                max_seconds=90.0,
            )
        finally:
            CALL_CONNECTED.reset(t1)
            CALL_MONITOR_LIVEKIT.reset(t2)

    asyncio.run(run())

    assert len(connected) == 1
    assert len(livekit_events) == 1
    room_name, livekit_url, expires_at = livekit_events[0]
    assert room_name.startswith("native-lk-room-")
    assert livekit_url == "wss://livekit.example.com"
    assert expires_at is not None


@pytest.mark.parametrize(
    ("transport", "room_prefix"),
    [
        (
            {
                "kind": "sip_outbound",
                "sip_trunk_id": "ST_outbound",
                "sip_number": "+14155551234",
                "sip_call_to": "+12065550100",
            },
            "sip-out-room",
        ),
        (
            {
                "kind": "sip_inbound",
                "sip_trunk_id": "ST_inbound",
                "dispatch_rule_name": "inbound-rule",
            },
            "sip-in-room",
        ),
    ],
)
def test_engine_emits_livekit_monitor_for_phone_sip_paths(
    monkeypatch: pytest.MonkeyPatch,
    transport: dict[str, str],
    room_prefix: str,
) -> None:
    engine, scenario, _room = _install_voice_engine(monkeypatch)
    livekit_events: list[tuple[str, str, str | None]] = []

    async def on_livekit_monitor(
        room_name: str, livekit_url: str, expires_at: str | None
    ) -> None:
        livekit_events.append((room_name, livekit_url, expires_at))

    agent = AgentDefinition(
        name="phone-target",
        url="wss://sip-lk.example.com",
        room_name=f"{room_prefix}-{{test_case_id}}",
        room_mode="managed",
        system_prompt="Help caller.",
        transport=transport,
    )

    async def run() -> None:
        token = CALL_MONITOR_LIVEKIT.set(on_livekit_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id=f"run_{room_prefix}",
                min_turn_messages=2,
                max_seconds=60.0,
                readiness_timeout=2.0,
            )
        finally:
            CALL_MONITOR_LIVEKIT.reset(token)

    asyncio.run(run())

    assert len(livekit_events) == 1
    room_name, livekit_url, expires_at = livekit_events[0]
    assert room_name.startswith(f"{room_prefix}-")
    assert livekit_url == "wss://sip-lk.example.com"
    assert expires_at is not None


@pytest.mark.parametrize("bridge_listen_url", [SECRET_VAPI_LISTEN_URL, None])
def test_engine_emits_livekit_monitor_for_vapi_alongside_existing_vapi_monitor(
    monkeypatch: pytest.MonkeyPatch,
    bridge_listen_url: str | None,
) -> None:
    engine, scenario, _room = _install_voice_engine(
        monkeypatch,
        bridge_call_id="vapi-call-55",
        bridge_listen_url=bridge_listen_url,
    )
    livekit_events: list[tuple[str, str, str | None]] = []
    vapi_events: list[tuple[str, str, str | None]] = []

    async def on_livekit_monitor(
        room_name: str, livekit_url: str, expires_at: str | None
    ) -> None:
        livekit_events.append((room_name, livekit_url, expires_at))

    async def on_vapi_monitor(
        provider: str, listen_url: str, expires_at: str | None
    ) -> None:
        vapi_events.append((provider, listen_url, expires_at))

    agent = AgentDefinition(
        name="vapi-target",
        url=LIVEKIT_ORIGIN,
        room_name="vapi-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
        target={"provider": "vapi", "assistant_id": "asst_1"},
        transport={"kind": "vapi_websocket"},
    )

    async def run() -> None:
        t1 = CALL_MONITOR_LIVEKIT.set(on_livekit_monitor)
        t2 = CALL_MONITOR.set(on_vapi_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_vapi_both",
                min_turn_messages=2,
                max_seconds=75.0,
            )
        finally:
            CALL_MONITOR_LIVEKIT.reset(t1)
            CALL_MONITOR.reset(t2)

    asyncio.run(run())

    assert len(livekit_events) == 1
    room_name, livekit_url, expires_at = livekit_events[0]
    assert room_name.startswith("vapi-room-")
    assert livekit_url == LIVEKIT_ORIGIN
    assert expires_at is not None
    if bridge_listen_url is not None:
        assert vapi_events == [("vapi", SECRET_VAPI_LISTEN_URL, None)]
    else:
        assert vapi_events == []


def test_engine_failing_livekit_monitor_callback_never_fails_call_or_logs_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken_callback(
        room_name: str, livekit_url: str, expires_at: str | None
    ) -> None:
        raise RuntimeError(f"failed with lk_callback_secret for {room_name} {livekit_url}")

    async def run() -> None:
        token = CALL_MONITOR_LIVEKIT.set(broken_callback)
        try:
            await _announce_livekit_call_monitor(
                "room-safe-1", LIVEKIT_ORIGIN, "2026-12-04T12:15:00.000Z"
            )
        finally:
            CALL_MONITOR_LIVEKIT.reset(token)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())

    assert "voice livekit call monitor callback failed: RuntimeError" in caplog.text
    assert "lk_callback_secret" not in caplog.text


def test_engine_skips_livekit_monitor_when_room_connect_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, scenario, _room = _install_voice_engine(
        monkeypatch,
        connect_error=RuntimeError("livekit unreachable"),
    )
    livekit_events: list[tuple[str, str, str | None]] = []

    async def on_livekit_monitor(
        room_name: str, livekit_url: str, expires_at: str | None
    ) -> None:
        livekit_events.append((room_name, livekit_url, expires_at))

    agent = AgentDefinition(
        name="agent-fail",
        url=LIVEKIT_ORIGIN,
        room_name="fail-room-{test_case_id}",
        room_mode="managed",
        system_prompt="Help caller.",
    )

    async def run() -> None:
        token = CALL_MONITOR_LIVEKIT.set(on_livekit_monitor)
        try:
            await engine.run(
                agent_definition=agent,
                scenario=scenario,
                run_id="run_connect_fail",
                min_turn_messages=2,
            )
        finally:
            CALL_MONITOR_LIVEKIT.reset(token)

    asyncio.run(run())
    assert livekit_events == []


# --------------------------------------------------------------------------- #
# 4. Worker IPC -> _call_connected_server -> OutboundAdapter
# --------------------------------------------------------------------------- #


def test_worker_channel_and_server_forward_livekit_call_monitor_to_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fi.simulate.runtime as runtime_module

    delivered_events: list[dict] = []

    class _CapturingTransport:
        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict,
            data: bytes | None = None,
            **_kwargs,
        ) -> TransportResponse:
            if method == "POST" and url.endswith("/events/"):
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                delivered_events.extend(events)
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": max_seq, "rejected": []},
                )
            return TransportResponse(status_code=200, headers={}, body={})

    adapter, spool = _make_adapter(tmp_path, _CapturingTransport())
    worker_end, harness_end = socket.socketpair()
    wire_requests: list[dict] = []

    async def place_call(_spec, stop_when=None):
        await _announce_livekit_call_monitor(
            "sim-room-ipc-1",
            "wss://livekit.example.com:7880",
            "2026-12-04T12:20:00.000Z",
        )
        return SimpleNamespace(model_dump_json=lambda: "{}")

    monkeypatch.setattr(call_runner, "_default_place_call", place_call)
    monkeypatch.setattr(
        runtime_module,
        "SimulationSpec",
        SimpleNamespace(model_validate_json=lambda _raw: SimpleNamespace(run_id="r1")),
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

    def harness_reader() -> None:
        request = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
        wire_requests.append(request)
        send_message(harness_end, encode_message({}))

    reader_thread = threading.Thread(target=harness_reader, daemon=True)
    reader_thread.start()
    try:
        asyncio.run(call_worker.main())
    finally:
        harness_end.close()
    reader_thread.join(2)

    assert wire_requests == [
        {
            "op": "call_monitor",
            "provider": "livekit",
            "room_name": "sim-room-ipc-1",
            "livekit_url": "wss://livekit.example.com:7880",
            "expires_at": "2026-12-04T12:20:00.000Z",
        }
    ]

    async def forward_through_server() -> None:
        serve = _call_connected_server(
            None,
            "scenario-ipc__t1",
            asyncio.get_running_loop(),
            call_monitor_livekit=lambda scenario_key, room_name, livekit_url, expires_at: adapter.call_monitor(
                scenario_key=scenario_key,
                provider=CallMonitorProvider.LIVEKIT,
                room_name=room_name,
                livekit_url=livekit_url,
                expires_at=expires_at,
            ),
        )
        assert serve is not None
        assert await asyncio.to_thread(serve, wire_requests[0]) == {}

    asyncio.run(forward_through_server())

    assert len(delivered_events) == 1
    assert delivered_events[0]["type"] == "call_monitor"
    assert delivered_events[0]["payload"] == {
        "scenario_key": "scenario-ipc__t1",
        "provider": "livekit",
        "room_name": "sim-room-ipc-1",
        "livekit_url": "wss://livekit.example.com:7880",
        "expires_at": "2026-12-04T12:20:00.000Z",
    }
    assert spool.pending_since_watermark() == []
    _assert_absent_from_disk(tmp_path / "spool", "sim-room-ipc-1")
    spool.close()


def test_livekit_call_monitor_announcer_sends_single_message() -> None:
    worker_end, harness_end = socket.socketpair()
    announce = _livekit_call_monitor_announcer(worker_end.detach())

    async def exchange() -> dict:
        def read_and_reply() -> dict:
            request = receive_message(harness_end, limit=MAX_CHANNEL_MESSAGE_BYTES)
            send_message(harness_end, encode_message({}))
            return request

        reader = asyncio.create_task(asyncio.to_thread(read_and_reply))
        await announce("room-ann-1", LIVEKIT_ORIGIN, "2026-12-04T12:20:00.000Z")
        return await reader

    try:
        assert asyncio.run(exchange()) == {
            "op": "call_monitor",
            "provider": "livekit",
            "room_name": "room-ann-1",
            "livekit_url": LIVEKIT_ORIGIN,
            "expires_at": "2026-12-04T12:20:00.000Z",
        }
    finally:
        harness_end.close()


# --------------------------------------------------------------------------- #
# 5. Ephemeral cleanup on trial end (receipt / grading) and fence
# --------------------------------------------------------------------------- #


def test_livekit_call_monitor_clears_per_scenario_on_trial_end_without_touching_disk(
    tmp_path: Path,
) -> None:
    class _FlakyTransport:
        def __init__(self) -> None:
            self.fail_events = False
            self.delivered_events: list[dict] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict,
            data: bytes | None = None,
            **_kwargs,
        ) -> TransportResponse:
            if method == "POST" and url.endswith("/events/"):
                if self.fail_events:
                    raise TransportError("temporary network outage")
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                self.delivered_events.extend(events)
                max_seq = max(event["sequence"] for event in events)
                return TransportResponse(
                    status_code=200,
                    headers={},
                    body={"acked_through_sequence": max_seq, "rejected": []},
                )
            return TransportResponse(status_code=200, headers={}, body={"accepted": True})

    transport = _FlakyTransport()
    adapter, spool = _make_adapter(tmp_path, transport)

    async def run() -> None:
        await adapter.call_connected(scenario_key="trial-1", provider_call_id="c1")
        # Network drops while both trial-1 and trial-2 emit LiveKit call_monitor.
        transport.fail_events = True
        await adapter.call_monitor(
            scenario_key="trial-1",
            provider=CallMonitorProvider.LIVEKIT,
            room_name="room-trial-1",
            livekit_url=LIVEKIT_ORIGIN,
            expires_at="2026-12-04T12:20:00.000Z",
        )
        await adapter.call_monitor(
            scenario_key="trial-2",
            provider=CallMonitorProvider.LIVEKIT,
            room_name="room-trial-2",
            livekit_url=LIVEKIT_ORIGIN,
            expires_at="2026-12-04T12:20:00.000Z",
        )
        _assert_absent_from_disk(tmp_path / "spool", "room-trial-1", "room-trial-2")
        assert len(spool.pending_since_watermark()) == 2

        # Trial 1 ends: its buffered ephemeral call_monitor is purged immediately,
        # while concurrent trial-2 keeps its buffered monitor.
        await adapter.receipt(
            ResultReceipt(
                scenario_key="trial-1",
                scenario_id="s1",
                scenario_attempt=1,
                world_index=0,
                status="passed",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=None,
            )
        )
        pending_after_trial_1 = [
            record.decode() for record in spool.pending_since_watermark()
        ]
        assert [(rec["sequence"], rec["type"]) for rec in pending_after_trial_1] == [
            (2, "heartbeat"),
            (3, "call_monitor"),
        ]
        assert pending_after_trial_1[0]["payload"] == {"active": [], "queued": 0}
        assert pending_after_trial_1[1]["payload"]["scenario_key"] == "trial-2"
        assert pending_after_trial_1[1]["payload"]["room_name"] == "room-trial-2"

        # Network recovers: only trial-2 monitor and terminal flush.
        transport.fail_events = False
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.aflush_events()

    asyncio.run(run())

    delivered_monitors = [
        event["payload"]
        for event in transport.delivered_events
        if event["type"] == "call_monitor"
    ]
    assert len(delivered_monitors) == 1
    assert delivered_monitors[0]["scenario_key"] == "trial-2"
    assert delivered_monitors[0]["room_name"] == "room-trial-2"
    assert spool.pending_since_watermark() == []
    _assert_absent_from_disk(tmp_path / "spool", "room-trial-1", "room-trial-2")
    spool.close()


def test_livekit_call_monitor_clears_on_scenario_grading_and_fence(
    tmp_path: Path,
) -> None:
    class _FencingTransport:
        def __init__(self) -> None:
            self.fail_network = False
            self.fence_now = False
            self.delivered_events: list[dict] = []

        def request(
            self,
            method: str,
            url: str,
            *,
            headers: dict,
            data: bytes | None = None,
            **_kwargs,
        ) -> TransportResponse:
            if method == "POST" and url.endswith("/events/"):
                if self.fence_now:
                    return TransportResponse(
                        status_code=403,
                        headers={},
                        body={
                            "error": "attempt_fenced",
                            "message": "superseded",
                            "retryable": False,
                        },
                    )
                if self.fail_network:
                    raise TransportError("connection reset")
                events = json.loads((data or b"{}").decode("utf-8")).get("events", [])
                self.delivered_events.extend(events)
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
        transport.fail_network = True
        await adapter.call_monitor(
            scenario_key="trial-grade",
            provider=CallMonitorProvider.LIVEKIT,
            room_name="room-grade-1",
            livekit_url=LIVEKIT_ORIGIN,
            expires_at="2026-12-04T12:20:00.000Z",
        )
        assert len(spool.pending_since_watermark()) == 1

        # Entering grading means the call already ended: clear trial-grade monitor,
        # delivering its URL-free heartbeat placeholder at seq 1 so no hole is left.
        transport.fail_network = False
        await adapter.scenario_grading(scenario_key="trial-grade")
        assert [
            (event["sequence"], event["type"]) for event in transport.delivered_events
        ] == [(1, "heartbeat"), (2, "scenario_grading")]
        assert transport.delivered_events[0]["payload"] == {"active": [], "queued": 0}

        # Fencing clears any remaining in-memory ephemeral LiveKit monitor immediately.
        transport.fence_now = True
        await adapter.call_monitor(
            scenario_key="trial-fence",
            provider=CallMonitorProvider.LIVEKIT,
            room_name="room-fence-1",
            livekit_url=LIVEKIT_ORIGIN,
            expires_at="2026-12-04T12:20:00.000Z",
        )

    asyncio.run(run())

    assert adapter.is_fenced is True
    assert spool._ephemeral_records == {}
    remaining = [record.decode() for record in spool.pending_since_watermark()]
    assert [record["type"] for record in remaining] == ["heartbeat"]
    assert remaining[0]["payload"] == {"active": [], "queued": 0}
    _assert_absent_from_disk(tmp_path / "spool", "room-grade-1", "room-fence-1")
    spool.close()
