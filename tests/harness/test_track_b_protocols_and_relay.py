"""Unit tests for Track B2: policy_protocols codecs, ChatStream, and PolicyRelay v2."""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness.policy_protocols import (
    CHAT_CODEC,
    GENAI_CODEC,
    MESSAGES_CODEC,
    RESPONSES_CODEC,
    ChatResult,
    ChatStream,
    ChatToolCall,
    ToolArgs,
    UnsupportedFeatureError,
    codec_for,
)
from fi.alk.harness.policy_relay import (
    CALL_SEQ_HEADER,
    EPISODE_HEADER,
    CallLimits,
    PolicyRelay,
    is_unsupported_policy_sdk_env,
    strip_non_policy_llm_env,
)

TRAINER_KEY = "sk-trainer-canary-trackb-987654321"


# ---------------------------------------------------------------------------
# ChatStream tests
# ---------------------------------------------------------------------------


def test_chat_stream_prompt_ids_on_any_chunk_and_empty_delta_tokens() -> None:
    for prompt_pos in ("first", "middle", "last"):
        stream = ChatStream()
        c0: dict[str, Any] = {
            "id": "chatcmpl-1",
            "model": "qwen-test",
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "Hello "},
                    "token_ids": [101],
                    "logprobs": {"content": [{"logprob": -0.1}]},
                }
            ],
        }
        # Empty delta chunk that carries token_ids (vLLM emits these!)
        c1: dict[str, Any] = {
            "id": "chatcmpl-1",
            "model": "qwen-test",
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "token_ids": [102],
                    "logprobs": {"content": [{"logprob": -0.2}]},
                }
            ],
        }
        c2: dict[str, Any] = {
            "id": "chatcmpl-1",
            "model": "qwen-test",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "世界"},
                    "token_ids": [103],
                    "logprobs": {"content": [{"logprob": -0.3}]},
                    "finish_reason": "stop",
                }
            ],
        }
        if prompt_pos == "first":
            c0["prompt_token_ids"] = [1, 2, 3]
        elif prompt_pos == "middle":
            c1["prompt_token_ids"] = [1, 2, 3]
        else:
            c2["prompt_token_ids"] = [1, 2, 3]

        raw = (
            b"".join(
                f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode()
                for c in (c0, c1, c2)
            )
            + b"data: [DONE]\n\n"
        )
        # Feed 1 byte at a time so multi-byte UTF-8 ("世界") is split across chunk boundaries!
        for idx in range(len(raw)):
            stream.feed(raw[idx : idx + 1])
        stream.finish()

        assert stream.complete is True
        res = stream.result()
        assert res.content == "Hello 世界"
        assert res.prompt_token_ids == (1, 2, 3)
        assert res.completion_token_ids == (101, 102, 103)
        assert res.logprobs == (-0.1, -0.2, -0.3)
        assert res.finish_reason == "stop"


def test_chat_stream_incomplete_without_done_or_finish_reason() -> None:
    s1 = ChatStream()
    chunk = {
        "id": "c1",
        "model": "m",
        "choices": [
            {"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}
        ],
    }
    s1.feed(f"data: {json.dumps(chunk)}\n\n".encode())
    s1.finish()
    assert s1.complete is False  # missing [DONE]

    s2 = ChatStream()
    chunk2 = {
        "id": "c2",
        "model": "m",
        "choices": [{"index": 0, "delta": {"content": "hi"}}],
    }
    s2.feed(f"data: {json.dumps(chunk2)}\n\ndata: [DONE]\n\n".encode())
    s2.finish()
    assert s2.complete is False  # missing finish_reason


def test_chat_stream_accumulates_reasoning_and_piecewise_tool_calls() -> None:
    stream = ChatStream()
    chunks = [
        {
            "id": "cmpl-tc",
            "model": "qwen",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "reasoning_content": "Let me think.",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {"name": "read", "arguments": '{"pa'},
                            }
                        ],
                    },
                }
            ],
        },
        {
            "id": "cmpl-tc",
            "model": "qwen",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": 'th": "a.py"}'},
                            },
                            {
                                "index": 1,
                                "id": "call_2",
                                "function": {"name": "bash", "arguments": '{"cmd": "ls"}'},
                            },
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        },
    ]
    for c in chunks:
        stream.feed(f"data: {json.dumps(c)}\n\n".encode())
    stream.feed(b"data: [DONE]\n\n")
    stream.finish()

    res = stream.result()
    assert stream.complete is True
    assert res.reasoning == "Let me think."
    assert len(res.tool_calls) == 2
    assert res.tool_calls[0] == ChatToolCall("call_1", "read", '{"path": "a.py"}')
    assert res.tool_calls[1] == ChatToolCall("call_2", "bash", '{"cmd": "ls"}')
    assert res.finish_reason == "tool_calls"


# ---------------------------------------------------------------------------
# Protocol codecs (§3.3 translation rules)
# ---------------------------------------------------------------------------


def test_codec_for_routes() -> None:
    assert codec_for("/v1/chat/completions") is CHAT_CODEC
    assert codec_for("/v1/messages") is MESSAGES_CODEC
    assert codec_for("/v1/messages?beta=true") is MESSAGES_CODEC
    assert codec_for("/v1/responses") is RESPONSES_CODEC
    assert codec_for("/v1beta/models/gemini-2.5-pro:generateContent") is GENAI_CODEC
    assert codec_for("/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse") is GENAI_CODEC
    assert codec_for("/v1/embeddings") is None


def test_messages_codec_rules_prefix_preservation_and_server_tools() -> None:
    tool_args = ToolArgs()
    # Suppose model previously emitted raw arguments with specific key order & whitespace
    raw_args = '{ "b" : 2, "a" : 1 }'
    tool_args.remember("toolu_1", raw_args)

    req = {
        "model": "claude-sonnet",
        "max_tokens": 1024,
        "stream": True,
        "system": [
            {"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}}
        ],
        "thinking": {"type": "enabled", "budget_tokens": 1000},
        "metadata": {"user_id": "u1"},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Fix bug", "cache_control": {"type": "ephemeral"}}]},
            {"role": "system", "content": "Mid-conversation system reminder"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Inspecting file"},
                    {"type": "text", "text": "Calling bash"},
                    {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {"a": 1, "b": 2}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}
                ],
            },
        ],
        "tools": [
            {
                "name": "bash",
                "description": "Run shell",
                "strict": True,
                "cache_control": {"type": "ephemeral"},
                "input_schema": {"type": "object", "properties": {"cmd": {"type": "string"}}},
            },
            {"type": "web_search_20250305", "name": "web_search"},
            {"type": "web_fetch_20250910", "name": "web_fetch"},
            {"type": "code_execution_20250522", "name": "code_execution"},
        ],
        "tool_choice": {"type": "tool", "name": "bash"},
    }
    chat_call = MESSAGES_CODEC.to_chat(req, tool_args)
    assert chat_call.wants_stream is True
    # S4: server tools dropped and recorded
    assert set(chat_call.dropped_tools) == {
        "web_search_20250305",
        "web_fetch_20250910",
        "code_execution_20250522",
    }
    payload = chat_call.payload
    assert "thinking" not in payload
    assert "metadata" not in payload
    assert "cache_control" not in json.dumps(payload)

    msgs = payload["messages"]
    assert msgs[0] == {"role": "system", "content": "You are helpful."}
    assert msgs[1] == {"role": "user", "content": "Fix bug"}
    # Mid-conversation system stays in place as user
    assert msgs[2] == {"role": "user", "content": "Mid-conversation system reminder"}
    # Reasoning restored and raw tool-call argument string restored verbatim!
    assert msgs[3]["role"] == "assistant"
    assert msgs[3]["reasoning_content"] == "Inspecting file"
    assert msgs[3]["tool_calls"][0]["function"]["arguments"] == raw_args
    assert msgs[4] == {"role": "tool", "tool_call_id": "toolu_1", "content": "ok"}

    # Function tools converted & strict removed
    assert len(payload["tools"]) == 1
    assert "strict" not in payload["tools"][0]["function"]
    assert payload["tool_choice"] == {"type": "function", "function": {"name": "bash"}}

    # Response conversion (JSON & SSE) + finish reasons
    res = ChatResult(
        id="c1",
        model="qwen",
        content="Running it",
        reasoning="Step 1",
        tool_calls=(ChatToolCall("toolu_2", "bash", '{"cmd":"ls"}'),),
        finish_reason="tool_calls",
    )
    msg_json = MESSAGES_CODEC.to_json(res, "claude-sonnet")
    assert msg_json["stop_reason"] == "tool_use"
    assert msg_json["content"][0]["type"] == "thinking"
    assert msg_json["content"][2]["type"] == "tool_use"
    events = b"".join(MESSAGES_CODEC.to_events(res, "claude-sonnet")).decode("utf-8")
    assert "event: message_start" in events
    assert "thinking_delta" in events
    assert "input_json_delta" in events
    assert "event: message_stop" in events

    res_len = ChatResult(id="c2", model="qwen", content="cut", finish_reason="length")
    assert MESSAGES_CODEC.to_json(res_len, "claude-sonnet")["stop_reason"] == "max_tokens"


def test_responses_codec_developer_merge_custom_tools_and_unsupported_features() -> None:
    tool_args = ToolArgs()
    req = {
        "model": "gpt-5-codex",
        "instructions": "Base instructions.",
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "input": [
            {"role": "developer", "content": "Dev rule 1"},
            {"role": "user", "content": "Edit main.py"},
            {"role": "developer", "content": "Late dev note"},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Plan patch"}]},
            {
                "type": "custom_tool_call",
                "call_id": "ct_1",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** End Patch",
            },
            {
                "type": "custom_tool_call_output",
                "call_id": "ct_1",
                "output": "Patched",
            },
        ],
        "tools": [
            {"type": "custom", "name": "apply_patch", "description": "Apply freeform patch"},
            {"type": "namespace", "name": "multi_agent_v1"},
            {"type": "web_search"},
            {"type": "local_shell"},
            {
                "type": "function",
                "name": "shell",
                "strict": True,
                "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
            },
        ],
    }
    chat_call = RESPONSES_CODEC.to_chat(req, tool_args)
    assert "apply_patch" in chat_call.custom_tool_names
    assert set(chat_call.dropped_tools) == {"multi_agent_v1", "web_search", "local_shell"}
    msgs = chat_call.payload["messages"]
    # Leading instructions + developer merged into one system message; later developer -> user in place
    assert msgs[0] == {"role": "system", "content": "Base instructions.\n\nDev rule 1"}
    assert msgs[1] == {"role": "user", "content": "Edit main.py"}
    assert msgs[2] == {"role": "user", "content": "Late dev note"}
    assert msgs[3]["role"] == "assistant"
    assert msgs[3]["reasoning_content"] == "Plan patch"
    assert msgs[3]["tool_calls"][0]["function"]["name"] == "apply_patch"
    assert msgs[4] == {"role": "tool", "tool_call_id": "ct_1", "content": "Patched"}

    # Reply maps custom tool call back to custom_tool_call
    res = ChatResult(
        id="resp_1",
        model="qwen",
        content="",
        reasoning="Checking patch",
        tool_calls=(
            ChatToolCall("ct_2", "apply_patch", '{"input": "*** Begin Patch"}'),
            ChatToolCall("fc_1", "shell", '{"cmd": "pytest"}'),
        ),
        finish_reason="tool_calls",
        custom_tool_names=chat_call.custom_tool_names,
    )
    out = RESPONSES_CODEC.to_json(res, "gpt-5-codex")
    assert out["status"] == "completed"
    types = [item["type"] for item in out["output"]]
    assert types == ["reasoning", "custom_tool_call", "function_call"]
    assert out["output"][1]["input"] == "*** Begin Patch"

    ev_text = b"".join(RESPONSES_CODEC.to_events(res, "gpt-5-codex")).decode("utf-8")
    assert "response.custom_tool_call_input.done" in ev_text
    assert "response.function_call_arguments.done" in ev_text
    assert "response.completed" in ev_text

    # Length -> incomplete
    inc = RESPONSES_CODEC.to_json(
        ChatResult(id="r2", model="qwen", content="partial", finish_reason="length"),
        "gpt-5-codex",
    )
    assert inc["status"] == "incomplete"

    # Unsupported features raise 400 unsupported_feature
    with pytest.raises(UnsupportedFeatureError) as exc1:
        RESPONSES_CODEC.to_chat({"previous_response_id": "resp_prev", "input": "hi"}, tool_args)
    assert exc1.value.status == 400 and exc1.value.code == "unsupported_feature"

    with pytest.raises(UnsupportedFeatureError):
        RESPONSES_CODEC.to_chat(
            {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": "x"}]}]},
            tool_args,
        )
    with pytest.raises(UnsupportedFeatureError):
        MESSAGES_CODEC.to_chat(
            {"messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}]},
            tool_args,
        )


def test_genai_codec_round_trip() -> None:
    tool_args = ToolArgs()
    req = {
        "model": "gemini-2.5-pro",
        "systemInstruction": {"parts": [{"text": "System prompt"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "List files"}]},
            {
                "role": "model",
                "parts": [
                    {"text": "Thinking...", "thought": True},
                    {"functionCall": {"name": "ls", "args": {"dir": "."}}},
                ],
            },
            {
                "role": "user",
                "parts": [{"functionResponse": {"name": "ls", "response": {"files": ["a.py"]}}}],
            },
        ],
        "tools": [
            {"googleSearch": {}},
            {"functionDeclarations": [{"name": "ls", "parameters": {"type": "object"}}]},
        ],
    }
    chat_call = GENAI_CODEC.to_chat(req, tool_args)
    assert chat_call.dropped_tools == ("googleSearch",)
    assert chat_call.payload["messages"][0] == {"role": "system", "content": "System prompt"}
    assert chat_call.payload["messages"][2]["reasoning_content"] == "Thinking..."
    res = ChatResult(
        id="g1",
        model="qwen",
        content="Found a.py",
        reasoning="Done",
        finish_reason="stop",
    )
    g_json = GENAI_CODEC.to_json(res, "gemini-2.5-pro")
    assert g_json["candidates"][0]["finishReason"] == "STOP"
    assert g_json["candidates"][0]["content"]["parts"][0] == {"text": "Done", "thought": True}

    with pytest.raises(UnsupportedFeatureError):
        GENAI_CODEC.to_chat(
            {"contents": [{"role": "user", "parts": [{"inlineData": {"mimeType": "image/png", "data": "AA=="}}]}]},
            tool_args,
        )


# ---------------------------------------------------------------------------
# PolicyRelay v2 end-to-end tests
# ---------------------------------------------------------------------------


class _FakeTrainerChat:
    def __init__(self, *, delay_s: float = 0.0, echo_error: str | None = None) -> None:
        self.seen: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._delay_s = delay_s
        self._echo_error = echo_error
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw.decode("utf-8"))
                with outer._lock:
                    outer.seen.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                        }
                    )
                if outer._delay_s > 0:
                    time.sleep(outer._delay_s)
                if outer._echo_error is not None:
                    err = json.dumps({"error": outer._echo_error}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if self.path.endswith("/embeddings"):
                    emb = json.dumps({"data": [{"embedding": [0.1, 0.2]}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(emb)))
                    self.end_headers()
                    self.wfile.write(emb)
                    return

                if body.get("stream"):
                    chunks = [
                        {
                            "id": "cmpl-stream-1",
                            "model": body.get("model") or "qwen-served",
                            "prompt_token_ids": [1, 2],
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "content": "Checking",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "tc_1",
                                                "function": {
                                                    "name": "bash",
                                                    "arguments": '{"cmd":"ls"}',
                                                },
                                            }
                                        ],
                                    },
                                    "token_ids": [10, 11],
                                    "logprobs": {"content": [{"logprob": -0.1}, {"logprob": -0.2}]},
                                    "finish_reason": "tool_calls",
                                }
                            ],
                        }
                    ]
                    payload = (
                        b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks)
                        + b"data: [DONE]\n\n"
                    )
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("content-length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                resp = {
                    "id": "cmpl-1",
                    "model": body.get("model") or "qwen-served",
                    "prompt_token_ids": [1, 2],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Done",
                                "tool_calls": [
                                    {
                                        "id": "tc_1",
                                        "type": "function",
                                        "function": {"name": "bash", "arguments": '{"cmd":"ls"}'},
                                    }
                                ],
                            },
                            "token_ids": [10],
                            "logprobs": {"content": [{"logprob": -0.1}]},
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _http_req(
    root_url: str,
    method: str,
    path: str,
    *,
    body: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, bytes]:
    host_port = root_url.split("://", 1)[1]
    host, port_str = host_port.split(":")
    conn = http.client.HTTPConnection(host, int(port_str), timeout=5)
    req_headers = dict(headers or {})
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=raw if body is not None else None, headers=req_headers)
    resp = conn.getresponse()
    data = resp.read()
    status = resp.status
    conn.close()
    return status, data


def test_policy_relay_v2_auth_headers_d9_urls_and_protocols(tmp_path: Path) -> None:
    call_file = tmp_path / "call_id"
    call_file.write_text("ep-proto\n1\n", encoding="utf-8")
    trainer = _FakeTrainerChat()
    relay = PolicyRelay(
        trainer.url,
        TRAINER_KEY,
        call_file,
        timeout=5,
        served_model="qwen-served",
        translate_responses=True,
    )
    try:
        cli_env = relay.cli_environment()
        # D9 fix: Anthropic and Google Gemini base URLs have NO /v1 suffix
        assert cli_env["OPENAI_BASE_URL"].endswith("/v1")
        assert not cli_env["ANTHROPIC_BASE_URL"].endswith("/v1")
        assert not cli_env["GOOGLE_GEMINI_BASE_URL"].endswith("/v1")
        assert TRAINER_KEY not in json.dumps(cli_env)

        env_with_aliases = relay.environment(["ANTHROPIC_BASE_URL", "GOOGLE_GEMINI_BASE_URL"])
        assert not env_with_aliases["ANTHROPIC_BASE_URL"].endswith("/v1")
        assert not env_with_aliases["GOOGLE_GEMINI_BASE_URL"].endswith("/v1")

        token = cli_env["OPENAI_API_KEY"]

        # Wrong token -> 401
        st, _ = _http_req(
            relay.root_url,
            "POST",
            "/v1/messages",
            body={"model": "c", "messages": [{"role": "user", "content": "hi"}]},
            headers={"x-api-key": "wrong"},
        )
        assert st == 401

        # Local routes: HEAD /, GET /v1/models, POST /v1/messages/count_tokens (uncounted)
        assert _http_req(relay.root_url, "HEAD", "/")[0] == 200
        st, models_raw = _http_req(
            relay.root_url, "GET", "/v1/models", headers={"Authorization": f"Bearer {token}"}
        )
        assert st == 200 and json.loads(models_raw)["data"][0]["id"] == "qwen-served"
        st, ct_raw = _http_req(
            relay.root_url,
            "POST",
            "/v1/messages/count_tokens",
            body={"messages": [{"role": "user", "content": "hello world"}]},
            headers={"x-api-key": token},
        )
        assert st == 200 and json.loads(ct_raw)["input_tokens"] >= 1
        assert trainer.seen == []
        assert relay.calls("ep-proto", "1") == 0

        # 1. Anthropic Messages via x-api-key (with ?beta=true and stream=True)
        st, msg_sse = _http_req(
            relay.root_url,
            "POST",
            "/v1/messages?beta=true",
            body={
                "model": "claude-sonnet",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "web_search_20250305", "name": "web_search"}],
            },
            headers={"x-api-key": token, "x-cli-extra": "must-not-forward"},
        )
        assert st == 200
        assert b"event: message_start" in msg_sse
        assert b"event: message_stop" in msg_sse
        last_up = trainer.seen[-1]
        assert last_up["path"] == "/v1/chat/completions"
        assert "x-api-key" not in last_up["headers"]
        assert "x-cli-extra" not in last_up["headers"]
        assert last_up["headers"]["authorization"] == f"Bearer {TRAINER_KEY}"
        assert last_up["headers"][EPISODE_HEADER.lower()] == "ep-proto"
        assert last_up["headers"][CALL_SEQ_HEADER.lower()] == "1"

        # 2. OpenAI Responses via Bearer (JSON)
        st, resp_raw = _http_req(
            relay.root_url,
            "POST",
            "/v1/responses",
            body={"model": "codex", "input": "run ls"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert st == 200
        resp_obj = json.loads(resp_raw)
        assert resp_obj["object"] == "response"
        assert any(it["type"] == "function_call" for it in resp_obj["output"])

        # 3. Google GenAI via x-goog-api-key
        st, genai_raw = _http_req(
            relay.root_url,
            "POST",
            "/v1beta/models/gemini-2.5-pro:generateContent",
            body={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            headers={"x-goog-api-key": token},
        )
        assert st == 200
        assert "candidates" in json.loads(genai_raw)
        assert "x-goog-api-key" not in trainer.seen[-1]["headers"]

        # 4. Embeddings NOT counted (D11 fix)
        st, _ = _http_req(
            relay.root_url,
            "POST",
            "/v1/embeddings",
            body={"model": "emb", "input": "abc"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert st == 200
        assert relay.calls("ep-proto", "1") == 3
        assert relay.attempted_calls("ep-proto", "1") == 3

        ledger = relay.ledger("ep-proto", "1")
        assert len(ledger) == 3
        assert [c.protocol for c in ledger] == ["messages", "responses", "genai"]
        assert all(c.tool_calls == 1 and c.complete for c in ledger)
        assert ledger[0].dropped_tools == ("web_search_20250305",)
    finally:
        relay.close()
        trainer.close()


def test_policy_relay_v2_call_limits_under_20_concurrent_calls_and_key_scrub(
    tmp_path: Path,
) -> None:
    call_file = tmp_path / "call_id"
    call_file.write_text("ep-limit\n1\n", encoding="utf-8")
    trainer = _FakeTrainerChat(delay_s=0.02)
    limits = CallLimits(max_calls=5, deadline=time.monotonic() + 30.0)
    relay = PolicyRelay(
        trainer.url,
        TRAINER_KEY,
        call_file,
        timeout=5,
        limits=limits,
        translate_responses=True,
    )
    try:
        token = relay.cli_environment()["OPENAI_API_KEY"]

        def _one_call(_i: int) -> tuple[int, dict[str, Any]]:
            st, raw = _http_req(
                relay.root_url,
                "POST",
                "/v1/messages",
                body={"model": "c", "messages": [{"role": "user", "content": "hi"}]},
                headers={"x-api-key": token},
            )
            return st, json.loads(raw)

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(_one_call, range(20)))

        ok = [r for r in results if r[0] == 200]
        refused = [r for r in results if r[0] == 400]
        assert len(ok) == 5
        assert len(refused) == 15
        assert len(trainer.seen) == 5
        assert relay.exhausted.is_set() is True
        # Never 429!
        assert all(r[0] != 429 for r in results)
        assert all(r[1]["error"]["code"] == "call_limit_reached" for r in refused)
    finally:
        relay.close()
        trainer.close()

    # Key scrubbing when upstream error echoes the trainer key
    bad_trainer = _FakeTrainerChat(echo_error=f"leaked key {TRAINER_KEY} here")
    relay2 = PolicyRelay(bad_trainer.url, TRAINER_KEY, call_file, timeout=5)
    try:
        token = relay2.cli_environment()["OPENAI_API_KEY"]
        st, raw = _http_req(
            relay2.root_url,
            "POST",
            "/v1/messages",
            body={"model": "c", "messages": [{"role": "user", "content": "hi"}]},
            headers={"x-api-key": token},
        )
        assert st == 500
        assert TRAINER_KEY not in raw.decode("utf-8")
    finally:
        relay2.close()
        bad_trainer.close()


def test_supported_sdk_prefixes_and_non_policy_strip() -> None:
    assert is_unsupported_policy_sdk_env("ANTHROPIC_API_KEY") is False
    assert is_unsupported_policy_sdk_env("GEMINI_API_KEY") is False
    assert is_unsupported_policy_sdk_env("GOOGLE_GENAI_API_KEY") is False
    assert is_unsupported_policy_sdk_env("GOOGLE_GENERATIVE_AI_API_KEY") is False
    assert is_unsupported_policy_sdk_env("COHERE_API_KEY") is True

    # Real customer keys are STILL stripped in policy mode
    stripped = strip_non_policy_llm_env(
        {
            "ANTHROPIC_API_KEY": "sk-ant-real",
            "GEMINI_API_KEY": "gm-real",
            "COHERE_API_KEY": "co-real",
            "SAFE_VAR": "1",
        }
    )
    assert stripped == {"SAFE_VAR": "1"}


def test_chat_stream_flags_malformed_json_and_invalid_utf8_incomplete() -> None:
    """P1-5: malformed SSE data line or invalid UTF-8 marks stream incomplete (never crashes)."""
    # 1. Valid chunk, then malformed JSON data line, then valid finish + [DONE] -> complete=False!
    s1 = ChatStream()
    s1.feed(
        b'data: {"id":"1","model":"m","choices":[{"index":0,"delta":{"content":"hi"},"token_ids":[1,2]}]}\n'
        b"data: {BROKEN_JSON\n"
        b'data: {"id":"1","model":"m","choices":[{"index":0,"delta":{},"token_ids":[5],"finish_reason":"stop"}]}\n'
        b"data: [DONE]\n"
    )
    s1.finish()
    assert s1.complete is False

    # 2. Invalid UTF-8 bytes in SSE stream -> does NOT raise UnicodeDecodeError; complete=False!
    s2 = ChatStream()
    s2.feed(b"\xff\xfe\xfd")
    s2.feed(
        b'\ndata: {"id":"1","model":"m","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n'
        b"data: [DONE]\n"
    )
    s2.finish()
    assert s2.complete is False


def test_policy_relay_passthrough_error_body_scrubs_trainer_api_key(tmp_path: Path) -> None:
    """P1-8: passthrough upstream 401 echoing trainer key MUST redact the key before returning."""
    call_file = tmp_path / "call_id"
    call_file.write_text("ep-scrub\n1\n", encoding="utf-8")

    class _Echo401Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            _ = self.rfile.read(length)
            body = json.dumps(
                {"error": {"message": f"invalid api key: {TRAINER_KEY}"}}
            ).encode("utf-8")
            self.send_response(401)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Echo401Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    relay = PolicyRelay(
        f"http://127.0.0.1:{srv.server_address[1]}/v1",
        TRAINER_KEY,
        call_file,
        timeout=5,
    )
    try:
        token = relay.cli_environment()["OPENAI_API_KEY"]
        st, raw = _http_req(
            relay.root_url,
            "POST",
            "/v1/chat/completions",
            body={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert st == 401
        decoded = raw.decode("utf-8")
        assert TRAINER_KEY not in decoded
        assert "***" in decoded
    finally:
        relay.close()
        srv.shutdown()
        srv.server_close()


def test_tool_args_cache_is_bounded_lru() -> None:
    """P2-B4: ToolArgs evicts oldest entries once max_entries is exceeded."""
    cache = ToolArgs(max_entries=3)
    cache.remember("tc1", '{"a": 1}')
    cache.remember("tc2", '{"b": 2}')
    cache.remember("tc3", '{"c": 3}')
    assert len(cache) == 3
    # Touch tc1 so tc2 becomes LRU
    assert cache.resolve("tc1", {"a": 1}) == '{"a": 1}'
    cache.remember("tc4", '{"d": 4}')
    assert len(cache) == 3
    # tc2 was evicted (re-serialized), tc1 and tc4 remain cached
    assert cache.resolve("tc1", {"a": 1}) == '{"a": 1}'
    assert cache.resolve("tc4", {"d": 4}) == '{"d": 4}'
    assert "tc2" not in cache._raw_by_id
