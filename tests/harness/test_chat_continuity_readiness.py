"""The two-turn session-continuity check and capability report, for each transport."""

from __future__ import annotations

import asyncio
import json

from _transport_echo_agents import (
    END_MARKER,
    FRAME_SPEC,
    http_agent,
    sse_agent,
    websocket_agent,
    write_process_agent,
)

from fi.alk.harness.chat_continuity import check_session_continuity
from fi.alk.harness.chat_readiness import probe_chat_ingress
from fi.alk.harness.chat_transport import create_endpoint_wrapper
from fi.alk.harness.contract import RuntimeInterface
from fi.simulate.agent.wrappers.process import ProcessAgentWrapper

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


def test_process_agent_keeps_the_conversation(tmp_path):
    result = _check(
        ProcessAgentWrapper(
            command=write_process_agent(tmp_path), end_marker=END_MARKER, timeout=10
        )
    )
    assert result["passed"] is True
    assert result["method"] == "recalled_fact"
    assert result["transport"] == "process"
    assert result["capabilities"] == {
        "start": "ok",
        "one_turn": "ok",
        "multi_turn": "ok",
        "streaming": "not_supported",
        "cancel": "ok",
    }


def test_process_agent_with_frames_reports_streaming(tmp_path):
    result = _check(
        ProcessAgentWrapper(
            command=write_process_agent(tmp_path) + ["frames"], frames=FRAME_SPEC, timeout=10
        )
    )
    assert result["passed"] is True
    assert result["capabilities"]["streaming"] == "ok"


def test_process_agent_that_never_replies_started_but_failed_its_turn(tmp_path):
    result = _check(
        ProcessAgentWrapper(
            command=write_process_agent(tmp_path) + ["hang"], end_marker=END_MARKER, timeout=0.5
        )
    )
    assert result["passed"] is False
    assert len(result["turns"]) == 1
    assert result["turns"][0]["timeout"] is True
    assert result["capabilities"]["start"] == "ok"
    assert result["capabilities"]["one_turn"] == "failed"
    assert result["capabilities"]["multi_turn"] == "not_checked"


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


def test_readiness_probe_records_continuity_and_capabilities(tmp_path):
    with http_agent() as url:
        base = url.removesuffix("/v1/chat/completions")
        asyncio.run(
            probe_chat_ingress(
                interface=RuntimeInterface(
                    kind="http", protocol="openai_chat", path="/v1/chat/completions", port=8080
                ),
                endpoint=base,
                authoring=tmp_path,
                candidate_hash="candidate",
                bundle_digest="bundle",
                secret_values={},
                redaction_values={},
                timeout=5,
                check_continuity=True,
            )
        )
    (receipt_path,) = (tmp_path / "generic-harness/chat-readiness").glob("*.json")
    receipt = json.loads(receipt_path.read_text())
    assert receipt["status"] == "passed"
    assert receipt["continuity"]["passed"] is True
    assert receipt["continuity"]["capabilities"]["multi_turn"] == "ok"


def test_readiness_probe_does_not_run_continuity_unless_asked(tmp_path):
    with http_agent() as url:
        asyncio.run(
            probe_chat_ingress(
                interface=RuntimeInterface(
                    kind="http", protocol="openai_chat", path="/v1/chat/completions", port=8080
                ),
                endpoint=url.removesuffix("/v1/chat/completions"),
                authoring=tmp_path,
                candidate_hash="candidate",
                bundle_digest="bundle",
                secret_values={},
                redaction_values={},
                timeout=5,
            )
        )
    (receipt_path,) = (tmp_path / "generic-harness/chat-readiness").glob("*.json")
    assert "continuity" not in json.loads(receipt_path.read_text())
