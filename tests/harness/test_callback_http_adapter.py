import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ADAPTER = (
    Path(__file__).resolve().parents[2] / "src/fi/alk/harness/callback_http_adapter.py"
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


STUB_FI = {
    "fi/__init__.py": "",
    # What an older published agent-simulate offers: AgentInput, and no fi.simulate.agent.content.
    "fi/simulate/__init__.py": (
        "class AgentInput:\n"
        "    def __init__(self, **fields):\n"
        "        self.__dict__.update(fields)\n"
        "\n"
        "    @classmethod\n"
        "    def model_validate(cls, payload):\n"
        "        return cls(**payload)\n"
    ),
}


def _serve(tmp_path, entrypoint, stub_fi=False):
    (tmp_path / "chat_agent.py").write_text(
        "import asyncio\n"
        "ready = asyncio.Event()\n"
        "waiter = None\n"
        "def reply(agent_input):\n"
        "    return {'content': 'thread ' + agent_input.thread_id}\n"
        "\n"
        "async def async_reply(agent_input):\n"
        "    global waiter\n"
        "    loop = asyncio.get_running_loop()\n"
        "    if waiter is None:\n"
        "        waiter = loop.create_task(ready.wait())\n"
        "        await asyncio.sleep(0)\n"
        "    else:\n"
        "        if waiter.get_loop() is not loop:\n"
        "            raise RuntimeError('turns must share a loop')\n"
        "        ready.set()\n"
        "        await waiter\n"
        "    return {**reply(agent_input), 'loop': id(loop)}\n"
        "\n"
        "def state_reply(agent_input):\n"
        "    return {'messages': [\n"
        "        {'role': 'user', 'content': 'q'},\n"
        "        {'role': 'assistant', 'content': [\n"
        "            {'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'},\n"
        "            {'type': 'text', 'text': 'The status is complete.'},\n"
        "        ]},\n"
        "    ]}\n"
        "\n"
        "def message_list_reply(agent_input):\n"
        "    return [\n"
        "        {'role': 'user', 'content': 'q'},\n"
        "        {'role': 'assistant', 'content': 'The status is complete.'},\n"
        "    ]\n"
        "\n"
        "def content_dict_reply(agent_input):\n"
        "    return {'content': [\n"
        "        {'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'},\n"
        "        {'type': 'text', 'text': 'The status '},\n"
        "        {'type': 'text', 'text': 'is complete.'},\n"
        "    ], 'tool_calls': [{'id': 'c1'}]}\n"
        "\n"
        "import copy\n"
        "\n"
        "class Message:\n"
        "    def __init__(self, type, content):\n"
        "        self.type = type\n"
        "        self.content = content\n"
        "\n"
        "def object_state_reply(agent_input):\n"
        "    return {\n"
        "        'messages': [\n"
        "            Message('human', 'q'),\n"
        "            Message('ai', [\n"
        "                {'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'},\n"
        "                {'type': 'text', 'text': 'The status is complete.'},\n"
        "            ]),\n"
        "        ],\n"
        "        'tool_calls': [{'id': 'c1'}],\n"
        "        'state': {'stage': 'done'},\n"
        "        'handle': object(),\n"
        "    }\n"
        "\n"
        "BLOCK_DICT = {\n"
        "    'content': [\n"
        "        {'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'},\n"
        "        {'type': 'text', 'text': 'The status is complete.'},\n"
        "    ],\n"
        "    'tool_calls': [{'id': 'c1'}],\n"
        "}\n"
        "BARE_DICT = {'tool_calls': [{'id': 'c1'}]}\n"
        "ORIGINALS = {'block': copy.deepcopy(BLOCK_DICT), 'bare': copy.deepcopy(BARE_DICT)}\n"
        "CALLS = {'n': 0}\n"
        "\n"
        "def _same_dict_twice(name, shared):\n"
        "    CALLS['n'] += 1\n"
        "    if CALLS['n'] <= 2:\n"
        "        return shared\n"
        "    return {'content': 'intact' if shared == ORIGINALS[name] else 'mutated'}\n"
        "\n"
        "def block_dict_twice(agent_input):\n"
        "    return _same_dict_twice('block', BLOCK_DICT)\n"
        "\n"
        "def bare_dict_twice(agent_input):\n"
        "    return _same_dict_twice('bare', BARE_DICT)\n"
        "\n"
        "def thinking_reply(agent_input):\n"
        "    return [\n"
        "        {'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'},\n"
        "        {'type': 'text', 'text': 'The status '},\n"
        "        {'type': 'text', 'text': 'is complete.'},\n"
        "    ]\n",
        encoding="utf-8",
    )
    # Bundles embed the adapter's source and run it from the bundle, not from the package.
    script = tmp_path / "adapter.py"
    script.write_text(ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
    if stub_fi:
        # The agent's own venv: the stub is the only `fi`, and the repo's `src` is not on the path.
        for name, text in STUB_FI.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text, encoding="utf-8")
        python_path = str(tmp_path)
    else:
        python_path = os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")])
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script)],
        env={
            **os.environ,
            "ALK_CALLBACK_ENTRYPOINT": entrypoint,
            "PORT": str(port),
            "PYTHONPATH": python_path,
        },
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"{base}/health", timeout=1)
            break
        except OSError:
            if process.poll() is not None:
                pytest.fail(process.stderr.read().decode())
            time.sleep(0.2)
    yield base
    process.terminate()
    process.wait(timeout=10)


@pytest.fixture
def adapter(tmp_path):
    yield from _serve(tmp_path, "chat_agent:reply")


@pytest.fixture
def async_adapter(tmp_path):
    yield from _serve(tmp_path, "chat_agent:async_reply")


@pytest.fixture
def thinking_adapter(tmp_path):
    yield from _serve(tmp_path, "chat_agent:thinking_reply")


@pytest.fixture
def state_adapter(tmp_path):
    yield from _serve(tmp_path, "chat_agent:state_reply")


@pytest.fixture
def message_list_adapter(tmp_path):
    yield from _serve(tmp_path, "chat_agent:message_list_reply")


def test_a_callback_answers_from_the_request_thread(adapter):
    """The request thread is not the main thread; nothing imported there may require it."""
    body = json.dumps(
        {
            "thread_id": "t1",
            "messages": [{"role": "user", "content": "hello"}],
            "new_message": {"role": "user", "content": "hello"},
        }
    ).encode()
    request = urllib.request.Request(
        f"{adapter}/invoke", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 200
        assert json.loads(response.read())["content"] == "thread t1"


def test_async_callback_turns_share_one_live_event_loop(async_adapter):
    first = _ask_body(async_adapter)
    second = _ask_body(async_adapter)
    assert first["content"] == second["content"] == "thread t1"
    assert first["loop"] == second["loop"]


def _ask_body(base):
    body = json.dumps(
        {
            "thread_id": "t1",
            "execution_id": "e1",
            "messages": [{"role": "user", "content": "hello"}],
            "new_message": {"role": "user", "content": "hello"},
        }
    ).encode()
    request = urllib.request.Request(
        f"{base}/invoke", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _ask(base):
    body = json.dumps(
        {
            "thread_id": "t1",
            "messages": [{"role": "user", "content": "hello"}],
            "new_message": {"role": "user", "content": "hello"},
        }
    ).encode()
    request = urllib.request.Request(
        f"{base}/invoke", data=body, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())["content"]


def test_a_block_list_reply_keeps_only_its_text(thinking_adapter):
    content = _ask(thinking_adapter)
    assert content == "The status is complete."
    assert "signature" not in content and "thinking" not in content


def test_the_adapter_runs_against_an_fi_simulate_without_agent_content(tmp_path):
    """The agent's own venv holds a published fi.simulate that only exports AgentInput."""
    served = _serve(tmp_path, "chat_agent:thinking_reply", stub_fi=True)
    try:
        assert _ask(next(served)) == "The status is complete."
    finally:
        next(served, None)


def test_a_callback_that_returns_graph_state_keeps_the_last_agent_turn(state_adapter):
    content = _ask(state_adapter)
    assert content == "The status is complete."


def test_a_callback_that_returns_a_message_list_keeps_the_assistant_text(
    message_list_adapter,
):
    assert _ask(message_list_adapter) == "The status is complete."


def test_a_callback_dict_with_block_content_sends_its_text_and_keeps_its_other_keys(
    tmp_path,
):
    served = _serve(tmp_path, "chat_agent:content_dict_reply")
    try:
        body = _ask_body(next(served))
        assert body["content"] == "The status is complete."
        assert body["tool_calls"] == [{"id": "c1"}]
    finally:
        next(served, None)


def test_a_callback_that_returns_graph_state_keeps_its_other_fields(tmp_path):
    served = _serve(tmp_path, "chat_agent:object_state_reply")
    try:
        body = _ask_body(next(served))
        assert body["content"] == "The status is complete."
        assert body["tool_calls"] == [{"id": "c1"}]
        assert body["state"] == {"stage": "done"}
        # Raw message objects and anything else that is not JSON stay out of the response.
        assert "messages" not in body and "handle" not in body
    finally:
        next(served, None)


@pytest.mark.parametrize("entrypoint", ["block_dict_twice", "bare_dict_twice"])
def test_a_callback_that_returns_the_same_dict_twice_is_answered_the_same_and_left_unchanged(
    tmp_path, entrypoint
):
    served = _serve(tmp_path, f"chat_agent:{entrypoint}")
    try:
        base = next(served)
        first, second = _ask_body(base), _ask_body(base)
        assert first == second
        assert first["tool_calls"] == [{"id": "c1"}]
        assert _ask_body(base)["content"] == "intact"
    finally:
        next(served, None)


# --- The adapter's reply body: graph state and a returned message, loaded as a module. ---

BLOCK_THINKING = {
    "type": "thinking",
    "thinking": "plan the reply",
    "signature": "sig-abc",
}


@pytest.fixture
def adapter_module(tmp_path, monkeypatch):
    (tmp_path / "cb_mod.py").write_text("def reply(agent_input):\n    return ''\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", "cb_mod:reply")
    spec = importlib.util.spec_from_file_location("cb_adapter_module", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_graph_state_with_no_messages_is_an_empty_answer(adapter_module):
    body = adapter_module._json_body({"messages": [], "status": "done"})
    assert body == {"status": "done", "content": ""}


def test_a_callback_message_sends_only_its_text(adapter_module):
    message = {
        "role": "assistant",
        "content": [BLOCK_THINKING, {"type": "text", "text": "Done."}],
    }
    assert adapter_module._json_body({"message": message}) == {"content": "Done."}


class _Model:
    """A pydantic-like return value whose model_dump is a graph state."""

    def __init__(self, state):
        self._state = state

    def model_dump(self, **_):
        return self._state


def test_a_model_whose_dump_is_a_graph_state_gets_the_graph_state_answer(
    adapter_module,
):
    state = {
        "messages": [
            {"role": "user", "content": "q"},
            {
                "type": "ai",
                "content": [BLOCK_THINKING, {"type": "text", "text": "Done."}],
            },
        ],
        "status": "ok",
    }
    body = adapter_module._json_body(_Model(state))
    assert body == {"status": "ok", "content": "Done."}


def test_a_model_whose_dump_has_content_is_sent_as_it_is(adapter_module):
    body = adapter_module._json_body(_Model({"content": "Hi", "state": {"a": 1}}))
    assert body == {"content": "Hi", "state": {"a": 1}}


# --- A graph state gives its last agent turn, never a tool's output or the caller's words. ---


def _state(*messages, **fields):
    return {"messages": list(messages), **fields}


@pytest.mark.parametrize(
    "state, content",
    [
        (
            _state(
                {"role": "assistant", "content": "Let me check."},
                {"role": "tool", "content": "TOOL-OUTPUT status=shipped"},
                order_id="A1",
            ),
            "Let me check.",
        ),
        (
            _state({"role": "user", "content": "CALLER-WORDS"}, order_id="A1"),
            "",
        ),
        (
            _state(
                {"role": "assistant", "content": "Let me check."},
                {"role": "user", "content": "CALLER-WORDS"},
            ),
            "",
        ),
        (
            _state(
                {"role": "assistant", "content": "Let me check."},
                {"type": "tool", "content": [{"type": "text", "text": "TOOL-OUTPUT"}]},
            ),
            "Let me check.",
        ),
        (
            {
                "messages": (
                    {"role": "assistant", "content": "Let me check."},
                    {"role": "tool", "content": "TOOL-OUTPUT"},
                )
            },
            "Let me check.",
        ),
    ],
    ids=[
        "ends-on-a-tool-message",
        "only-the-callers-words",
        "ends-on-the-callers-message",
        "ends-on-a-tool-block-list",
        "a-tuple-of-messages",
    ],
)
def test_a_graph_state_sends_its_last_agent_turn(adapter_module, state, content):
    assert adapter_module._json_body(state)["content"] == content


def test_a_graph_state_ending_on_a_tool_object_sends_the_agents_text(adapter_module):
    from types import SimpleNamespace as NS

    state = _state(
        NS(type="ai", content="Let me check."),
        NS(type="tool", content="TOOL-OUTPUT"),
    )
    assert adapter_module._json_body(state)["content"] == "Let me check."


def test_a_reply_with_no_text_and_a_message_field_sends_no_message_record(
    adapter_module,
):
    body = adapter_module._json_body(
        {
            "content": [BLOCK_THINKING],
            "message": {"role": "assistant", "content": [BLOCK_THINKING]},
        }
    )
    assert body["content"] == ""
    assert not isinstance(body.get("message"), dict)


def test_a_message_field_sent_beside_the_content_is_its_text(adapter_module):
    body = adapter_module._json_body(
        {
            "content": [BLOCK_THINKING],
            "message": {
                "role": "assistant",
                "content": [BLOCK_THINKING, {"type": "text", "text": "Done."}],
            },
        }
    )
    assert body["content"] == ""
    assert body["message"] == "Done."


# --- Reply shapes dev's generalized entrypoints return, read by the shared rule. ---

TEXT_DONE = {"type": "text", "text": "Done."}


def test_a_reply_under_an_answer_key_is_read_by_the_shared_rule(adapter_module):
    body = adapter_module._json_body(
        {"output": [BLOCK_THINKING, TEXT_DONE], "steps": 2}
    )
    assert body["content"] == "Done."
    assert "plan the reply" not in json.dumps(body["content"])


def test_a_flat_reply_with_no_answer_key_goes_out_whole(adapter_module):
    body = adapter_module._json_body({"status": "ok", "count": 2})
    assert body["content"] == json.dumps({"status": "ok", "count": 2})


@pytest.mark.parametrize(
    "reply",
    [
        {"data": {"thinking": "plan the reply"}},
        BLOCK_THINKING,
        {"role": "tool", "name": "lookup"},
    ],
    ids=["nested", "a-thinking-block", "a-tool-message"],
)
def test_a_reply_with_no_answer_key_that_is_nested_or_a_block_is_not_dumped(
    adapter_module, reply
):
    assert adapter_module._json_body(reply)["content"] == ""


def test_a_run_handles_final_result_is_read_by_the_shared_rule(adapter_module):
    class Handle:
        def final_result(self):
            return [BLOCK_THINKING, TEXT_DONE]

    assert adapter_module._json_body(Handle())["content"] == "Done."


def test_an_object_with_an_output_field_gives_that_text(adapter_module):
    class Result:
        output = "Paris"

    assert adapter_module._json_body(Result())["content"] == "Paris"


def test_a_tool_message_object_gives_nothing_even_with_a_text_field(adapter_module):
    class ToolMessage:
        type = "tool"
        content = "TOOL-OUTPUT"
        text = "TOOL-OUTPUT"

    assert adapter_module._json_body(ToolMessage())["content"] == ""


def test_an_unexecuted_object_is_said_so(adapter_module):
    class Agent:
        pass

    with pytest.raises(RuntimeError, match="unexecuted Python object instance"):
        adapter_module._json_body(Agent())


def test_an_object_with_its_own_printed_form_is_never_the_reply(adapter_module):
    class Shown:
        def __repr__(self):
            return "Shown(secret=1)"

        __str__ = __repr__

    assert adapter_module._json_body(Shown())["content"] == ""


class _Shown:
    def __repr__(self):
        return "Shown(secret=1)"

    __str__ = __repr__


@pytest.mark.parametrize(
    "reply, text",
    [
        ({"thought": True, "text": "SECRET gemini thought"}, ""),
        ({"type": "thinking", "text": "SECRET plan"}, ""),
        ({"type": "reasoning", "text": "SECRET"}, ""),
        ({"type": "tool_result", "output": "SECRET"}, ""),
        ({"type": "tool_use", "result": "SECRET"}, ""),
        ({"role": "tool", "output": "SECRET"}, ""),
        ({"role": "user", "text": "SECRET caller"}, ""),
        ({"role": "tool", "content": "SECRET"}, ""),
        ({"role": "user", "content": "SECRET caller"}, ""),
        ({"type": "message", "text": "SECRET hello"}, ""),
        ({"type": "text", "text": {"value": "Done."}}, "Done."),
        ({"type": "refusal", "refusal": "Cannot comply."}, "Cannot comply."),
        ({"role": "assistant", "content": [BLOCK_THINKING, TEXT_DONE]}, "Done."),
    ],
    ids=[
        "gemini-thought",
        "thinking-with-text",
        "reasoning-with-text",
        "tool-result-output",
        "tool-use-result",
        "tool-role-output",
        "user-role-text",
        "tool-role-content",
        "user-role-content",
        "message-type-with-text",
        "text-block-with-value",
        "refusal",
        "assistant-message",
    ],
)
def test_a_block_or_message_returned_whole_is_read_as_one_before_any_answer_key(
    adapter_module, reply, text
):
    body = adapter_module._json_body(reply)
    assert body["content"] == text
    assert "SECRET" not in json.dumps(body)


@pytest.mark.parametrize(
    "reply",
    [
        {"output": {"thinking": "SECRET plan", "signature": "sig"}},
        {"result": {"thought": True, "text": "SECRET"}},
        {"output": {"reasoningContent": {"text": "SECRET"}}},
        {"output": _Shown()},
    ],
    ids=["thinking-dict", "gemini-thought", "bedrock-reasoning", "an-object"],
)
def test_an_answer_key_never_gives_a_printed_value(adapter_module, reply):
    content = adapter_module._json_body(reply)["content"]
    assert content == ""


@pytest.mark.parametrize(
    "final, text",
    [
        ({"output": "Paris"}, "Paris"),
        ({"thinking": "SECRET", "signature": "sig"}, ""),
        ({"data": {"thinking": "SECRET"}}, ""),
        (_Shown(), ""),
    ],
    ids=["answer-key", "thinking-dict", "nested", "an-object"],
)
def test_a_final_result_is_read_like_a_reply(adapter_module, final, text):
    class Handle:
        def final_result(self):
            return final

    body = adapter_module._json_body(Handle())
    assert body["content"] == text
    assert "SECRET" not in json.dumps(body) and "Shown(" not in json.dumps(body)


def test_a_flat_reply_goes_out_without_its_reasoning_keys(adapter_module):
    body = adapter_module._json_body(
        {"thinking": "SECRET plan", "signature": "sig-abc", "status": "ok"}
    )
    assert body["content"] == json.dumps({"status": "ok"})
    only = adapter_module._json_body({"reasoning": "SECRET", "reasoning_content": "x"})
    assert only["content"] == ""


def test_a_message_object_holding_only_thinking_is_an_empty_turn(adapter_module):
    class Message:
        content = [BLOCK_THINKING]

    assert adapter_module._json_body(Message())["content"] == ""


@pytest.mark.parametrize(
    "value",
    [
        {"thought": True, "text": "SECRET"},
        {"type": "message", "text": "hello"},
        {"type": "text", "text": {"value": "Done."}},
        {"role": "tool", "output": "SECRET"},
        {"messages": [{"role": "assistant", "content": "Hi."}, _Shown()]},
        [BLOCK_THINKING, TEXT_DONE],
        {"content": _Shown()},
        _Shown(),
    ],
)
def test_the_adapters_reply_text_matches_the_kits_answer_text(adapter_module, value):
    from fi.simulate.agent import content

    assert adapter_module._reply_text(value) == content.answer_text(value)


class _LlamaIndexResponse:
    """A LlamaIndex ``Response``: its text is in ``response``, and its printed form."""

    response = "Paris"

    def __str__(self):
        return self.response


@pytest.mark.parametrize(
    "reply, text",
    [
        (42, "42"),
        (2.5, "2.5"),
        (b"Done.", "Done."),
        (_LlamaIndexResponse(), "Paris"),
    ],
    ids=["an-int", "a-float", "bytes", "a-llamaindex-response"],
)
def test_a_number_bytes_or_a_response_field_is_the_reply(adapter_module, reply, text):
    assert adapter_module._json_body(reply)["content"] == text


@pytest.mark.parametrize(
    "fields, text",
    [
        ({"content": None, "output": "Paris"}, "Paris"),
        ({"content": None, "response": "Paris"}, "Paris"),
        ({"content": None}, ""),
    ],
    ids=["output-beside-no-content", "response-beside-no-content", "only-no-content"],
)
def test_an_object_whose_content_is_none_is_read_by_its_other_fields(
    adapter_module, fields, text
):
    assert adapter_module._json_body(SimpleNamespace(**fields))["content"] == text


def test_a_message_object_with_no_content_is_an_empty_turn_not_an_error(adapter_module):
    class Message:
        content = None

    assert adapter_module._json_body(Message())["content"] == ""


# --- A record that names its speaker is read by the shared rule, whatever its kind. ---


@pytest.mark.parametrize(
    "reply",
    [
        {"type": "ToolCallSummaryMessage", "source": "agent", "content": "TOOL-OUTPUT"},
        {
            "type": "HandoffMessage",
            "source": "agent",
            "target": "billing",
            "content": "TRANSFER-TOOL-NOTE",
        },
        {"role": "function", "name": "lookup", "content": "TOOL-OUTPUT"},
    ],
    ids=["tool-call-summary", "handoff", "function-role"],
)
def test_a_record_another_speaker_or_a_tool_said_sends_nothing(adapter_module, reply):
    assert adapter_module._json_body(reply) == {"content": ""}


_Q1 = {"role": "user", "content": "Q1"}
_OLD = {"role": "assistant", "content": "A1-OLD-REPLY"}
_Q2 = {"role": "user", "content": "Q2"}


@pytest.mark.parametrize(
    "reply, text",
    [
        ({"messages": [_Q1, _OLD, _Q2]}, ""),
        (
            {"messages": [_Q1, _OLD, _Q2, {"role": "ai", "content": "NEW-REPLY"}]},
            "NEW-REPLY",
        ),
        (
            {"messages": [_Q1, _OLD, _Q2, {"role": "model", "parts": [{"text": "P"}]}]},
            "",
        ),
        (
            {
                "messages": [
                    _Q1,
                    {"role": "assistant"},
                    {"role": "tool", "content": "TOOL-OUTPUT"},
                ]
            },
            "",
        ),
        (
            [{"role": "user", "content": "hi"}, {"role": "model", "content": "Hello"}],
            "Hello",
        ),
        (
            [{"role": "user", "content": "hi"}, {"role": "ai", "content": "Hello"}],
            "Hello",
        ),
        ([_Q1, _OLD, _Q2], ""),
    ],
    ids=[
        "graph-stopped-before-answering",
        "ai-role-reply-after-an-older-one",
        "newest-turn-unreadable",
        "agent-turn-with-no-content",
        "message-list-model-role",
        "message-list-ai-role",
        "message-list-ending-on-the-callers-message",
    ],
)
def test_only_this_turns_agent_reply_is_sent(adapter_module, reply, text):
    content = adapter_module._json_body(reply)["content"]
    assert content == text
    assert "A1-OLD-REPLY" not in content and "role" not in content


@pytest.mark.parametrize(
    "reply, sent",
    [
        (
            {"order": {"id": 1, "status": "shipped"}},
            {"order": {"id": 1, "status": "shipped"}},
        ),
        (
            {"order": {"id": 1, "reasoning": "PRIVATE", "lines": [{"sku": "a"}]}},
            {"order": {"id": 1, "lines": [{"sku": "a"}]}},
        ),
        (
            {"steps": [{"type": "thinking", "thinking": "PRIVATE"}, {"step": 1}]},
            {"steps": [{"step": 1}]},
        ),
        ({"status": "ok", "thoughts": "PRIVATE"}, {"status": "ok"}),
    ],
    ids=[
        "nested-record",
        "nested-reasoning-key",
        "reasoning-item-in-a-list",
        "thoughts-key",
    ],
)
def test_plain_nested_data_goes_out_as_json_without_reasoning(
    adapter_module, reply, sent
):
    assert adapter_module._json_body(reply)["content"] == json.dumps(sent)


@pytest.mark.parametrize(
    "reply",
    [
        {"data": {"role": "assistant", "content": "NESTED-MESSAGE"}},
        {"data": [{"type": "tool_use", "input": {"card": "4111"}}]},
    ],
    ids=["a-nested-message", "a-nested-tool-block"],
)
def test_nested_data_holding_a_message_or_a_block_is_not_dumped(adapter_module, reply):
    assert adapter_module._json_body(reply)["content"] == ""


@pytest.mark.parametrize(
    "reply",
    [b"\xff\xfe\x00binary", b'{"reasoning": "PRIVATE", "answer": "x"}'],
    ids=["undecodable", "json-bytes"],
)
def test_bytes_that_are_not_text_send_nothing(adapter_module, reply):
    assert adapter_module._json_body(reply)["content"] == ""


def test_plain_data_holding_a_tool_call_is_not_dumped(adapter_module):
    reply = {
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "pay", "arguments": '{"card": "4111"}'},
            }
        ]
    }
    assert adapter_module._json_body(reply)["content"] == ""


def test_a_record_whose_text_is_read_keeps_its_other_fields(adapter_module):
    body = adapter_module._json_body(
        {"source": "kb", "content": "Hi", "tool_calls": [{"id": "c1"}]}
    )
    assert body == {"source": "kb", "content": "Hi", "tool_calls": [{"id": "c1"}]}


# --- Hayhooks BasePipelineWrapper lifecycle setup() and runnable method resolution. ---


_STAND_IN_HAYHOOKS = """
class BasePipelineWrapper:
    def setup(self):
        raise NotImplementedError("setup not implemented")

    def run_api(self, *args, **kwargs):
        raise NotImplementedError("run_api not implemented")

    async def run_api_async(self, *args, **kwargs):
        raise NotImplementedError("run_api_async not implemented")

    def run_chat_completion(self, model, messages, body):
        raise NotImplementedError("run_chat_completion not implemented")

    async def run_chat_completion_async(self, model, messages, body):
        raise NotImplementedError("run_chat_completion_async not implemented")
"""


def _load_fresh_hayhooks_adapter(monkeypatch, entrypoint, name):
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", entrypoint)
    spec = importlib.util.spec_from_file_location(name, ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_hayhooks_turn(module, callback, payload):
    import asyncio

    result = module._call_with_introspection(callback, payload)
    if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
        result = asyncio.run(result)
    return module._json_body(result)


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        ("hh_mod:ApiWrapper", "api:setup=1:weather in Paris"),
        ("hh_mod:ApiWrapper.run_api", "api:setup=1:weather in Paris"),
        ("hh_mod:AsyncApiWrapper", "async-api:setup=1:weather in Paris"),
        ("hh_mod:ChatStreamWrapper", "Hello Paris!"),
        ("hh_mod:ChatStreamWrapper.run_chat_completion", "Hello Paris!"),
        ("hh_mod:AsyncChatStreamWrapper", "Async Paris!"),
        ("hh_mod:AsyncChatStreamWrapper.run_chat_completion_async", "Async Paris!"),
        ("hh_mod:NoSetupOverrideWrapper", "no-setup:weather in Paris"),
    ],
    ids=[
        "class-run-api",
        "method-run-api",
        "class-skips-base-stub-to-run-api-async",
        "class-chat-completion-stream",
        "method-chat-completion-stream",
        "class-async-chat-completion-stream",
        "method-async-chat-completion-stream",
        "skips-unimplemented-base-setup-stub",
    ],
)
def test_hayhooks_pipeline_wrapper_runs_setup_once_and_resolves_overridden_method(
    tmp_path, monkeypatch, entrypoint, expected
):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_mod.py").write_text(
        "from hayhooks import BasePipelineWrapper\n"
        "\n"
        "class Event:\n"
        "    def __init__(self, label):\n"
        "        self.label = label\n"
        "\n"
        "class ApiWrapper(BasePipelineWrapper):\n"
        "    def __init__(self):\n"
        "        self.setup_calls = 0\n"
        "\n"
        "    def setup(self):\n"
        "        self.setup_calls += 1\n"
        "        self.agent = f'setup={self.setup_calls}'\n"
        "\n"
        "    def run_api(self, query, image_path=None):\n"
        "        return f'api:{self.agent}:{query}'\n"
        "\n"
        "    async def run_chat_completion_async(self, model, messages, body):\n"
        "        yield 'should-not-prefer-over-run-api'\n"
        "\n"
        "class AsyncApiWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.agent = 'setup=1'\n"
        "\n"
        "    async def run_api_async(self, query):\n"
        "        return f'async-api:{self.agent}:{query}'\n"
        "\n"
        "class ChatStreamWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.prefix = 'Hello '\n"
        "\n"
        "    def run_chat_completion(self, model, messages, body):\n"
        "        assert model and isinstance(body, dict) and messages\n"
        "        def _gen():\n"
        "            yield self.prefix\n"
        "            yield 'Paris!'\n"
        "        return _gen()\n"
        "\n"
        "class AsyncChatStreamWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.prefix = 'Async '\n"
        "\n"
        "    async def run_chat_completion_async(self, model, messages, body):\n"
        "        assert model and isinstance(body, dict) and messages\n"
        "        async def _agen():\n"
        "            yield Event('status')\n"
        "            yield self.prefix\n"
        "            yield 'Paris!'\n"
        "        return _agen()\n"
        "\n"
        "class NoSetupOverrideWrapper(BasePipelineWrapper):\n"
        "    def run_api(self, query):\n"
        "        return f'no-setup:{query}'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in list(sys.modules):
        if name in ("hayhooks", "hh_mod"):
            monkeypatch.delitem(sys.modules, name, raising=False)

    module = _load_fresh_hayhooks_adapter(monkeypatch, entrypoint, "cb_hh_test")
    cb = module._load_callback()
    payload = {
        "thread_id": "t1",
        "messages": [{"role": "user", "content": "weather in Paris"}],
        "new_message": {"role": "user", "content": "weather in Paris"},
    }
    assert _run_hayhooks_turn(module, cb, payload)["content"] == expected


def test_unrelated_class_setup_and_required_arg_setup_are_not_invoked(
    tmp_path, monkeypatch
):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "plain_setup_mod.py").write_text(
        "from hayhooks import BasePipelineWrapper\n"
        "\n"
        "class PlainAgent:\n"
        "    def setup(self):\n"
        "        raise AssertionError('unrelated setup must not be called')\n"
        "\n"
        "    def run(self, query):\n"
        "        return f'plain:{query}'\n"
        "\n"
        "class NeedsArgSetup(BasePipelineWrapper):\n"
        "    def setup(self, config):\n"
        "        raise AssertionError('required-arg setup must not be called')\n"
        "\n"
        "    def run_api(self, query):\n"
        "        return f'req-arg:{query}'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in list(sys.modules):
        if name in ("hayhooks", "plain_setup_mod"):
            monkeypatch.delitem(sys.modules, name, raising=False)

    payload = {
        "thread_id": "t1",
        "messages": [{"role": "user", "content": "hi"}],
        "new_message": {"role": "user", "content": "hi"},
    }
    for entrypoint, expected in (
        ("plain_setup_mod:PlainAgent", "plain:hi"),
        ("plain_setup_mod:PlainAgent.run", "plain:hi"),
        ("plain_setup_mod:NeedsArgSetup.run_api", "req-arg:hi"),
    ):
        mod = _load_fresh_hayhooks_adapter(monkeypatch, entrypoint, "cb_hh_guard")
        cb = mod._load_callback()
        assert _run_hayhooks_turn(mod, cb, payload)["content"] == expected


def test_http_adapter_serves_hayhooks_pipeline_wrapper_end_to_end(tmp_path):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "vision_wrapper.py").write_text(
        "from hayhooks import BasePipelineWrapper\n"
        "\n"
        "class PipelineWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.agent = 'ready'\n"
        "\n"
        "    def run_api(self, query, image_path=None):\n"
        "        return f'{self.agent}:{query}'\n",
        encoding="utf-8",
    )
    script = tmp_path / "adapter.py"
    script.write_text(ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
    for entrypoint in (
        "vision_wrapper:PipelineWrapper",
        "vision_wrapper:PipelineWrapper.run_api",
    ):
        port = _free_port()
        python_path = os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")])
        process = subprocess.Popen(
            [sys.executable, str(script)],
            env={
                **os.environ,
                "ALK_CALLBACK_ENTRYPOINT": entrypoint,
                "PORT": str(port),
                "PYTHONPATH": python_path,
            },
            stderr=subprocess.PIPE,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    urllib.request.urlopen(f"{base}/health", timeout=1).close()
                    break
                except OSError:
                    if process.poll() is not None:
                        pytest.fail(process.stderr.read().decode())
                    time.sleep(0.2)
            else:
                pytest.fail("adapter did not answer /health in time")
            assert _ask(base) == "ready:hello"
        finally:
            process.terminate()
            process.wait(timeout=10)
            if process.stderr is not None:
                process.stderr.close()

