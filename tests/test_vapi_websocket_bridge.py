from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from fi.simulate.agent.definition import VapiTargetConfig
from fi.simulate.simulation.bridge import vapi
from fi.simulate.simulation.bridge.connector import ConnectorConfig
from fi.simulate.simulation.bridge.vapi import VapiWebSocketConnector


class _Response:
    status = 201

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self):
        return {
            "id": "call_web_123",
            "transport": {"websocketCallUrl": "wss://vapi.example/call"},
        }


class _WebSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        self._messages = iter(
            [
                SimpleNamespace(type=vapi.aiohttp.WSMsgType.BINARY, data=b"audio"),
                SimpleNamespace(type=vapi.aiohttp.WSMsgType.CLOSE, data=None),
            ]
        )
        return self

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _Session:
    closed = False

    def __init__(self) -> None:
        self.websocket = _WebSocket()
        self.request: dict[str, object] = {}

    def post(self, url, *, headers, json):
        self.request = {"url": url, "headers": headers, "json": json}
        return _Response()

    async def ws_connect(self, url):
        self.request["websocket_url"] = url
        return self.websocket

    async def close(self) -> None:
        self.closed = True


def test_vapi_websocket_connector_creates_and_streams_call(monkeypatch) -> None:
    session = _Session()
    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: session)
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="test-key",
            assistant_id="assistant_123",
            api_url="https://api.vapi.ai/call",
            first_message_mode="assistant-waits-for-user",
        )
    )

    async def run() -> list[tuple[bytes, int]]:
        await connector.connect()
        await connector.send_audio(b"\x00\x00" * 480, 48000)
        received = [item async for item in connector.recv_audio()]
        await connector.disconnect()
        return received

    received = asyncio.run(run())

    assert connector.call_id == "call_web_123"
    assert session.request["json"] == {
        "assistantId": "assistant_123",
        "transport": {
            "provider": "vapi.websocket",
            "audioFormat": {
                "format": "pcm_s16le",
                "container": "raw",
                "sampleRate": 16000,
            },
        },
        "assistantOverrides": {
            "firstMessageMode": "assistant-waits-for-user",
        },
    }
    assert session.request["websocket_url"] == "wss://vapi.example/call"
    assert len(session.websocket.sent[0]) < 960
    assert received == [(b"audio", 16000)]
    assert session.closed is True


def test_vapi_websocket_connector_uses_explicit_target(monkeypatch) -> None:
    monkeypatch.setenv("HEALTHCARE_VAPI_KEY", "test-key")

    connector = VapiWebSocketConnector.from_target(
        VapiTargetConfig(
            assistant_id="assistant_healthcare",
            api_base_url="https://vapi.healthcare.example",
            api_key_env="HEALTHCARE_VAPI_KEY",
        ),
        first_message_mode="assistant-waits-for-user",
    )

    assert connector._config.assistant_id == "assistant_healthcare"
    assert connector._config.api_key == "test-key"
    assert connector._config.api_url == "https://vapi.healthcare.example/call"
    assert connector._config.first_message_mode == "assistant-waits-for-user"


def test_vapi_websocket_connector_requires_credentials(monkeypatch) -> None:
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    monkeypatch.delenv("VAPI_ASSISTANT_ID", raising=False)

    with pytest.raises(ValueError, match="VAPI_API_KEY, VAPI_ASSISTANT_ID"):
        VapiWebSocketConnector.from_env()


def test_call_end_text_event_is_recognized() -> None:
    import json

    is_end = VapiWebSocketConnector._is_call_end_event
    assert is_end(json.dumps({"type": "hangup"}))
    assert is_end(json.dumps({"type": "call-ended"}))
    assert is_end(json.dumps({"type": "end-of-call-report"}))
    assert is_end(json.dumps({"type": "status-update", "status": "ended"}))
    assert not is_end(json.dumps({"type": "status-update", "status": "in-progress"}))
    assert not is_end(json.dumps({"type": "transcript", "text": "hi"}))
    assert not is_end("not json")
    assert not is_end(json.dumps(["hangup"]))


def test_recv_audio_stops_on_call_end_text_event() -> None:
    import json

    connector = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _EndedWS:
        closed = False

        def __aiter__(self):
            self._messages = iter(
                [
                    SimpleNamespace(
                        type=vapi.aiohttp.WSMsgType.BINARY, data=b"audio"
                    ),
                    SimpleNamespace(
                        type=vapi.aiohttp.WSMsgType.TEXT,
                        data=json.dumps({"type": "hangup"}),
                    ),
                    SimpleNamespace(
                        type=vapi.aiohttp.WSMsgType.BINARY, data=b"late"
                    ),
                ]
            )
            return self

        async def __anext__(self):
            try:
                return next(self._messages)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    connector._ws = _EndedWS()
    connector._connected = True

    async def collect():
        return [chunk async for chunk in connector.recv_audio()]

    chunks = asyncio.run(collect())

    assert chunks == [(b"audio", vapi.VAPI_SAMPLE_RATE)]
    assert connector.is_connected is False


def test_vapi_websocket_connect_enables_heartbeat(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _HeartbeatSession(_Session):
        async def ws_connect(self, url, *, heartbeat=None):
            captured["url"] = url
            captured["heartbeat"] = heartbeat
            return self.websocket

    session = _HeartbeatSession()
    monkeypatch.setattr(vapi.aiohttp, "ClientSession", lambda: session)
    connector = VapiWebSocketConnector(
        ConnectorConfig(
            api_key="test-key",
            assistant_id="assistant_123",
            api_url="https://api.vapi.ai/call",
        )
    )

    async def run() -> None:
        await connector.connect()
        await connector.disconnect()

    asyncio.run(run())

    assert captured["url"] == "wss://vapi.example/call"
    assert captured["heartbeat"] == vapi._WS_HEARTBEAT_SECONDS


def test_recv_audio_marks_media_closed_on_unexpected_close_or_eof() -> None:
    for messages in (
        [
            SimpleNamespace(type=vapi.aiohttp.WSMsgType.BINARY, data=b"audio"),
            SimpleNamespace(type=vapi.aiohttp.WSMsgType.CLOSE, data=1006),
        ],
        [
            SimpleNamespace(type=vapi.aiohttp.WSMsgType.BINARY, data=b"audio"),
        ],
    ):
        connector = VapiWebSocketConnector(
            ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
        )

        class _DropWS:
            closed = False
            close_code = 1006

            def __init__(self, items) -> None:
                self._items = items

            def __aiter__(self):
                self._iter = iter(self._items)
                return self

            async def __anext__(self):
                try:
                    return next(self._iter)
                except StopIteration as exc:
                    raise StopAsyncIteration from exc

        connector._ws = _DropWS(messages)
        connector._connected = True

        async def collect():
            return [chunk async for chunk in connector.recv_audio()]

        chunks = asyncio.run(collect())
        assert chunks == [(b"audio", vapi.VAPI_SAMPLE_RATE)]
        assert connector.is_connected is False
        assert connector.end_cause == "media_closed"


def test_recv_audio_marks_media_failed_on_ws_error_and_exception() -> None:
    connector_err = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _ErrorWS:
        closed = False

        def __aiter__(self):
            self._iter = iter(
                [SimpleNamespace(type=vapi.aiohttp.WSMsgType.ERROR, data=None)]
            )
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    connector_err._ws = _ErrorWS()
    connector_err._connected = True

    async def collect_err():
        return [chunk async for chunk in connector_err.recv_audio()]

    assert asyncio.run(collect_err()) == []
    assert connector_err.end_cause == "media_failed"

    connector_exc = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _RaisingWS:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise ConnectionResetError("peer reset")

    connector_exc._ws = _RaisingWS()
    connector_exc._connected = True

    async def collect_exc():
        return [chunk async for chunk in connector_exc.recv_audio()]

    assert asyncio.run(collect_exc()) == []
    assert connector_exc.end_cause == "media_failed"


def test_recv_audio_records_provider_ended_reason_and_send_error() -> None:
    import json

    connector = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _ReasonWS:
        closed = False

        def __aiter__(self):
            self._iter = iter(
                [
                    SimpleNamespace(
                        type=vapi.aiohttp.WSMsgType.TEXT,
                        data=json.dumps(
                            {
                                "type": "status-update",
                                "status": "ended",
                                "endedReason": "assistant-ended-call",
                            }
                        ),
                    ),
                ]
            )
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    connector._ws = _ReasonWS()
    connector._connected = True

    async def collect():
        return [chunk async for chunk in connector.recv_audio()]

    assert asyncio.run(collect()) == []
    assert connector.end_cause == "provider_ended:assistant-ended-call"

    send_connector = VapiWebSocketConnector(
        ConnectorConfig(api_key="k", assistant_id="a", api_url="https://api/call")
    )

    class _BrokenSendWS:
        closed = False

        async def send_bytes(self, _data: bytes) -> None:
            raise ConnectionResetError("socket broken")

    send_connector._ws = _BrokenSendWS()
    send_connector._connected = True
    asyncio.run(send_connector.send_audio(b"\x00\x00" * 160, 16000))
    assert send_connector.is_connected is False
    assert send_connector.end_cause == "media_failed"
