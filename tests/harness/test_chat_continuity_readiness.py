"""The two-turn session-continuity check and capability report, for each transport."""

from __future__ import annotations

import asyncio

from _transport_echo_agents import (
    END_MARKER,
    FRAME_SPEC,
    http_agent,
    sse_agent,
    websocket_agent,
    write_process_agent,
)

from test_process_transport import _start_bridge

from fi.alk.harness.chat_continuity import check_session_continuity
from fi.alk.harness.chat_transport import create_chat_wrapper, create_endpoint_wrapper
from fi.alk.harness.contract import RuntimeInterface
from fi.simulate.agent.wrapper import AgentResponse

SSE_SPEC = {
    "completion": {"path": "data.type", "values": ["done"]},
    "text": [
        {"mode": "delta", "path": "data.text", "when": {"path": "data.type", "values": ["delta"]}}
    ],
}
WS_TEMPLATE = {"type": "user", "text": "{{new_message_content}}", "session": "{{session_id}}"}


def _check(wrapper):
    async def run():
        try:
            return await check_session_continuity(wrapper)
        finally:
            await getattr(wrapper, "aclose", _noop)()

    return asyncio.run(run())


async def _noop():
    return None


def test_persistent_command_behind_the_bridge_keeps_the_conversation(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path),
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
    )
    interface = RuntimeInterface(kind="command", mode="persistent", end_marker=END_MARKER)
    try:
        result = _check(
            create_chat_wrapper(
                interface, f"http://127.0.0.1:{server.server_address[1]}", timeout=10
            )
        )
    finally:
        for session in list(namespace["_SESSIONS"].values()):
            session.close()
        server.shutdown()
        server.server_close()
    assert result["passed"] is True
    assert result["method"] == "recalled_fact"
    assert result["capabilities"]["one_turn"] == "ok"
    assert result["capabilities"]["multi_turn"] == "ok"


class _EchoesOurThreadId:
    """An agent with no memory that echoes back the thread id it was sent."""

    async def call(self, payload):
        return AgentResponse(
            content="I do not know.", metadata={"thread_id": payload.thread_id}
        )


def test_echoing_the_thread_id_we_sent_is_not_a_kept_session():
    result = asyncio.run(check_session_continuity(_EchoesOurThreadId(), check_cancel=False))
    assert result["passed"] is False
    assert result["method"] is None


def test_custom_websocket_agent_keeps_the_conversation():
    with websocket_agent() as (url, state):
        result = _check(
            create_endpoint_wrapper(
                {
                    "url": url,
                    "transport": "websocket",
                    "request_template": WS_TEMPLATE,
                    "frames": FRAME_SPEC,
                },
                timeout=5,
            )
        )
    assert result["passed"] is True
    assert result["method"] == "recalled_fact"
    assert result["transport"] == "websocket"
    assert state["connections"] == 1
    assert result["capabilities"]["streaming"] == "ok"
    assert result["capabilities"]["cancel"] == "ok"


def test_echoed_session_id_counts_as_the_same_conversation():
    with websocket_agent(forgetful=True) as (url, _state):
        result = _check(
            create_endpoint_wrapper(
                {
                    "url": url,
                    "transport": "websocket",
                    "request_template": WS_TEMPLATE,
                    "frames": FRAME_SPEC,
                    "session_path": "data.session",
                },
                timeout=5,
            )
        )
    assert result["passed"] is True
    assert result["method"] == "session_id"


def test_sse_agent_keeps_the_conversation_by_its_id():
    with sse_agent() as url:
        result = _check(
            create_endpoint_wrapper(
                {
                    "url": url,
                    "transport": "sse",
                    "request_template": {
                        "conversation_id": "{{thread_id}}",
                        "text": "{{new_message_content}}",
                    },
                    "sse": SSE_SPEC,
                },
                timeout=5,
            )
        )
    assert result["passed"] is True
    assert result["transport"] == "sse"
    assert result["capabilities"]["streaming"] == "ok"
    assert result["capabilities"]["cancel"] == "not_supported"


def test_http_agent_keeps_the_conversation_from_its_history():
    with http_agent() as url:
        result = _check(create_endpoint_wrapper({"url": url}, timeout=5))
    assert result["passed"] is True
    assert result["transport"] == "http"
    assert result["capabilities"]["streaming"] == "not_supported"


def test_agent_that_forgets_turn_one_fails_multi_turn():
    with http_agent(stateless=True) as url:
        result = _check(create_endpoint_wrapper({"url": url}, timeout=5))
    assert result["passed"] is False
    assert result["method"] is None
    assert result["capabilities"]["one_turn"] == "ok"
    assert result["capabilities"]["multi_turn"] == "failed"


def test_unreachable_agent_fails_to_start():
    result = _check(
        create_endpoint_wrapper({"url": "http://127.0.0.1:9/v1/chat/completions"}, timeout=2)
    )
    assert result["passed"] is False
    assert result["capabilities"]["start"] == "failed"
