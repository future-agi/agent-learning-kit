"""A WebSocket agent that speaks its own frames, kept on one socket per conversation."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from _transport_echo_agents import FRAME_SPEC, websocket_agent
from pydantic import ValidationError

from fi.alk.harness.adaptation.profile import http_chat_profile
from fi.alk.harness.chat_transport import (
    create_chat_wrapper,
    create_endpoint_wrapper,
    endpoint_url_error,
    wrapper_type_for,
)
from fi.alk.harness.contract import RuntimeInterface
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.websocket import WebSocketAgentWrapper

TEMPLATE = {"type": "user", "text": "{{new_message_content}}", "session": "{{session_id}}"}


def _turn(text: str, index: int = 0) -> AgentInput:
    message = {"role": "user", "content": text}
    return AgentInput(
        thread_id="conversation-1", turn_index=index, messages=[message], new_message=message
    )


def _wrapper(url: str, **changes) -> WebSocketAgentWrapper:
    options = {
        "endpoint": url,
        "protocol": "json_template",
        "request_template": TEMPLATE,
        "frames": FRAME_SPEC,
        "session_path": "data.session",
        "timeout": 5,
    }
    options.update(changes)
    return WebSocketAgentWrapper(**options)


def test_one_socket_carries_the_whole_conversation_in_the_agents_frames():
    with websocket_agent() as (url, state):
        wrapper = _wrapper(url)

        async def converse():
            try:
                first = await wrapper.call(_turn("Remember FAGI-C0FFEE"))
                second = await wrapper.call(_turn("What was the code?", 1))
                return first, second
            finally:
                await wrapper.aclose()

        first, second = asyncio.run(converse())
    assert first.content.strip() == "Noted."
    assert second.content.strip() == "FAGI-C0FFEE"
    assert state["connections"] == 1
    assert wrapper.connects == 1
    assert state["requests"][0] == {
        "type": "user",
        "text": "Remember FAGI-C0FFEE",
        "session": "",
    }
    # The session id the agent sent on turn 1 goes back on turn 2.
    assert state["requests"][1]["session"] == "session-1"
    trace = second.metadata["external_agent"]
    assert trace["success"] is True
    assert trace["transport"] == "websocket"
    assert trace["session_id"] == "session-1"
    assert trace["reply_frames"] == 3
    assert first.metadata["external_agent"]["socket_opened"] is True
    assert trace["socket_opened"] is False


def test_response_path_reads_a_single_frame_reply():
    with websocket_agent() as (url, _state):
        wrapper = _wrapper(url, frames=None, response_path="data.text", session_path="")

        async def converse():
            try:
                return await wrapper.call(_turn("hello"))
            finally:
                await wrapper.aclose()

        response = asyncio.run(converse())
    # The session frame has no text and is skipped; the first frame with text is the reply.
    assert response.content == "echo: "


def test_a_reply_that_never_completes_times_out_and_is_not_reused():
    with websocket_agent(silent=True) as (url, _state):
        wrapper = _wrapper(url, timeout=0.5)
        started = time.monotonic()
        response = asyncio.run(wrapper.call(_turn("hello")))
        elapsed = time.monotonic() - started
    trace = response.metadata["external_agent"]
    assert elapsed < 5
    assert trace["success"] is False
    assert trace["timeout_error"] is True
    assert wrapper._socket is None


def test_cancel_closes_the_socket_and_records_it():
    with websocket_agent(silent=True) as (url, _state):
        wrapper = _wrapper(url, timeout=30)

        async def converse():
            task = asyncio.create_task(wrapper.call(_turn("hello")))
            await asyncio.sleep(0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(converse())
    assert wrapper.cancelled is True
    assert wrapper._socket is None


def test_platform_format_is_unchanged_and_mapping_needs_a_template():
    with pytest.raises(ValueError, match="requires protocol json_template"):
        WebSocketAgentWrapper(endpoint="ws://agent/ws", frames=FRAME_SPEC)
    with pytest.raises(ValueError, match="requires a request_template"):
        WebSocketAgentWrapper(endpoint="ws://agent/ws", protocol="json_template")
    assert WebSocketAgentWrapper(endpoint="ws://agent/ws").persistent is False


def test_contract_accepts_a_custom_websocket_interface():
    interface = RuntimeInterface(
        kind="websocket",
        protocol="json_template",
        port=8000,
        path="/chat",
        request_template=TEMPLATE,
        frames=FRAME_SPEC,
        session_path="data.session",
    )
    assert wrapper_type_for(interface) is WebSocketAgentWrapper
    wrapper = create_chat_wrapper(interface, "ws://127.0.0.1:8000")
    assert isinstance(wrapper, WebSocketAgentWrapper)
    assert wrapper.endpoint == "ws://127.0.0.1:8000/chat"
    assert wrapper.protocol == "json_template"
    assert wrapper.persistent is True
    assert wrapper.frames is not None
    with pytest.raises(ValidationError, match="requires_request_template"):
        RuntimeInterface(kind="websocket", protocol="json_template", port=8000, path="/chat")
    with pytest.raises(ValidationError, match="runtime_session_path_requires_websocket"):
        RuntimeInterface(kind="websocket", port=8000, path="/chat", session_path="data.id")


def test_connected_endpoint_picks_its_wrapper_by_transport():
    config = {
        "url": "wss://agent.example.com/chat",
        "transport": "websocket",
        "request_template": TEMPLATE,
        "frames": FRAME_SPEC,
    }
    wrapper = create_endpoint_wrapper(config, timeout=5, api_key="key")
    assert isinstance(wrapper, WebSocketAgentWrapper)
    assert wrapper.api_key == "key"
    assert "Authorization" not in wrapper.headers
    assert wrapper._request_headers()["Authorization"] == "Bearer key"
    assert endpoint_url_error({**config, "url": "https://agent.example.com"}) == (
        "websocket_url_invalid"
    )
    assert endpoint_url_error({"url": "wss://agent", "transport": "http"}) == (
        "http_url_invalid"
    )
    assert endpoint_url_error({"transport": "process"}) == (
        "process_transport_requires_uploaded_code"
    )
    with pytest.raises(ValueError, match="process_transport_requires_uploaded_code"):
        create_endpoint_wrapper({"transport": "process"}, timeout=5)


def test_profile_names_a_non_http_transport_and_keeps_http_unchanged():
    http = http_chat_profile({"url": "https://agent.example.com/chat"})
    assert "transport" not in http
    websocket = http_chat_profile({"url": "wss://agent.example.com/chat", "transport": "websocket"})
    assert websocket["transport"] == "websocket"
    assert websocket["url"] == "wss://agent.example.com/chat"
    with pytest.raises(ValueError, match="ws:// or wss://"):
        http_chat_profile({"url": "https://agent.example.com", "transport": "websocket"})
    # The runner's aliases resolve the same way here.
    assert http_chat_profile({"url": "wss://agent.example.com/chat", "transport": "wss"}) == (
        websocket
    )
    assert http_chat_profile({"url": "https://agent.example.com/chat", "transport": "https"}) == (
        http
    )
    # A transport value the profile never read before is still read as plain HTTP.
    for ignored in ("process", "carrier-pigeon"):
        assert http_chat_profile(
            {"url": "https://agent.example.com/chat", "transport": ignored}
        ) == http


def test_bearer_from_the_connection_is_recorded_as_bearer_auth():
    with websocket_agent() as (url, _state):
        wrapper = create_endpoint_wrapper(
            {"url": url, "transport": "websocket", "request_template": TEMPLATE, "frames": FRAME_SPEC},
            timeout=5,
            api_key="key",
        )

        async def converse():
            try:
                return await wrapper.call(_turn("hello"))
            finally:
                await wrapper.aclose()

        response = asyncio.run(converse())
    trace = response.metadata["external_agent"]
    assert trace["success"] is True
    assert trace["auth"]["mode"] == "bearer"
    assert "authorization" in [name.lower() for name in trace["request_header_names"]]


def test_frames_are_validated_like_sse_rules():
    with pytest.raises(ValidationError):
        WebSocketAgentWrapper(
            endpoint="ws://agent/ws",
            protocol="json_template",
            request_template=TEMPLATE,
            frames={"completion": {"path": "data.type", "values": ["done"]}, "text": []},
        )
    assert json.loads(json.dumps(FRAME_SPEC)) == FRAME_SPEC
