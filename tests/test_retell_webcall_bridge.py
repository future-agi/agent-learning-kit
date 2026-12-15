from __future__ import annotations

import asyncio
import json
import logging
import ssl
import subprocess
import sys
from types import SimpleNamespace

import pytest

# The web call bridge needs aiortc and av, which come with the livekit extra; the newest-dependencies
# CI row installs the kit without it, so this file skips there.
av = pytest.importorskip("av")
pytest.importorskip("aiortc")

from aiortc.mediastreams import MediaStreamError  # noqa: E402
from aiortc.rtcicetransport import connection_kwargs  # noqa: E402

from fi.alk.harness.call_runner import _retell_web_call_url  # noqa: E402
from fi.simulate.agent.definition import RetellTargetConfig, retell_web_call_url  # noqa: E402
from fi.simulate.simulation.bridge import livekit as bridge_livekit  # noqa: E402
from fi.simulate.simulation.bridge import retell  # noqa: E402
from fi.simulate.simulation.bridge.connector import ConnectorConfig  # noqa: E402
from fi.simulate.simulation.bridge.retell import (  # noqa: E402
    FRAME_SAMPLES,
    RetellWebCallConnector,
    RetellWebCallError,
)
from fi.simulate.simulation.engines.livekit import _safe_provider_error_details  # noqa: E402

API_URL = "https://api.retellai.com/v3/create-web-call"
SESSIONS_URL = (
    "https://api.retellai.com/webrtc-proxy/call_retell_123/v1/webrtc/sessions"
)
CALL = {
    "call_id": "call_retell_123",
    "access_token": "call-token",
    "transport": "gateway",
    "ice_servers": [
        {"urls": ["turn:turn.retell.example:3478"], "username": "u", "credential": "c"}
    ],
}
ANSWER = {"session_id": "session_1", "sdp": "v=0\r\nanswer"}


class _Response:
    def __init__(self, status, body=None):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self):
        return self._body


class _TimedOut:
    """A request that stalls until aiohttp's own timeout fires."""

    async def __aenter__(self):
        raise retell.aiohttp.ServerTimeoutError("timed out")

    async def __aexit__(self, *_args):
        return None


class _Http:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.closed = False
        self.session_kwargs = None

    def post(self, url, *, headers, json):
        self.requests.append(("POST", url, headers, json))
        return self.responses.pop(0)

    def delete(self, url, *, headers):
        self.requests.append(("DELETE", url, headers, None))
        return _Response(204)

    async def close(self):
        self.closed = True


class _Emitter:
    def __init__(self):
        self.handlers = {}

    def on(self, event):
        def decorator(callback):
            self.handlers[event] = callback
            return callback

        return decorator


class _Track:
    kind = "audio"

    def __init__(self, frames=()):
        self.frames = list(frames)

    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        await asyncio.Event().wait()


class _PeerConnection(_Emitter):
    def __init__(self, remote_track=None, auto_connect=True):
        super().__init__()
        self.calls = []
        self.auto_connect = auto_connect
        self.tracks = []
        self.channel = _Emitter()
        self.channel_label = None
        self.localDescription = None
        self.remote = None
        self.connectionState = "new"
        self.closed = False
        self.remote_track = remote_track or _Track()

    def addTrack(self, track):
        self.tracks.append(track)

    def createDataChannel(self, label):
        self.calls.append("createDataChannel")
        self.channel_label = label
        return self.channel

    async def createOffer(self):
        self.calls.append("createOffer")
        return SimpleNamespace(sdp="v=0\r\noffer", type="offer")

    async def setLocalDescription(self, description):
        self.calls.append("setLocalDescription")
        self.localDescription = description

    def set_state(self, state):
        self.connectionState = state
        handler = self.handlers.get("connectionstatechange")
        if handler is not None:
            handler()

    async def setRemoteDescription(self, description):
        self.remote = description
        self.handlers["track"](self.remote_track)
        if self.auto_connect:
            self.set_state("connected")

    async def close(self):
        self.closed = True
        self.connectionState = "closed"


def _connector():
    return RetellWebCallConnector(
        ConnectorConfig(api_key="api-key", assistant_id="agent_123", api_url=API_URL)
    )


def _install(monkeypatch, http, pc):
    def make_session(**kwargs):
        http.session_kwargs = kwargs
        return http

    monkeypatch.setattr(retell.aiohttp, "ClientSession", make_session)
    monkeypatch.setattr(retell, "RTCPeerConnection", lambda configuration: pc)


def _ready(monkeypatch, remote_track=None):
    http = _Http([_Response(201, CALL), _Response(201, ANSWER)])
    pc = _PeerConnection(remote_track=remote_track)
    _install(monkeypatch, http, pc)
    return http, pc, _connector()


def _stereo_frame(sample_value: int) -> av.AudioFrame:
    frame = av.AudioFrame(format="s16", layout="stereo", samples=FRAME_SAMPLES)
    data = sample_value.to_bytes(2, "little", signed=True) * (FRAME_SAMPLES * 2)
    frame.planes[0].update(data.ljust(frame.planes[0].buffer_size, b"\x00"))
    frame.sample_rate = 48000
    return frame


async def _drain(connector):
    async for _ in connector.recv_audio():
        pass


def test_connect_creates_a_v3_call_and_opens_a_gateway_session(monkeypatch) -> None:
    http, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        assert connector.is_connected and connector.is_agent_ready
        await connector.disconnect()

    asyncio.run(run())

    create, session, delete = http.requests
    assert create == (
        "POST",
        API_URL,
        {"Authorization": "Bearer api-key"},
        {"agent_id": "agent_123"},
    )
    assert session == (
        "POST",
        SESSIONS_URL,
        {"Authorization": "Bearer call-token"},
        {"identity": "client", "sdp": "v=0\r\noffer"},
    )
    assert delete == (
        "DELETE",
        f"{SESSIONS_URL}/session_1",
        {"Authorization": "Bearer call-token"},
        None,
    )
    assert pc.channel_label == "control"
    assert pc.remote.sdp == ANSWER["sdp"] and pc.remote.type == "answer"
    assert pc.closed and http.closed
    assert connector.call_id == "call_retell_123"


def test_ice_servers_from_the_call_reach_the_peer_connection(monkeypatch) -> None:
    http = _Http([_Response(201, CALL), _Response(201, ANSWER)])
    seen = {}

    def make_pc(configuration):
        seen["servers"] = configuration.iceServers
        return _PeerConnection()

    monkeypatch.setattr(retell.aiohttp, "ClientSession", lambda **_kwargs: http)
    monkeypatch.setattr(retell, "RTCPeerConnection", make_pc)
    connector = _connector()

    async def run():
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    (server,) = seen["servers"]
    assert server.urls == ["turn:turn.retell.example:3478"]
    assert (server.username, server.credential) == ("u", "c")


def test_tls_relay_is_offered_before_udp_relay_and_stun() -> None:
    servers = retell._ice_servers(
        [
            {
                "urls": "turn:turn.retell.example:3478?transport=udp",
                "username": "u",
                "credential": "c",
            },
            {
                "urls": "turns:turn.retell.example:443",
                "username": "u",
                "credential": "c",
            },
            {"urls": "stun:stun.example:19302"},
        ]
    )

    assert [server.urls for server in servers] == [
        ["turns:turn.retell.example:443"],
        ["turn:turn.retell.example:3478?transport=udp"],
        ["stun:stun.example:19302"],
    ]
    assert connection_kwargs(servers)["turn_server"] == ("turn.retell.example", 443)
    assert connection_kwargs(servers)["turn_ssl"] is True


def test_tls_relay_leads_within_one_server_entry() -> None:
    (server,) = retell._ice_servers(
        [
            {
                "urls": [
                    "turn:turn.retell.example:3478?transport=udp",
                    "turns:turn.retell.example:443",
                ],
                "username": "u",
                "credential": "c",
            }
        ]
    )

    assert server.urls[0] == "turns:turn.retell.example:443"


def test_ice_server_without_urls_is_dropped() -> None:
    assert retell._ice_servers([{"username": "u"}, {"urls": []}, "stun:x"]) == []


def test_refused_create_reports_its_http_status(monkeypatch) -> None:
    http = _Http([_Response(422, {"message": "agent missing"})])
    _install(monkeypatch, http, _PeerConnection())

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert (exc.value.code, exc.value.status) == ("retell_webcall_create_failed", 422)
    details = _safe_provider_error_details(exc.value, operation="web_bridge_start")
    assert details["http_status"] == 422
    assert details["provider_code"] == "retell_webcall_create_failed"
    assert http.closed


def test_refused_session_reports_its_http_status(monkeypatch) -> None:
    http = _Http([_Response(201, CALL), _Response(401, {"message": "expired"})])
    pc = _PeerConnection()
    _install(monkeypatch, http, pc)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert (exc.value.code, exc.value.status) == ("retell_webcall_session_failed", 401)
    assert pc.closed and http.closed


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({**CALL, "transport": "livekit"}, "retell_webcall_transport_unsupported"),
        ({**CALL, "access_token": ""}, "retell_webcall_response_missing_access_token"),
        (
            {k: v for k, v in CALL.items() if k != "call_id"},
            "retell_webcall_response_missing_call_id",
        ),
        (["not", "an", "object"], "retell_webcall_response_invalid"),
    ],
)
def test_unusable_create_response_is_refused(monkeypatch, body, code) -> None:
    _install(monkeypatch, _Http([_Response(201, body)]), _PeerConnection())

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert exc.value.code == code


def test_missing_agent_track_times_out_and_ends_the_session(monkeypatch) -> None:
    http, pc, connector = _ready(monkeypatch)

    async def no_track(description):
        pc.remote = description

    pc.setRemoteDescription = no_track
    monkeypatch.setattr(retell, "AGENT_TRACK_TIMEOUT_SECONDS", 0.05)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(connector.connect())

    assert exc.value.code == "retell_webcall_agent_track_timeout"
    assert pc.closed
    assert http.requests[-1][:2] == ("DELETE", f"{SESSIONS_URL}/session_1")


def test_agent_audio_arrives_as_mono_pcm(monkeypatch) -> None:
    track = _Track([_stereo_frame(1000), _stereo_frame(-1000)])
    _, pc, connector = _ready(monkeypatch, remote_track=track)

    async def run():
        await connector.connect()
        chunks = []
        async for pcm, rate in connector.recv_audio():
            chunks.append((pcm, rate))
            if len(chunks) == 2:
                pc.channel.handlers["message"](
                    json.dumps({"type": "status", "state": "ended"})
                )
        await connector.disconnect()
        return chunks

    chunks = asyncio.run(run())

    assert [rate for _, rate in chunks] == [48000, 48000]
    first, second = (pcm for pcm, _ in chunks)
    assert len(first) == FRAME_SAMPLES * 2
    assert first[:2] == (1000).to_bytes(2, "little", signed=True)
    assert second[:2] == (-1000).to_bytes(2, "little", signed=True)


@pytest.mark.parametrize("state", ["ended", "replaced"])
def test_closing_status_on_control_ends_the_audio_stream(monkeypatch, state) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.channel.handlers["message"](json.dumps({"type": "status", "state": state}))
        await asyncio.wait_for(receiver, timeout=1)
        assert connector.is_connected is False
        await connector.disconnect()

    asyncio.run(run())


@pytest.mark.parametrize("state", ["ended", "replaced"])
def test_closing_status_records_provider_ended_cause(monkeypatch, state) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.channel.handlers["message"](json.dumps({"type": "status", "state": state}))
        await asyncio.wait_for(receiver, timeout=1)
        assert connector.end_cause == f"provider_ended:{state}"
        await connector.disconnect()
        assert connector.end_cause == f"provider_ended:{state}"

    asyncio.run(run())


def test_connected_status_and_other_messages_keep_the_call_open(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        for message in (
            '{"type":"status","state":"connected"}',
            '{"type":"pong","ts":1}',
            "not json",
            b"\x00",
        ):
            pc.channel.handlers["message"](message)
        assert connector._agent_disconnected.is_set() is False
        await connector.disconnect()

    asyncio.run(run())


def test_failed_peer_connection_ends_the_audio_stream(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.connectionState = "failed"
        pc.handlers["connectionstatechange"]()
        await asyncio.wait_for(receiver, timeout=1)
        await connector.disconnect()

    asyncio.run(run())


def test_failed_peer_connection_records_media_failed_cause(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.set_state("failed")
        await asyncio.wait_for(receiver, timeout=1)
        assert connector.end_cause == "media_failed"
        await connector.disconnect()

    asyncio.run(run())


def test_first_cause_wins(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.set_state("failed")
        await asyncio.wait_for(receiver, timeout=1)
        await connector.disconnect()
        assert connector.end_cause == "media_failed"

    asyncio.run(run())


def test_silent_agent_track_raises_a_coded_audio_timeout(monkeypatch) -> None:
    _, _, connector = _ready(monkeypatch)
    monkeypatch.setattr(retell, "RECV_FRAME_TIMEOUT_SECONDS", 0.05)

    async def run():
        await connector.connect()
        try:
            await asyncio.wait_for(_drain(connector), timeout=1)
        finally:
            await connector.disconnect()

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(run())

    assert exc.value.code == "retell_webcall_agent_audio_timeout"
    details = _safe_provider_error_details(exc.value, operation="provider_audio")
    assert details["provider_code"] == "retell_webcall_agent_audio_timeout"


def test_bridge_fails_the_call_when_the_provider_audio_stream_errors() -> None:
    class _FailingConnector:
        async def recv_audio(self):
            raise RetellWebCallError("retell_webcall_agent_audio_timeout")
            yield b"", 0  # pragma: no cover

    bridge = object.__new__(bridge_livekit.LiveKitAudioBridge)

    async def _no_playout() -> None:
        return None

    bridge._audio_source = SimpleNamespace(wait_for_playout=_no_playout)
    bridge._connector = _FailingConnector()
    bridge._last_audio_at = bridge._last_provider_audio_at = 0.0

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(bridge._provider_to_room())

    assert exc.value.code == "retell_webcall_agent_audio_timeout"


def test_caller_audio_is_sent_in_20ms_frames_then_silence() -> None:
    sample = (7).to_bytes(2, "little", signed=True)

    async def run():
        track = retell._CallerAudioTrack()
        await track.recv()
        track.push(sample * (FRAME_SAMPLES + 10))
        frames = [await track.recv() for _ in range(3)]
        track.stop()
        return frames

    first, second, third = asyncio.run(run())

    for frame in (first, second, third):
        assert (frame.samples, frame.sample_rate) == (FRAME_SAMPLES, 48000)
    assert [first.pts, second.pts, third.pts] == [
        FRAME_SAMPLES,
        2 * FRAME_SAMPLES,
        3 * FRAME_SAMPLES,
    ]
    assert bytes(first.planes[0])[: FRAME_SAMPLES * 2] == sample * FRAME_SAMPLES
    second_pcm = bytes(second.planes[0])[: FRAME_SAMPLES * 2]
    assert second_pcm[:20] == sample * 10
    assert set(second_pcm[20:]) == {0}
    assert set(bytes(third.planes[0])[: FRAME_SAMPLES * 2]) == {0}


def test_caller_audio_buffer_is_bounded() -> None:
    track = retell._CallerAudioTrack()
    track.push(b"\x01\x00" * retell.MAX_PENDING_BYTES)
    assert len(track._pending) == retell.MAX_PENDING_BYTES


def test_caller_audio_overflow_drops_the_oldest_bytes() -> None:
    track = retell._CallerAudioTrack()
    track.push(b"\x01" * retell.MAX_PENDING_BYTES)
    track.push(b"\x02" * 1000)

    assert len(track._pending) == retell.MAX_PENDING_BYTES
    assert bytes(track._pending[-1000:]) == b"\x02" * 1000
    assert track._pending[0] == 1
    assert track._pending.count(1) == retell.MAX_PENDING_BYTES - 1000


def test_audio_queued_before_the_first_recv_is_dropped() -> None:
    sample = (9).to_bytes(2, "little", signed=True)

    async def run():
        track = retell._CallerAudioTrack()
        track.push(sample * FRAME_SAMPLES * 5)
        first = await track.recv()
        pending_after_first = len(track._pending)
        track.push(sample * FRAME_SAMPLES)
        second = await track.recv()
        return first, pending_after_first, second

    first, pending_after_first, second = asyncio.run(run())

    assert set(bytes(first.planes[0])[: FRAME_SAMPLES * 2]) == {0}
    assert pending_after_first == 0
    assert bytes(second.planes[0])[: FRAME_SAMPLES * 2] == sample * FRAME_SAMPLES


def test_caller_frames_are_paced_in_real_time(monkeypatch) -> None:
    sleeps = []
    real_sleep = asyncio.sleep

    async def recording_sleep(delay, *args, **kwargs):
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)

    async def run():
        track = retell._CallerAudioTrack()
        await track.recv()
        await track.recv()
        track.stop()

    asyncio.run(run())

    assert len(sleeps) == 1
    # Any wait up to one frame proves the sender paces; the exact amount depends
    # on how long the runner took between the two reads.
    assert 0 < sleeps[0] <= FRAME_SAMPLES / retell.RETELL_SAMPLE_RATE


def test_send_audio_resamples_to_48k(monkeypatch) -> None:
    _, _, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        await connector.send_audio(b"\x00\x00" * 160, 16000)
        pending = len(connector._caller_track._pending)
        await connector.disconnect()
        return pending

    assert asyncio.run(run()) == pytest.approx(480 * 2, abs=8)


def test_disconnect_closes_http_even_when_session_end_fails(monkeypatch) -> None:
    http, pc, connector = _ready(monkeypatch)

    def failing_delete(url, *, headers):
        raise retell.aiohttp.ClientConnectionError("gone")

    http.delete = failing_delete

    async def run():
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    assert pc.closed and http.closed


def test_cancelled_audio_receiver_leaves_no_task_behind(monkeypatch) -> None:
    _, _, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0.01)
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
        await connector.disconnect()
        await asyncio.sleep(0)
        current = asyncio.current_task()
        return [t for t in asyncio.all_tasks() if t is not current and not t.done()]

    assert asyncio.run(run()) == []


def test_connector_uses_explicit_target(monkeypatch) -> None:
    monkeypatch.setenv("HEALTHCARE_RETELL_KEY", "test-key")

    connector = RetellWebCallConnector.from_target(
        RetellTargetConfig(
            agent_id="agent_healthcare",
            api_url="https://retell.healthcare.example/v3/create-web-call",
            api_key_env="HEALTHCARE_RETELL_KEY",
        )
    )

    assert connector._config.assistant_id == "agent_healthcare"
    assert connector._config.api_key == "test-key"
    assert (
        connector._config.api_url
        == "https://retell.healthcare.example/v3/create-web-call"
    )


def test_target_defaults_to_v3_and_ignores_the_old_livekit_url() -> None:
    target = RetellTargetConfig(
        agent_id="agent_1", livekit_url="wss://retell-ai-4ihahnq7.livekit.cloud"
    )
    assert str(target.api_url) == API_URL
    assert "livekit_url" not in target.model_dump()


def test_sessions_url_follows_the_configured_api_host() -> None:
    assert (
        retell._sessions_url(
            "https://retell.proxy.example/v3/create-web-call", "call_9"
        )
        == "https://retell.proxy.example/webrtc-proxy/call_9/v1/webrtc/sessions"
    )


def test_connector_requires_credentials(monkeypatch) -> None:
    monkeypatch.delenv("RETELL_API_KEY", raising=False)
    monkeypatch.delenv("RETELL_AGENT_ID", raising=False)

    with pytest.raises(ValueError, match="RETELL_API_KEY, RETELL_AGENT_ID"):
        RetellWebCallConnector.from_env()


def test_from_env_defaults_to_v3(monkeypatch) -> None:
    monkeypatch.setenv("RETELL_API_KEY", "key")
    monkeypatch.setenv("RETELL_AGENT_ID", "agent_1")
    monkeypatch.delenv("RETELL_API_URL", raising=False)

    assert RetellWebCallConnector.from_env()._config.api_url == API_URL


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (None, API_URL),
        ("", API_URL),
        ("https://api.retellai.com/v2/create-web-call", API_URL),
        ("https://api.retellai.com/v2/create-web-call/", API_URL),
        (
            "https://retell.proxy.example/v3/create-web-call",
            "https://retell.proxy.example/v3/create-web-call",
        ),
        (
            "https://proxy.example/v2/create-web-call",
            "https://proxy.example/v3/create-web-call",
        ),
        (
            "http://localhost:8080/retell/v2/create-web-call/",
            "http://localhost:8080/retell/v3/create-web-call",
        ),
    ],
)
def test_retired_v2_url_is_upgraded_and_keeps_its_host(configured, expected) -> None:
    assert retell_web_call_url(configured) == expected
    assert _retell_web_call_url(configured) == expected


def test_target_config_upgrades_a_v2_api_url() -> None:
    target = RetellTargetConfig(
        agent_id="agent_1", api_url="https://proxy.example/v2/create-web-call"
    )
    assert str(target.api_url) == "https://proxy.example/v3/create-web-call"


def test_from_env_with_a_v2_url_posts_to_v3(monkeypatch) -> None:
    monkeypatch.setenv("RETELL_API_KEY", "key")
    monkeypatch.setenv("RETELL_AGENT_ID", "agent_1")
    monkeypatch.setenv("RETELL_API_URL", "https://proxy.example/v2/create-web-call")
    http = _Http([_Response(201, CALL), _Response(201, ANSWER)])
    _install(monkeypatch, http, _PeerConnection())
    connector = RetellWebCallConnector.from_env()

    async def run():
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    assert http.requests[0][1] == "https://proxy.example/v3/create-web-call"
    assert http.requests[1][1] == (
        "https://proxy.example/webrtc-proxy/call_retell_123/v1/webrtc/sessions"
    )


def test_stalled_create_post_reports_a_create_timeout(monkeypatch) -> None:
    http = _Http([_TimedOut()])
    _install(monkeypatch, http, _PeerConnection())

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert exc.value.code == "retell_webcall_create_timeout"
    assert http.closed


def test_stalled_session_post_reports_a_session_timeout(monkeypatch) -> None:
    http = _Http([_Response(201, CALL), _TimedOut()])
    pc = _PeerConnection()
    _install(monkeypatch, http, pc)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert exc.value.code == "retell_webcall_session_timeout"
    assert pc.closed and http.closed


def test_connect_waits_for_the_peer_connection_to_come_up(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)
    pc.auto_connect = False

    async def run():
        task = asyncio.create_task(connector.connect())
        await asyncio.sleep(0.05)
        assert not task.done()
        pc.set_state("connected")
        await asyncio.wait_for(task, timeout=1)
        assert connector.is_connected
        await connector.disconnect()

    asyncio.run(run())


def test_peer_connection_failing_during_connect_raises_a_coded_error(
    monkeypatch,
) -> None:
    http, pc, connector = _ready(monkeypatch)
    pc.auto_connect = False

    async def run():
        task = asyncio.create_task(connector.connect())
        await asyncio.sleep(0.05)
        pc.set_state("failed")
        await asyncio.wait_for(task, timeout=1)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(run())

    assert exc.value.code == "retell_webcall_connect_failed"
    assert pc.closed and http.closed


def test_peer_connection_closing_during_connect_raises_a_coded_error(
    monkeypatch,
) -> None:
    _, pc, connector = _ready(monkeypatch)
    pc.auto_connect = False

    async def run():
        task = asyncio.create_task(connector.connect())
        await asyncio.sleep(0.05)
        pc.set_state("closed")
        await asyncio.wait_for(task, timeout=1)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(run())

    assert exc.value.code == "retell_webcall_connect_failed"


def test_peer_connection_that_never_connects_times_out(monkeypatch) -> None:
    http, pc, connector = _ready(monkeypatch)
    pc.auto_connect = False
    monkeypatch.setattr(retell, "AGENT_TRACK_TIMEOUT_SECONDS", 0.05)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(connector.connect())

    assert exc.value.code == "retell_webcall_connect_timeout"
    assert pc.closed and http.closed


def test_control_channel_is_created_before_the_offer(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    assert pc.calls.index("createDataChannel") < pc.calls.index("createOffer")
    assert pc.calls.index("createDataChannel") < pc.calls.index("setLocalDescription")


def test_http_session_has_a_request_timeout(monkeypatch) -> None:
    http, _, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    timeout = http.session_kwargs["timeout"]
    assert isinstance(timeout, retell.aiohttp.ClientTimeout)
    assert timeout.total == retell.REQUEST_TIMEOUT_SECONDS


def test_closed_peer_connection_ends_the_audio_stream(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.set_state("closed")
        await asyncio.wait_for(receiver, timeout=1)
        assert connector.is_connected is False
        await connector.disconnect()

    asyncio.run(run())


def test_closed_peer_connection_records_media_closed_cause(monkeypatch) -> None:
    _, pc, connector = _ready(monkeypatch)

    async def run():
        await connector.connect()
        receiver = asyncio.create_task(_drain(connector))
        await asyncio.sleep(0)
        pc.set_state("closed")
        await asyncio.wait_for(receiver, timeout=1)
        assert connector.end_cause == "media_closed"
        await connector.disconnect()
        assert connector.end_cause == "media_closed"

    asyncio.run(run())


def test_media_stream_error_ends_the_audio_stream_cleanly(monkeypatch) -> None:
    class _EndedTrack(_Track):
        async def recv(self):
            raise MediaStreamError

    _, _, connector = _ready(monkeypatch, remote_track=_EndedTrack())

    async def run():
        await connector.connect()
        await asyncio.wait_for(_drain(connector), timeout=1)
        assert connector.is_connected is False
        await connector.disconnect()

    asyncio.run(run())


def test_media_stream_error_records_agent_track_ended(monkeypatch) -> None:
    class _EndedTrack(_Track):
        async def recv(self):
            raise MediaStreamError

    _, _, connector = _ready(monkeypatch, remote_track=_EndedTrack())

    async def run():
        await connector.connect()
        await asyncio.wait_for(_drain(connector), timeout=1)
        assert connector.end_cause == "agent_track_ended"
        await connector.disconnect()
        assert connector.end_cause == "agent_track_ended"

    asyncio.run(run())


def test_errors_and_error_details_carry_no_credentials(monkeypatch) -> None:
    api_key = "sk-secret-api-key-4471"
    token = "tok-secret-access-9083"
    call = {**CALL, "access_token": token}
    scenarios = [
        [_Response(422, {"message": "agent missing"})],
        [_Response(201, call), _Response(401, {"message": "expired"})],
        [_Response(201, call), _TimedOut()],
    ]
    for responses in scenarios:
        _install(monkeypatch, _Http(responses), _PeerConnection())
        connector = RetellWebCallConnector(
            ConnectorConfig(api_key=api_key, assistant_id="agent_1", api_url=API_URL)
        )

        with pytest.raises(RetellWebCallError) as exc:
            asyncio.run(connector.connect())

        details = _safe_provider_error_details(exc.value, operation="web_bridge_start")
        for text in (str(exc.value), repr(exc.value), json.dumps(details)):
            assert api_key not in text and token not in text


def test_connector_config_repr_hides_the_api_key() -> None:
    config = ConnectorConfig(
        api_key="sk-secret-api-key-4471", assistant_id="agent_1", api_url=API_URL
    )
    assert "sk-secret-api-key-4471" not in repr(config)
    assert "agent_1" in repr(config)


def test_importing_the_bridge_package_does_not_load_aiortc() -> None:
    code = (
        "import sys, importlib.abc\n"
        "class Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'aiortc' or name.startswith('aiortc.'):\n"
        "            raise ImportError('blocked ' + name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "import fi.simulate.simulation.bridge\n"
        "assert 'aiortc' not in sys.modules\n"
        "assert 'fi.simulate.simulation.bridge.retell' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_bridge_package_loads_the_retell_connector_on_first_use() -> None:
    import fi.simulate.simulation.bridge as bridge_package

    assert bridge_package.RetellWebCallConnector is RetellWebCallConnector
    with pytest.raises(AttributeError):
        bridge_package.__getattr__("NoSuchConnector")


def test_cancelling_bridge_run_reaps_all_media_tasks():
    tasks = []
    ready = asyncio.Event()

    async def media():
        tasks.append(asyncio.current_task())
        if len(tasks) == 4:
            ready.set()
        await asyncio.Event().wait()

    async def run():
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="secret",
            room_name="room",
            identity="bridge",
            connector=_connector(),
        )
        for name in (
            "_room_to_provider",
            "_provider_to_room",
            "_watchdog",
            "_wait_for_room_disconnect",
        ):
            setattr(bridge, name, media)
        task = asyncio.create_task(bridge.run())
        await ready.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert all(t.done() for t in tasks), (
            "Bridge returned while media tasks were alive"
        )

    asyncio.run(run())


def test_bridge_run_returns_room_disconnect_cause() -> None:
    async def wait_forever() -> None:
        await asyncio.Event().wait()

    async def finish_immediately() -> None:
        return None

    async def run() -> str | None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="secret",
            room_name="room",
            identity="bridge",
            connector=_connector(),
        )
        bridge._room_to_provider = wait_forever
        bridge._provider_to_room = wait_forever
        bridge._watchdog = wait_forever
        bridge._wait_for_room_disconnect = finish_immediately
        return await bridge.run()

    assert asyncio.run(run()) == "bridge_room_disconnected"


def test_bridge_run_returns_simulator_track_ended_cause() -> None:
    async def wait_forever() -> None:
        await asyncio.Event().wait()

    async def finish_immediately() -> None:
        return None

    async def run() -> str | None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="secret",
            room_name="room",
            identity="bridge",
            connector=_connector(),
        )
        bridge._room_to_provider = finish_immediately
        bridge._provider_to_room = wait_forever
        bridge._watchdog = wait_forever
        bridge._wait_for_room_disconnect = wait_forever
        return await bridge.run()

    assert asyncio.run(run()) == "simulator_track_ended"


@pytest.mark.parametrize(
    "cause", ["provider_ended:ended", "media_failed", "agent_track_ended"]
)
def test_bridge_run_returns_connector_cause(cause: str) -> None:
    async def wait_forever() -> None:
        await asyncio.Event().wait()

    async def finish_immediately() -> None:
        return None

    async def run() -> str | None:
        connector = _connector()
        connector._mark_ended(cause)
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="secret",
            room_name="room",
            identity="bridge",
            connector=connector,
        )
        bridge._room_to_provider = wait_forever
        bridge._provider_to_room = finish_immediately
        bridge._watchdog = wait_forever
        bridge._wait_for_room_disconnect = wait_forever
        return await bridge.run()

    assert asyncio.run(run()) == cause


def test_speech_stall_raises_when_caller_spoke_and_provider_silent(monkeypatch) -> None:
    monkeypatch.setattr(bridge_livekit, "PROVIDER_SPEECH_STALL_SECONDS", 0.2)
    loud_pcm = (4000).to_bytes(2, "little", signed=True) * 160
    silent_pcm = b"\x00\x00" * 160

    class _FakeFrame:
        def __init__(self, data: bytes, sample_rate: int = 16000) -> None:
            self.data = memoryview(data)
            self.sample_rate = sample_rate

    class _FakeAudioStream:
        def __init__(self, _track) -> None:
            self._sent = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self._sent += 1
            if self._sent <= 3:
                return SimpleNamespace(frame=_FakeFrame(loud_pcm))
            await asyncio.sleep(0.05)
            return SimpleNamespace(frame=_FakeFrame(silent_pcm))

        async def aclose(self) -> None:
            return None

    class _SilentProviderConnector:
        is_agent_ready = True
        end_cause = None
        call_id = "call_1"

        async def send_audio(self, _data: bytes, _rate: int) -> None:
            return None

        async def recv_audio(self):
            while True:
                yield silent_pcm, 48000
                await asyncio.sleep(0.02)

        async def disconnect(self) -> None:
            return None

    class _FakeAudioSource:
        async def capture_frame(self, _frame) -> None:
            return None

        async def wait_for_playout(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(bridge_livekit.rtc, "AudioStream", _FakeAudioStream)

    async def run() -> None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="secret",
            room_name="room",
            identity="bridge",
            connector=_SilentProviderConnector(),
        )
        loop = asyncio.get_running_loop()
        bridge._track_future = loop.create_future()
        bridge._track_future.set_result(SimpleNamespace())
        bridge._room_disconnected = loop.create_future()
        bridge._audio_source = _FakeAudioSource()
        await asyncio.wait_for(bridge.run(), timeout=2.0)

    with pytest.raises(RuntimeError, match="provider_speech_stall"):
        asyncio.run(run())


def test_speech_stall_does_not_raise_while_held_or_when_no_reply_owed(
    monkeypatch,
) -> None:
    import time

    from fi.simulate.simulation.engines.livekit import (
        TARGET_BUSY_UNTIL,
        _target_held,
    )

    monkeypatch.setattr(bridge_livekit, "PROVIDER_SPEECH_STALL_SECONDS", 0.12)

    async def run_held() -> None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="s" * 32,
            room_name="room",
            identity="bridge",
            connector=_connector(),
            is_target_held=_target_held,
        )
        now = time.monotonic()
        bridge._last_audio_at = now
        bridge._last_provider_audio_at = now
        bridge._record_caller_speech(now - 1.0)
        token = TARGET_BUSY_UNTIL.set(lambda: time.time() + 10.0)
        try:
            task = asyncio.create_task(bridge._watchdog())
            await asyncio.sleep(0.25)
            assert not task.done(), "watchdog raised while target was held"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            TARGET_BUSY_UNTIL.reset(token)

    async def run_no_reply_owed() -> None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="s" * 32,
            room_name="room",
            identity="bridge",
            connector=_connector(),
        )
        now = time.monotonic()
        bridge._last_audio_at = now
        bridge._last_provider_audio_at = now
        # Provider spoke after caller, so no reply is owed.
        bridge._last_caller_speech_at = now - 2.0
        bridge._last_provider_speech_at = now - 1.0
        task = asyncio.create_task(bridge._watchdog())
        await asyncio.sleep(0.25)
        assert not task.done(), "watchdog raised when no reply was owed"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_held())
    asyncio.run(run_no_reply_owed())


def test_speech_stall_measures_from_end_of_caller_turn_not_start(monkeypatch) -> None:
    import time

    # Caller speaks continuously for 75% of the threshold, then the agent replies
    # after 35% of the threshold (>100% from turn start, <100% from caller's last word).
    threshold = 0.4
    monkeypatch.setattr(bridge_livekit, "PROVIDER_SPEECH_STALL_SECONDS", threshold)
    loud_pcm = (4000).to_bytes(2, "little", signed=True) * 160
    silent_pcm = b"\x00\x00" * 160

    class _FakeFrame:
        def __init__(self, data: bytes, sample_rate: int = 16000) -> None:
            self.data = memoryview(data)
            self.sample_rate = sample_rate

    class _LongCallerTurnStream:
        def __init__(self, _track) -> None:
            self._start = time.monotonic()

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0.03)
            elapsed = time.monotonic() - self._start
            # Speak continuously for ~75% of threshold (0.30 s), then go silent.
            pcm = loud_pcm if elapsed < threshold * 0.75 else silent_pcm
            return SimpleNamespace(frame=_FakeFrame(pcm))

        async def aclose(self) -> None:
            return None

    class _DelayedReplyConnector:
        is_agent_ready = True
        end_cause = "provider_ended:ended"
        call_id = "call_1"

        def __init__(self) -> None:
            self._start = time.monotonic()

        async def send_audio(self, _data: bytes, _rate: int) -> None:
            return None

        async def recv_audio(self):
            # Stay silent for ~110% of threshold from turn start (~35% after caller stops),
            # then speak and end cleanly.
            while time.monotonic() - self._start < threshold * 1.10:
                yield silent_pcm, 48000
                await asyncio.sleep(0.02)
            yield loud_pcm, 48000
            await asyncio.sleep(0.02)

        async def disconnect(self) -> None:
            return None

    class _FakeAudioSource:
        async def capture_frame(self, _frame) -> None:
            return None

        async def wait_for_playout(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(bridge_livekit.rtc, "AudioStream", _LongCallerTurnStream)

    async def run() -> str | None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="s" * 32,
            room_name="room",
            identity="bridge",
            connector=_DelayedReplyConnector(),
        )
        loop = asyncio.get_running_loop()
        bridge._track_future = loop.create_future()
        bridge._track_future.set_result(SimpleNamespace())
        bridge._room_disconnected = loop.create_future()
        bridge._audio_source = _FakeAudioSource()
        return await asyncio.wait_for(bridge.run(), timeout=3.0)

    assert asyncio.run(run()) == "provider_ended:ended"


def test_bridge_latches_only_the_simulator_identity_track(monkeypatch) -> None:
    class _FakeRemoteTrack:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeRoom:
        def __init__(self) -> None:
            self.handlers = {}
            self.remote_participants = {}
            self.local_participant = SimpleNamespace(publish_track=self._publish)

        async def _publish(self, *_args, **_kwargs) -> None:
            return None

        def on(self, event: str):
            def decorator(fn):
                self.handlers[event] = fn
                return fn

            return decorator

        async def connect(self, _url: str, _token: str) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    class _NoopConnector:
        call_id = "call_1"
        end_cause = None

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    monkeypatch.setattr(bridge_livekit.rtc, "RemoteAudioTrack", _FakeRemoteTrack)
    monkeypatch.setattr(bridge_livekit.rtc, "Room", _FakeRoom)
    monkeypatch.setattr(
        bridge_livekit.rtc,
        "AudioSource",
        lambda *_a, **_kw: SimpleNamespace(aclose=lambda: asyncio.sleep(0)),
    )
    monkeypatch.setattr(
        bridge_livekit.rtc.LocalAudioTrack,
        "create_audio_track",
        lambda *_a, **_kw: SimpleNamespace(),
    )

    other_track = _FakeRemoteTrack("other")
    sim_track = _FakeRemoteTrack("sim")
    mic = bridge_livekit.rtc.TrackSource.SOURCE_MICROPHONE
    other_participant = SimpleNamespace(
        identity="recorder-1",
        kind=bridge_livekit.rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        track_publications={
            "p1": SimpleNamespace(sid="TR_other", source=mic, track=other_track)
        },
    )
    sim_participant = SimpleNamespace(
        identity="simulator-1",
        kind=bridge_livekit.rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        track_publications={},
    )

    async def run() -> None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="s" * 32,
            room_name="room",
            identity="bridge",
            connector=_NoopConnector(),
            source_identity="simulator-1",
        )
        bridge._room.remote_participants = {"recorder-1": other_participant}
        await bridge.connect()
        assert bridge._track_future is not None
        assert not bridge._track_future.done()

        # Track from wrong participant must be ignored.
        bridge._room.handlers["track_subscribed"](
            other_track,
            SimpleNamespace(sid="TR_other_2", source=mic),
            other_participant,
        )
        assert not bridge._track_future.done()

        # Track from the simulator identity latches.
        bridge._room.handlers["track_subscribed"](
            sim_track,
            SimpleNamespace(sid="TR_sim", source=mic),
            sim_participant,
        )
        assert bridge._track_future.done()
        assert bridge._track_future.result() is sim_track
        await bridge.aclose()

    asyncio.run(run())


def test_bridge_relatches_after_republish(monkeypatch) -> None:
    class _FakeRemoteTrack:
        def __init__(self, frames: list[bytes], block_after: bool = False) -> None:
            self.frames = list(frames)
            self.block_after = block_after

    class _FakeFrame:
        def __init__(self, data: bytes) -> None:
            self.data = memoryview(data)
            self.sample_rate = 16000

    class _FakeAudioStream:
        def __init__(self, track: _FakeRemoteTrack) -> None:
            self._track = track
            self._idx = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._idx < len(self._track.frames):
                data = self._track.frames[self._idx]
                self._idx += 1
                await asyncio.sleep(0)
                return SimpleNamespace(frame=_FakeFrame(data))
            if self._track.block_after:
                await asyncio.Event().wait()
            raise StopAsyncIteration

        async def aclose(self) -> None:
            return None

    class _FakeRoom:
        def __init__(self) -> None:
            self.handlers = {}
            self.remote_participants = {}
            self.local_participant = SimpleNamespace(publish_track=self._publish)

        async def _publish(self, *_args, **_kwargs) -> None:
            return None

        def on(self, event: str):
            def decorator(fn):
                self.handlers[event] = fn
                return fn

            return decorator

        async def connect(self, _url: str, _token: str) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    sent: list[bytes] = []

    class _RecordingConnector:
        is_agent_ready = True
        call_id = "call_1"
        end_cause = None

        async def connect(self) -> None:
            return None

        async def send_audio(self, data: bytes, _rate: int) -> None:
            sent.append(data)

        async def disconnect(self) -> None:
            return None

    monkeypatch.setattr(bridge_livekit.rtc, "RemoteAudioTrack", _FakeRemoteTrack)
    monkeypatch.setattr(bridge_livekit.rtc, "AudioStream", _FakeAudioStream)
    monkeypatch.setattr(bridge_livekit.rtc, "Room", _FakeRoom)
    monkeypatch.setattr(
        bridge_livekit.rtc,
        "AudioSource",
        lambda *_a, **_kw: SimpleNamespace(aclose=lambda: asyncio.sleep(0)),
    )
    monkeypatch.setattr(
        bridge_livekit.rtc.LocalAudioTrack,
        "create_audio_track",
        lambda *_a, **_kw: SimpleNamespace(),
    )

    frame_one = (1111).to_bytes(2, "little", signed=True) * 40
    frame_two = (2222).to_bytes(2, "little", signed=True) * 40
    mic = bridge_livekit.rtc.TrackSource.SOURCE_MICROPHONE
    sim_participant = SimpleNamespace(
        identity="simulator-1",
        kind=bridge_livekit.rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        track_publications={},
    )
    track_one = _FakeRemoteTrack([frame_one], block_after=True)
    track_two = _FakeRemoteTrack([frame_two], block_after=False)

    monkeypatch.setattr(bridge_livekit, "TRACK_RELATCH_TIMEOUT_SECONDS", 0.1)

    async def run() -> None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="s" * 32,
            room_name="room",
            identity="bridge",
            connector=_RecordingConnector(),
            source_identity="simulator-1",
        )
        await bridge.connect()
        bridge._room.handlers["track_subscribed"](
            track_one,
            SimpleNamespace(sid="TR_1", source=mic),
            sim_participant,
        )
        task = asyncio.create_task(bridge._room_to_provider())
        while frame_one not in sent:
            await asyncio.sleep(0.01)

        # Unpublish track 1, then publish track 2 on the same simulator identity.
        bridge._room.handlers["track_unpublished"](
            SimpleNamespace(sid="TR_1", source=mic),
            sim_participant,
        )
        await asyncio.sleep(0.02)
        bridge._room.handlers["track_subscribed"](
            track_two,
            SimpleNamespace(sid="TR_2", source=mic),
            sim_participant,
        )
        await asyncio.wait_for(task, timeout=2.0)
        await bridge.aclose()

    asyncio.run(run())
    assert frame_one in sent
    assert frame_two in sent
    assert sent.index(frame_one) < sent.index(frame_two)


def test_bridge_relatches_when_stream_eos_arrives_before_track_unpublished(
    monkeypatch,
) -> None:
    class _FakeRemoteTrack:
        def __init__(self, frames: list[bytes]) -> None:
            self.frames = list(frames)

    class _FakeFrame:
        def __init__(self, data: bytes) -> None:
            self.data = memoryview(data)
            self.sample_rate = 16000

    class _FakeAudioStream:
        def __init__(self, track: _FakeRemoteTrack) -> None:
            self._track = track
            self._idx = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._idx < len(self._track.frames):
                data = self._track.frames[self._idx]
                self._idx += 1
                await asyncio.sleep(0)
                return SimpleNamespace(frame=_FakeFrame(data))
            raise StopAsyncIteration

        async def aclose(self) -> None:
            return None

    class _FakeRoom:
        def __init__(self) -> None:
            self.handlers = {}
            self.remote_participants = {}
            self.local_participant = SimpleNamespace(publish_track=self._publish)

        async def _publish(self, *_args, **_kwargs) -> None:
            return None

        def on(self, event: str):
            def decorator(fn):
                self.handlers[event] = fn
                return fn

            return decorator

        async def connect(self, _url: str, _token: str) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    sent: list[bytes] = []

    class _RecordingConnector:
        is_agent_ready = True
        call_id = "call_1"
        end_cause = None

        async def connect(self) -> None:
            return None

        async def send_audio(self, data: bytes, _rate: int) -> None:
            sent.append(data)

        async def disconnect(self) -> None:
            return None

    monkeypatch.setattr(bridge_livekit.rtc, "RemoteAudioTrack", _FakeRemoteTrack)
    monkeypatch.setattr(bridge_livekit.rtc, "AudioStream", _FakeAudioStream)
    monkeypatch.setattr(bridge_livekit.rtc, "Room", _FakeRoom)
    monkeypatch.setattr(
        bridge_livekit.rtc,
        "AudioSource",
        lambda *_a, **_kw: SimpleNamespace(aclose=lambda: asyncio.sleep(0)),
    )
    monkeypatch.setattr(
        bridge_livekit.rtc.LocalAudioTrack,
        "create_audio_track",
        lambda *_a, **_kw: SimpleNamespace(),
    )
    monkeypatch.setattr(bridge_livekit, "TRACK_RELATCH_TIMEOUT_SECONDS", 0.25)

    frame_one = (3333).to_bytes(2, "little", signed=True) * 40
    frame_two = (4444).to_bytes(2, "little", signed=True) * 40
    mic = bridge_livekit.rtc.TrackSource.SOURCE_MICROPHONE
    sim_participant = SimpleNamespace(
        identity="simulator-1",
        kind=bridge_livekit.rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        track_publications={},
    )
    # track_one hits StopAsyncIteration immediately after frame_one, BEFORE track_unpublished!
    track_one = _FakeRemoteTrack([frame_one])
    track_two = _FakeRemoteTrack([frame_two])

    async def run() -> None:
        bridge = bridge_livekit.LiveKitAudioBridge(
            url="ws://localhost",
            api_key="key",
            api_secret="s" * 32,
            room_name="room",
            identity="bridge",
            connector=_RecordingConnector(),
            source_identity="simulator-1",
        )
        await bridge.connect()
        bridge._room.handlers["track_subscribed"](
            track_one,
            SimpleNamespace(sid="TR_1", source=mic),
            sim_participant,
        )
        task = asyncio.create_task(bridge._room_to_provider())
        while frame_one not in sent:
            await asyncio.sleep(0.01)
        # Allow track_one's AudioStream to hit EOS before any track_unpublished arrives.
        await asyncio.sleep(0.03)
        assert not task.done(), "bridge exited on EOS before relatch window elapsed"

        # Now late track_unpublished + replacement track_subscribed arrive.
        bridge._room.handlers["track_unpublished"](
            SimpleNamespace(sid="TR_1", source=mic),
            sim_participant,
        )
        await asyncio.sleep(0.01)
        bridge._room.handlers["track_subscribed"](
            track_two,
            SimpleNamespace(sid="TR_2", source=mic),
            sim_participant,
        )
        await asyncio.wait_for(task, timeout=2.0)
        await bridge.aclose()

    asyncio.run(run())
    assert frame_one in sent
    assert frame_two in sent
    assert sent.index(frame_one) < sent.index(frame_two)


# --- Dileep's review of #302, 17 Nov ---------------------------------------


def test_tcp_relay_is_offered_before_udp_when_there_is_no_tls_relay() -> None:
    # aiortc keeps only the first TURN URL; on a network that blocks UDP the TCP relay is
    # the one that still works.
    servers = retell._ice_servers(
        [
            {
                "urls": "turn:t.example:3478?transport=udp",
                "username": "u",
                "credential": "c",
            },
            {
                "urls": "turn:t.example:3478?transport=tcp",
                "username": "u",
                "credential": "c",
            },
        ]
    )

    assert connection_kwargs(servers)["turn_transport"] == "tcp"
    assert connection_kwargs(servers)["turn_ssl"] is False


def test_tcp_relay_leads_udp_within_one_server_entry() -> None:
    (server,) = retell._ice_servers(
        [
            {
                "urls": [
                    "turn:t.example:3478?transport=udp",
                    "turn:t.example:3478?transport=tcp",
                    "turns:t.example:443?transport=tcp",
                ],
                "username": "u",
                "credential": "c",
            }
        ]
    )

    assert server.urls == [
        "turns:t.example:443?transport=tcp",
        "turn:t.example:3478?transport=tcp",
        "turn:t.example:3478?transport=udp",
    ]


@pytest.mark.parametrize(
    ("status", "logged"), [(401, True), (503, True), (204, False), (404, False)]
)
def test_a_refused_session_end_is_logged_with_its_status(
    monkeypatch, caplog, status, logged
):
    http, _, connector = _ready(monkeypatch)
    http.delete = lambda url, *, headers: (
        http.requests.append(("DELETE", url, headers, None)) or _Response(status)
    )
    caplog.set_level(logging.WARNING, logger=retell.logger.name)

    async def run():
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    assert any(request[0] == "DELETE" for request in http.requests)
    ended = [
        r
        for r in caplog.records
        if r.getMessage() == "retell_webcall_session_end_failed"
    ]
    assert bool(ended) is logged
    if logged:
        assert ended[0].status == status


class _NotJson(_Response):
    async def json(self):
        raise retell.aiohttp.ContentTypeError(None, (), message="text/html")


class _Refused:
    async def __aenter__(self):
        raise retell.aiohttp.ClientConnectorError(
            SimpleNamespace(ssl=None, host="api.retellai.com", port=443),
            OSError(61, "refused"),
        )

    async def __aexit__(self, *_args):
        return None


@pytest.mark.parametrize(
    ("responses", "code", "retryable"),
    [
        ([_NotJson(201)], "retell_webcall_response_invalid", False),
        # Refused or reset: the most common passing cause, so it is retried.
        ([_Refused()], "retell_webcall_create_failed", True),
        (
            [_Response(201, CALL), _NotJson(201)],
            "retell_webcall_session_response_invalid",
            False,
        ),
        ([_Response(201, CALL), _Refused()], "retell_webcall_session_failed", True),
    ],
)
def test_a_post_that_fails_without_a_status_is_still_coded(
    monkeypatch, responses, code, retryable
) -> None:
    http = _Http(responses)
    _install(monkeypatch, http, _PeerConnection())

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert exc.value.code == code
    assert exc.value.status is None
    assert exc.value.retryable is retryable
    assert http.closed


class _Raising:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self):
        raise self._error

    async def __aexit__(self, *_args):
        return None


# What aiohttp reads from a connection key when one of its connector errors is printed.
_HOST = SimpleNamespace(ssl=True, is_ssl=True, host="api.retellai.com", port=443)


@pytest.mark.parametrize(
    "error",
    [
        retell.aiohttp.ClientConnectorSSLError(
            _HOST, ssl.SSLError(1, "WRONG_VERSION_NUMBER")
        ),
        retell.aiohttp.ClientConnectorCertificateError(
            _HOST, ssl.CertificateError("certificate verify failed")
        ),
        retell.aiohttp.ServerFingerprintMismatch(b"a", b"b", "api.retellai.com", 443),
    ],
    ids=["tls", "certificate", "fingerprint"],
)
@pytest.mark.parametrize(
    ("answered", "code"),
    [
        ([], "retell_webcall_create_failed"),
        ([_Response(201, CALL)], "retell_webcall_session_failed"),
    ],
    ids=["create", "session"],
)
def test_a_tls_failure_is_not_retried(monkeypatch, answered, code, error) -> None:
    http = _Http([*answered, _Raising(error)])
    pc = _PeerConnection()
    _install(monkeypatch, http, pc)

    with pytest.raises(RetellWebCallError) as exc:
        asyncio.run(_connector().connect())

    assert exc.value.code == code
    assert exc.value.status is None
    assert exc.value.retryable is False
    assert exc.value.__cause__ is error
    assert str(error)
    assert [request[0] for request in http.requests].count("POST") == len(answered) + 1
    if answered:
        assert pc.closed
    assert http.closed


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (RetellWebCallError("retell_webcall_session_failed", 503), True),
        (RetellWebCallError("retell_webcall_session_failed", 502), True),
        (RetellWebCallError("retell_webcall_create_failed", 429), True),
        (RetellWebCallError("retell_webcall_create_timeout"), True),
        (RetellWebCallError("retell_webcall_create_failed", transient=True), True),
        (RetellWebCallError("retell_webcall_session_failed", transient=True), True),
        (RetellWebCallError("retell_webcall_create_failed", 422), False),
        (RetellWebCallError("retell_webcall_session_failed", 401), False),
        (RetellWebCallError("retell_webcall_response_invalid"), False),
        (RuntimeError("other provider"), False),
    ],
)
def test_a_bridge_start_failure_is_retryable_only_for_a_passing_cause(
    error, retryable
) -> None:
    from fi.simulate.simulation.engines.livekit import _web_bridge_start_failure

    assert getattr(error, "retryable", False) is retryable
    outcome = _web_bridge_start_failure(error)
    assert outcome.failure.code == "web_bridge_start_failed"
    assert outcome.failure.retryable is retryable


def test_the_retell_web_call_url_is_written_once() -> None:
    from pathlib import Path

    from fi.simulate.agent.definition import RETELL_WEB_CALL_URL, RetellTargetConfig

    assert retell.RETELL_API_URL is RETELL_WEB_CALL_URL
    assert str(RetellTargetConfig(agent_id="a").api_url) == RETELL_WEB_CALL_URL
    source = Path(retell.__file__).resolve().parents[3]
    copies = [
        path
        for path in source.rglob("*.py")
        if RETELL_WEB_CALL_URL in path.read_text(encoding="utf-8")
    ]
    assert [path.name for path in copies] == ["definition.py"]
