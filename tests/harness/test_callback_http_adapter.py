import contextlib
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


def _adapter_path() -> Path:
    for entry in sys.path:
        candidate = Path(entry or ".") / "fi/alk/harness/callback_http_adapter.py"
        if candidate.is_file():
            return candidate
    try:
        spec = importlib.util.find_spec("fi.alk.harness.callback_http_adapter")
    except (ImportError, ModuleNotFoundError, ValueError):
        spec = None
    if spec is not None and spec.origin is not None:
        return Path(spec.origin)
    return (
        Path(__file__).resolve().parents[2]
        / "src/fi/alk/harness/callback_http_adapter.py"
    )


ADAPTER = _adapter_path()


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


# --- Introspection, structured result outputs, and framework Agent entrypoints. ---


def _load_fresh_adapter_module(monkeypatch, entrypoint, module_name="cb_adapter_test"):
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", entrypoint)
    spec = importlib.util.spec_from_file_location(module_name, ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_adapter_turn(module, callback, payload):
    import asyncio

    module.CALLBACK = callback
    result = module._call_with_introspection(callback, payload)
    if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
        result = asyncio.run(result)
    return module._json_body(result)


def test_introspection_preserves_conversation_and_conversation_id_and_binds_user_prompt(
    adapter_module,
):
    from typing import Optional

    class Company:
        pass

    def required_all(message, conversation, conversation_id):
        return (message, conversation, conversation_id)

    def default_cid(message, conversation, conversation_id=None):
        return (message, conversation, conversation_id)

    def company_typed(prompt, *, conversation: Company = None, conversation_id=None):
        return (prompt, conversation, conversation_id)

    def optional_str_typed(
        prompt, *, conversation: Optional[str] = None, conversation_id=None
    ):
        return (prompt, conversation, conversation_id)

    def user_prompt_only(*, user_prompt):
        return user_prompt

    def empty_tid(conversation, conversation_id="fallback"):
        return (conversation, conversation_id)

    payload = {
        "thread_id": "t-42",
        "messages": [{"role": "user", "content": "Check status"}],
        "new_message": {"role": "user", "content": "Check status"},
    }
    payload_no_tid = {
        "thread_id": "",
        "messages": [{"role": "user", "content": "Check status"}],
        "new_message": {"role": "user", "content": "Check status"},
    }

    assert adapter_module._call_with_introspection(required_all, payload) == (
        "Check status",
        payload["messages"],
        "t-42",
    )
    assert adapter_module._call_with_introspection(default_cid, payload) == (
        "Check status",
        payload["messages"],
        "t-42",
    )
    assert adapter_module._call_with_introspection(company_typed, payload) == (
        "Check status",
        payload["messages"],
        "t-42",
    )
    assert adapter_module._call_with_introspection(optional_str_typed, payload) == (
        "Check status",
        payload["messages"],
        "t-42",
    )
    assert (
        adapter_module._call_with_introspection(user_prompt_only, payload)
        == "Check status"
    )
    assert adapter_module._call_with_introspection(empty_tid, payload_no_tid) == (
        payload_no_tid["messages"],
        "",
    )


def test_introspection_matches_user_prompt_without_breaking_payload_or_required_params(
    adapter_module,
):
    def request_with_optional_user_prompt(request, user_prompt=None):
        return (request, user_prompt)

    def state_with_default_user_prompt(state, user_prompt="You are X"):
        return (state, user_prompt)

    def payload_with_optional_user_prompt(payload, user_prompt=None):
        return (payload, user_prompt)

    def unknown_required_with_optional_user_prompt(body, user_prompt=None):
        return (body, user_prompt)

    def messages_with_default_user_prompt(messages, user_prompt="You are X"):
        return (messages, user_prompt)

    def positional_user_prompt(user_prompt):
        return user_prompt

    def user_prompt_with_optional_deps(user_prompt, *, deps=None):
        return (user_prompt, deps)

    def optional_user_prompt_with_deps(user_prompt=None, *, deps=None):
        return (user_prompt, deps)

    def required_user_prompt_with_optional_request(user_prompt, request=None):
        return (user_prompt, request)

    def required_user_prompt_with_thread_id(user_prompt, thread_id=None):
        return (user_prompt, thread_id)

    def required_user_prompt_with_messages(user_prompt, messages=None):
        return (user_prompt, messages)

    def optional_user_prompt_with_history(user_prompt=None, history=None):
        return (user_prompt, history)

    def optional_messages_with_optional_user_prompt(messages=None, user_prompt=None):
        return (messages, user_prompt)

    def kwonly_optional_user_prompt_with_history(*, user_prompt=None, history=None):
        return (user_prompt, history)

    def optional_state_with_optional_user_prompt(state=None, user_prompt=None):
        return (state, user_prompt)

    def optional_state_with_default_user_prompt(state=None, user_prompt="You are X"):
        return (state, user_prompt)

    def default_user_prompt_with_history(user_prompt="You are X", history=None):
        return (user_prompt, history)

    def default_user_prompt_only(user_prompt="You are X"):
        return user_prompt

    def primary_prompt_with_optional_user_prompt(prompt, user_prompt=None):
        return (prompt, user_prompt)

    class _BadEq:
        def __eq__(self, other: object) -> bool:
            raise RuntimeError("__eq__ must not be called on non-str defaults")

    bad_eq_sentinel = _BadEq()

    def empty_user_prompt_with_messages(user_prompt="", messages=None):
        return (user_prompt, messages)

    def typed_empty_user_prompt_with_history(
        user_prompt: str = "", history: list | None = None
    ):
        return (user_prompt, history)

    def optional_state_with_empty_user_prompt(state=None, user_prompt=""):
        return (state, user_prompt)

    def optional_request_with_empty_user_prompt(request=None, user_prompt=""):
        return (request, user_prompt)

    def optional_payload_with_empty_user_prompt(payload=None, user_prompt=""):
        return (payload, user_prompt)

    def required_request_with_empty_user_prompt(request, user_prompt=""):
        return (request, user_prompt)

    def required_state_with_empty_user_prompt(state, user_prompt=""):
        return (state, user_prompt)

    def required_payload_with_empty_user_prompt(payload, user_prompt=""):
        return (payload, user_prompt)

    def optional_state_with_bad_eq_user_prompt(state=None, user_prompt=bad_eq_sentinel):
        return (state, user_prompt)

    def bad_eq_user_prompt_with_history(user_prompt=bad_eq_sentinel, history=None):
        return (user_prompt, history)

    def whitespace_user_prompt_with_messages(user_prompt=" ", messages=None):
        return (user_prompt, messages)

    def optional_state_with_whitespace_user_prompt(state=None, user_prompt=" \t "):
        return (state, user_prompt)

    def required_request_with_whitespace_user_prompt(request, user_prompt=" "):
        return (request, user_prompt)

    def optional_state_with_zero_user_prompt(state=None, user_prompt=0):
        return (state, user_prompt)

    def zero_user_prompt_with_history(user_prompt=0, history=None):
        return (user_prompt, history)

    def optional_state_with_empty_bytes_user_prompt(state=None, user_prompt=b""):
        return (state, user_prompt)

    def empty_bytes_user_prompt_with_history(user_prompt=b"", history=None):
        return (user_prompt, history)

    def optional_message_with_optional_user_prompt(message=None, user_prompt=None):
        return (message, user_prompt)

    payload = {
        "thread_id": "t-99",
        "messages": [{"role": "user", "content": "Check order"}],
        "new_message": {"role": "user", "content": "Check order"},
    }

    assert adapter_module._call_with_introspection(
        request_with_optional_user_prompt, payload
    ) == (payload, None)
    assert adapter_module._call_with_introspection(
        state_with_default_user_prompt, payload
    ) == (payload, "You are X")
    assert adapter_module._call_with_introspection(
        payload_with_optional_user_prompt, payload
    ) == (payload, None)
    assert adapter_module._call_with_introspection(
        unknown_required_with_optional_user_prompt, payload
    ) == ("Check order", None)
    assert adapter_module._call_with_introspection(
        messages_with_default_user_prompt, payload
    ) == (payload["messages"], "You are X")
    assert (
        adapter_module._call_with_introspection(positional_user_prompt, payload)
        == "Check order"
    )
    assert adapter_module._call_with_introspection(
        user_prompt_with_optional_deps, payload
    ) == ("Check order", None)
    assert adapter_module._call_with_introspection(
        optional_user_prompt_with_deps, payload
    ) == ("Check order", None)
    assert adapter_module._call_with_introspection(
        required_user_prompt_with_optional_request, payload
    ) == ("Check order", None)
    assert adapter_module._call_with_introspection(
        required_user_prompt_with_thread_id, payload
    ) == ("Check order", "t-99")
    assert adapter_module._call_with_introspection(
        required_user_prompt_with_messages, payload
    ) == ("Check order", payload["messages"])
    assert adapter_module._call_with_introspection(
        optional_user_prompt_with_history, payload
    ) == ("Check order", payload["messages"])
    assert adapter_module._call_with_introspection(
        optional_messages_with_optional_user_prompt, payload
    ) == (payload["messages"], "Check order")
    assert adapter_module._call_with_introspection(
        kwonly_optional_user_prompt_with_history, payload
    ) == ("Check order", payload["messages"])
    assert adapter_module._call_with_introspection(
        optional_state_with_optional_user_prompt, payload
    ) == (None, "Check order")
    assert adapter_module._call_with_introspection(
        optional_state_with_default_user_prompt, payload
    ) == (payload, "You are X")
    assert adapter_module._call_with_introspection(
        default_user_prompt_with_history, payload
    ) == ("You are X", payload["messages"])
    assert (
        adapter_module._call_with_introspection(default_user_prompt_only, payload)
        == "Check order"
    )
    assert adapter_module._call_with_introspection(
        primary_prompt_with_optional_user_prompt, payload
    ) == ("Check order", None)
    assert adapter_module._call_with_introspection(
        optional_message_with_optional_user_prompt, payload
    ) == ("Check order", None)
    assert adapter_module._call_with_introspection(
        empty_user_prompt_with_messages, payload
    ) == ("Check order", payload["messages"])
    assert adapter_module._call_with_introspection(
        typed_empty_user_prompt_with_history, payload
    ) == ("Check order", payload["messages"])
    assert adapter_module._call_with_introspection(
        optional_state_with_empty_user_prompt, payload
    ) == (None, "Check order")
    assert adapter_module._call_with_introspection(
        optional_request_with_empty_user_prompt, payload
    ) == (None, "Check order")
    assert adapter_module._call_with_introspection(
        optional_payload_with_empty_user_prompt, payload
    ) == (None, "Check order")
    assert adapter_module._call_with_introspection(
        required_request_with_empty_user_prompt, payload
    ) == (payload, "")
    assert adapter_module._call_with_introspection(
        required_state_with_empty_user_prompt, payload
    ) == (payload, "")
    assert adapter_module._call_with_introspection(
        required_payload_with_empty_user_prompt, payload
    ) == (payload, "")
    state_out, sentinel_out = adapter_module._call_with_introspection(
        optional_state_with_bad_eq_user_prompt, payload
    )
    assert state_out == payload and sentinel_out is bad_eq_sentinel
    sentinel_hist_out, hist_out = adapter_module._call_with_introspection(
        bad_eq_user_prompt_with_history, payload
    )
    assert sentinel_hist_out is bad_eq_sentinel and hist_out == payload["messages"]
    assert adapter_module._call_with_introspection(
        whitespace_user_prompt_with_messages, payload
    ) == ("Check order", payload["messages"])
    assert adapter_module._call_with_introspection(
        optional_state_with_whitespace_user_prompt, payload
    ) == (None, "Check order")
    assert adapter_module._call_with_introspection(
        required_request_with_whitespace_user_prompt, payload
    ) == (payload, " ")
    assert adapter_module._call_with_introspection(
        optional_state_with_zero_user_prompt, payload
    ) == (payload, 0)
    assert adapter_module._call_with_introspection(
        zero_user_prompt_with_history, payload
    ) == (0, payload["messages"])
    assert adapter_module._call_with_introspection(
        optional_state_with_empty_bytes_user_prompt, payload
    ) == (payload, b"")
    assert adapter_module._call_with_introspection(
        empty_bytes_user_prompt_with_history, payload
    ) == (b"", payload["messages"])


def test_can_fill_with_introspection_matches_call_with_introspection_parity(
    adapter_module,
):
    class AgentInput:
        pass

    class UninspectableCallable:
        __signature__ = None

        def __call__(self, value):
            return value

    def no_args():
        return "ok"

    def one_pos(a):
        return a

    def two_req_pos(a, b):
        return (a, b)

    def one_req_one_opt(a, b=1):
        return (a, b)

    def var_pos(*args):
        return args

    def var_kw(**kwargs):
        return kwargs

    def opt_and_var_kw(a=1, **kwargs):
        return (a, kwargs)

    def kw_only_req(*, req):
        return req

    def kw_only_opt(*, opt=1):
        return opt

    def kw_only_req_and_var_kw(*, req, **kwargs):
        return (req, kwargs)

    def prompt_and_extra_req(prompt, extra_req):
        return (prompt, extra_req)

    def prompt_and_opt(prompt, opt=1):
        return (prompt, opt)

    def posonly_req_then_prompt(a, /, prompt):
        return (a, prompt)

    def posonly_prompt(prompt, /):
        return prompt

    def opt_user_prompt_and_history(user_prompt=None, history=None):
        return (user_prompt, history)

    def req_request_and_opt_user_prompt(request, user_prompt=None):
        return (request, user_prompt)

    def agent_input_only(inp: AgentInput):
        return inp

    def agent_input_and_extra_req(inp: AgentInput, extra_req):
        return (inp, extra_req)

    def kwonly_agent_input(*, agent_input):
        return agent_input

    payload = {
        "thread_id": "t-parity",
        "messages": [{"role": "user", "content": "Check order"}],
        "new_message": {"role": "user", "content": "Check order"},
    }
    cases = [
        ("no_args", no_args, True),
        ("one_pos", one_pos, True),
        ("two_req_pos", two_req_pos, False),
        ("one_req_one_opt", one_req_one_opt, True),
        ("var_pos", var_pos, True),
        ("var_kw", var_kw, True),
        ("opt_and_var_kw", opt_and_var_kw, True),
        ("kw_only_req", kw_only_req, False),
        ("kw_only_opt", kw_only_opt, True),
        ("kw_only_req_and_var_kw", kw_only_req_and_var_kw, False),
        ("prompt_and_extra_req", prompt_and_extra_req, False),
        ("prompt_and_opt", prompt_and_opt, True),
        ("posonly_req_then_prompt", posonly_req_then_prompt, False),
        ("posonly_prompt", posonly_prompt, True),
        ("opt_user_prompt_and_history", opt_user_prompt_and_history, True),
        ("req_request_and_opt_user_prompt", req_request_and_opt_user_prompt, True),
        ("agent_input_only", agent_input_only, True),
        ("agent_input_and_extra_req", agent_input_and_extra_req, False),
        ("kwonly_agent_input", kwonly_agent_input, False),
        ("builtin_str", str, True),
        ("uninspectable", UninspectableCallable(), True),
    ]
    for label, fn, expected in cases:
        can_fill = adapter_module._can_fill_with_introspection(fn)
        assert can_fill is expected, label
        if can_fill:
            adapter_module._call_with_introspection(fn, payload)
        else:
            with pytest.raises(TypeError):
                adapter_module._call_with_introspection(fn, payload)


def test_json_body_reads_final_output_and_structured_result_outputs(adapter_module):
    from dataclasses import dataclass

    @dataclass
    class FakeRunResult:
        final_output: object

    @dataclass
    class FakeAgentRunResult:
        output: object

    @dataclass
    class StructuredNote:
        summary: str
        score: int

    class StructuredModel:
        def model_dump(self, **_):
            return {
                "verdict": "hold",
                "flagged": True,
                "score": 8,
                "thinking": "PRIVATE",
            }

    assert adapter_module._json_body(FakeRunResult(final_output="Free wifi")) == {
        "content": "Free wifi"
    }
    assert adapter_module._json_body(FakeRunResult(final_output=StructuredModel())) == {
        "content": json.dumps({"verdict": "hold", "flagged": True, "score": 8})
    }
    assert adapter_module._json_body(FakeAgentRunResult(output=StructuredModel())) == {
        "content": json.dumps({"verdict": "hold", "flagged": True, "score": 8})
    }
    assert adapter_module._json_body(
        FakeAgentRunResult(output=StructuredNote(summary="Ready", score=1))
    ) == {"content": json.dumps({"summary": "Ready", "score": 1})}
    assert adapter_module._json_body(FakeAgentRunResult(output=42)) == {"content": "42"}
    assert adapter_module._json_body(FakeRunResult(final_output=b"ok")) == {
        "content": "ok"
    }
    assert adapter_module._json_body(FakeRunResult(final_output=_Shown())) == {
        "content": ""
    }
    assert adapter_module._json_body(
        FakeRunResult(final_output={"thinking": "SECRET", "signature": "sig"})
    ) == {"content": ""}
    assert adapter_module._json_body(
        FakeAgentRunResult(output={"role": "tool", "content": "SECRET"})
    ) == {"content": ""}
    assert adapter_module._json_body(FakeAgentRunResult(output=StructuredNote)) == {
        "content": ""
    }

    class BoolAndReply:
        output = False
        response = "Hi there"
        final_output = "Secondary"

    assert adapter_module._json_body(BoolAndReply()) == {"content": "Hi there"}

    class DictAndReply:
        output = {"meta": 1}
        response = "Hi there"

    assert adapter_module._json_body(DictAndReply()) == {"content": "Hi there"}

    class SelfRefAndRecord:
        def __init__(self):
            self.output = self
            self.final_output = {"ok": True}

    assert adapter_module._json_body(SelfRefAndRecord()) == {
        "content": json.dumps({"ok": True})
    }

    assert (
        adapter_module._json_body({"result": "Primary", "final_output": "Secondary"})[
            "content"
        ]
        == "Primary"
    )
    assert (
        adapter_module._json_body({"final_output": "Only", "steps": 2})["content"]
        == "Only"
    )


def test_truly_non_callable_object_is_still_rejected_for_agent_adapter(
    tmp_path, monkeypatch
):
    (tmp_path / "plain_noncallable.py").write_text(
        "VALUE = 123\nOBJ = object()\n", encoding="utf-8"
    )
    (tmp_path / "agents.py").write_text(_STAND_IN_OPENAI_AGENTS, encoding="utf-8")
    (tmp_path / "rt_fixture.py").write_text(
        "from agents import RealtimeAgent\nlive = RealtimeAgent(name='live')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("plain_noncallable", "agents", "rt_fixture"):
        for target in (
            "plain_noncallable:VALUE",
            "plain_noncallable:OBJ",
            "rt_fixture:live",
        ):
            module = _load_fresh_adapter_module(
                monkeypatch,
                target,
                module_name=f"cb_noncallable_{target.replace(':', '_')}",
            )
            with pytest.raises(
                RuntimeError, match="callback entrypoint is not callable"
            ):
                module._load_callback()


_STAND_IN_PYDANTIC_AI_MESSAGES = """
from dataclasses import dataclass, field


@dataclass
class SystemPromptPart:
    content: str


@dataclass
class UserPromptPart:
    content: str


@dataclass
class TextPart:
    content: str


@dataclass
class ModelRequest:
    parts: list = field(default_factory=list)


@dataclass
class ModelResponse:
    parts: list = field(default_factory=list)
"""

_STAND_IN_PYDANTIC_AI_CAPABILITIES = """
class ReinjectSystemPrompt:
    pass
"""

_STAND_IN_PYDANTIC_AI_AGENT = """
from __future__ import annotations

from dataclasses import dataclass, field
from pydantic_ai.capabilities import ReinjectSystemPrompt
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)


class UserError(RuntimeError):
    pass


class Conversation:
    pass


@dataclass
class AgentRunResult:
    output: object
    _messages: list = field(default_factory=list)

    def all_messages(self):
        return list(self._messages)


class AbstractAgent:
    pass


def _run_common(agent, user_prompt, message_history, conversation_id, deps, capabilities):
    history = list(message_history or [])
    parts = [part for msg in history for part in msg.parts]
    user_turns = sum(1 for part in parts if isinstance(part, UserPromptPart))
    active_system = [part.content for part in parts if isinstance(part, SystemPromptPart)]
    reinject = any(isinstance(cap, ReinjectSystemPrompt) for cap in (capabilities or ()))
    if (not history or (reinject and not active_system)) and agent._system_prompts:
        active_system = list(agent._system_prompts)
    agent.calls.append(
        {
            "user_prompt": user_prompt,
            "history_len": len(history),
            "user_turns": user_turns,
            "conversation_id": conversation_id,
            "deps": deps,
            "capabilities": list(capabilities or ()),
            "system_prompts": active_system,
        }
    )
    reply = (
        agent._output_factory(user_prompt, history, deps)
        if agent._output_factory
        else f"turn={user_turns + 1}:{user_prompt}"
    )
    new_history = list(history)
    if not history and agent._system_prompts:
        new_history.append(
            ModelRequest(parts=[SystemPromptPart(content=p) for p in agent._system_prompts])
        )
    new_history.extend(
        [
            ModelRequest(parts=[UserPromptPart(content=user_prompt)]),
            ModelResponse(parts=[TextPart(content=str(reply))]),
        ]
    )
    return AgentRunResult(output=reply, _messages=new_history)


class Agent(AbstractAgent):
    def __init__(self, *, deps_type=type(None), output_factory=None, system_prompt=None):
        self._deps_type = deps_type
        self._output_factory = output_factory
        self._system_prompts = (system_prompt,) if system_prompt else ()
        self.calls = []

    @property
    def deps_type(self):
        return self._deps_type

    async def run(
        self,
        user_prompt: str | None = None,
        *,
        conversation: Conversation | None = None,
        message_history=None,
        conversation_id: str | None = None,
        deps=None,
        capabilities=None,
    ) -> AgentRunResult:
        if conversation is not None and conversation_id is not None:
            raise UserError(
                "`conversation` already carries `conversation_id`, so passing both is ambiguous."
            )
        if conversation is not None and not isinstance(conversation, Conversation):
            raise AttributeError("'list' object has no attribute 'new_message_index'")
        return _run_common(
            self, user_prompt, message_history, conversation_id, deps, capabilities
        )

    def run_sync(self, *args, **kwargs) -> AgentRunResult:
        raise RuntimeError("This event loop is already running")


class LegacyAgent(AbstractAgent):
    def __init__(self, *, system_prompt=None):
        self._deps_type = type(None)
        self._output_factory = None
        self._system_prompts = (system_prompt,) if system_prompt else ()
        self.calls = []

    @property
    def deps_type(self):
        return self._deps_type

    async def run(
        self,
        user_prompt: str | None = None,
        *,
        message_history=None,
        deps=None,
    ) -> AgentRunResult:
        return _run_common(self, user_prompt, message_history, None, deps, None)
"""

_STAND_IN_PYDANTIC_AI_INIT = (
    "from pydantic_ai.agent import AbstractAgent, Agent, LegacyAgent, UserError\n"
)


def _write_stand_in_pydantic_ai(root):
    pkg = root / "pydantic_ai"
    pkg.mkdir(exist_ok=True)
    (pkg / "messages.py").write_text(_STAND_IN_PYDANTIC_AI_MESSAGES, encoding="utf-8")
    (pkg / "capabilities.py").write_text(
        _STAND_IN_PYDANTIC_AI_CAPABILITIES, encoding="utf-8"
    )
    (pkg / "agent.py").write_text(_STAND_IN_PYDANTIC_AI_AGENT, encoding="utf-8")
    (pkg / "__init__.py").write_text(_STAND_IN_PYDANTIC_AI_INIT, encoding="utf-8")


@contextlib.contextmanager
def _isolated_modules(*prefixes):
    def _matches(name):
        return any(
            name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes
        )

    saved = {
        name: sys.modules.pop(name) for name in list(sys.modules) if _matches(name)
    }
    try:
        yield
    finally:
        for name in list(sys.modules):
            if _matches(name):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


@pytest.mark.parametrize(
    "entrypoint",
    [
        "pyd_fixture:planner_agent",
        "pyd_fixture:planner_agent.run",
        "pyd_fixture:planner_agent.run_sync",
    ],
    ids=["agent-instance", "bound-run", "bound-run-sync"],
)
def test_pydantic_ai_agent_and_bound_methods_run_multiturn_without_ambiguity(
    tmp_path, monkeypatch, entrypoint
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_fixture.py").write_text(
        "from pydantic_ai import Agent\n"
        "planner_agent = Agent(system_prompt='Be brief.')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_fixture"):
        module = _load_fresh_adapter_module(
            monkeypatch, entrypoint, module_name="cb_adapter_pai"
        )
        cb = module._load_callback()

        turn1 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert turn1["content"] == "turn=1:hello"

        turn2 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": turn1["content"]},
                    {"role": "user", "content": "follow up"},
                ],
                "new_message": {"role": "user", "content": "follow up"},
            },
        )
        assert turn2["content"] == "turn=2:follow up"

        other_thread = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t2",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert other_thread["content"] == "turn=1:hello"


def test_pydantic_ai_rebuilds_history_without_thread_id_after_restart_and_on_retry(
    tmp_path, monkeypatch
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_hist_fixture.py").write_text(
        "from dataclasses import dataclass\n"
        "from pydantic_ai import Agent, LegacyAgent\n"
        "\n"
        "@dataclass\n"
        "class SessionDeps:\n"
        "    turns: int = 0\n"
        "\n"
        "def _count_turns(prompt, history, deps):\n"
        "    deps.turns += 1\n"
        "    return f'turns={deps.turns}:hist={len(history)}:{prompt}'\n"
        "\n"
        "modern_agent = Agent(system_prompt='Be brief.')\n"
        "legacy_agent = LegacyAgent(system_prompt='Be brief.')\n"
        "deps_agent = Agent(deps_type=SessionDeps, output_factory=_count_turns)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_hist_fixture"):
        follow_messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "turn=1:hello"},
            {"role": "user", "content": "follow up"},
        ]

        mod_modern = _load_fresh_adapter_module(
            monkeypatch, "pyd_hist_fixture:modern_agent", module_name="cb_pai_modern"
        )
        cb_modern = mod_modern._load_callback()
        no_tid = _run_adapter_turn(
            mod_modern,
            cb_modern,
            {
                "thread_id": "",
                "messages": follow_messages,
                "new_message": follow_messages[-1],
            },
        )
        assert no_tid["content"] == "turn=2:follow up"
        modern_call = sys.modules["pyd_hist_fixture"].modern_agent.calls[-1]
        assert modern_call["system_prompts"] == ["Be brief."]
        assert modern_call["conversation_id"] is None
        assert modern_call["user_turns"] == 1

        restarted = _run_adapter_turn(
            mod_modern,
            cb_modern,
            {
                "thread_id": "t-restarted",
                "messages": follow_messages,
                "new_message": follow_messages[-1],
            },
        )
        assert restarted["content"] == "turn=2:follow up"
        restarted_call = sys.modules["pyd_hist_fixture"].modern_agent.calls[-1]
        assert restarted_call["system_prompts"] == ["Be brief."]
        assert restarted_call["conversation_id"] == "t-restarted"

        mod_legacy = _load_fresh_adapter_module(
            monkeypatch, "pyd_hist_fixture:legacy_agent", module_name="cb_pai_legacy"
        )
        cb_legacy = mod_legacy._load_callback()
        legacy_reply = _run_adapter_turn(
            mod_legacy,
            cb_legacy,
            {
                "thread_id": "",
                "messages": follow_messages,
                "new_message": follow_messages[-1],
            },
        )
        assert legacy_reply["content"] == "turn=2:follow up"
        legacy_call = sys.modules["pyd_hist_fixture"].legacy_agent.calls[-1]
        assert legacy_call["system_prompts"] == ["Be brief."]
        assert legacy_call["user_turns"] == 1

        mod_deps = _load_fresh_adapter_module(
            monkeypatch, "pyd_hist_fixture:deps_agent", module_name="cb_pai_retry"
        )
        cb_deps = mod_deps._load_callback()
        t1 = _run_adapter_turn(
            mod_deps,
            cb_deps,
            {
                "thread_id": "t-retry",
                "messages": [{"role": "user", "content": "first"}],
                "new_message": {"role": "user", "content": "first"},
            },
        )
        assert t1["content"] == "turns=1:hist=0:first"

        retry_payload = {
            "thread_id": "t-retry",
            "messages": [
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": t1["content"]},
                {"role": "user", "content": "second"},
            ],
            "new_message": {"role": "user", "content": "second"},
        }
        t2_first = _run_adapter_turn(mod_deps, cb_deps, retry_payload)
        t2_retry = _run_adapter_turn(mod_deps, cb_deps, retry_payload)
        assert t2_first["content"] == "turns=2:hist=2:second"
        assert t2_retry["content"] == "turns=2:hist=2:second"


def test_pydantic_ai_agent_instantiates_default_deps_and_skips_required_deps(
    tmp_path, monkeypatch
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_deps_fixture.py").write_text(
        "from dataclasses import dataclass\n"
        "from pydantic_ai import Agent\n"
        "\n"
        "@dataclass\n"
        "class SessionDeps:\n"
        "    label: str = 'guest'\n"
        "    turns: int = 0\n"
        "\n"
        "@dataclass\n"
        "class RequiredDeps:\n"
        "    account_id: int\n"
        "\n"
        "class NoteOutput:\n"
        "    def __init__(self, summary, turns):\n"
        "        self._summary = summary\n"
        "        self._turns = turns\n"
        "    def model_dump(self, **_):\n"
        "        return {'summary': self._summary, 'turns': self._turns}\n"
        "\n"
        "def _deps_output(prompt, history, deps):\n"
        "    deps.turns += 1\n"
        "    return NoteOutput(f'{deps.label}:{prompt}', deps.turns)\n"
        "\n"
        "default_deps_agent = Agent(deps_type=SessionDeps, output_factory=_deps_output)\n"
        "required_deps_agent = Agent(deps_type=RequiredDeps)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_deps_fixture"):
        mod_default = _load_fresh_adapter_module(
            monkeypatch,
            "pyd_deps_fixture:default_deps_agent",
            module_name="cb_pai_default",
        )
        cb_default = mod_default._load_callback()
        r1 = _run_adapter_turn(
            mod_default,
            cb_default,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "status"}],
                "new_message": {"role": "user", "content": "status"},
            },
        )
        assert r1["content"] == json.dumps({"summary": "guest:status", "turns": 1})
        r2 = _run_adapter_turn(
            mod_default,
            cb_default,
            {
                "thread_id": "t1",
                "messages": [
                    {"role": "user", "content": "status"},
                    {"role": "assistant", "content": r1["content"]},
                    {"role": "user", "content": "details"},
                ],
                "new_message": {"role": "user", "content": "details"},
            },
        )
        assert r2["content"] == json.dumps({"summary": "guest:details", "turns": 2})

        mod_req = _load_fresh_adapter_module(
            monkeypatch,
            "pyd_deps_fixture:required_deps_agent",
            module_name="cb_pai_req",
        )
        cb_req = mod_req._load_callback()
        r_req = _run_adapter_turn(
            mod_req,
            cb_req,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "ping"}],
                "new_message": {"role": "user", "content": "ping"},
            },
        )
        assert r_req["content"] == "turn=1:ping"
        assert (
            sys.modules["pyd_deps_fixture"].required_deps_agent.calls[-1]["deps"]
            is None
        )


def test_callback_max_threads_env_configures_eviction_and_rejects_invalid_values(
    tmp_path, monkeypatch, capsys
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_limit_fixture.py").write_text(
        "from dataclasses import dataclass\n"
        "from pydantic_ai import Agent\n"
        "\n"
        "@dataclass\n"
        "class CounterDeps:\n"
        "    turns: int = 0\n"
        "\n"
        "def _reply(prompt, history, deps):\n"
        "    deps.turns += 1\n"
        "    return f'deps={deps.turns}:hist={len(history)}:{prompt}'\n"
        "\n"
        "limit_agent = Agent(deps_type=CounterDeps, output_factory=_reply)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_limit_fixture"):
        monkeypatch.setenv("ALK_CALLBACK_MAX_THREADS", "2")
        module = _load_fresh_adapter_module(
            monkeypatch, "pyd_limit_fixture:limit_agent", module_name="cb_pai_limit"
        )
        assert module.MAX_THREADS == 2
        cb = module._load_callback()

        first_replies = {}
        for tid in ("t1", "t2", "t3"):
            reply = _run_adapter_turn(
                module,
                cb,
                {
                    "thread_id": tid,
                    "messages": [{"role": "user", "content": "start"}],
                    "new_message": {"role": "user", "content": "start"},
                },
            )
            assert reply["content"] == "deps=1:hist=0:start"
            first_replies[tid] = reply["content"]

        def _follow(tid):
            return _run_adapter_turn(
                module,
                cb,
                {
                    "thread_id": tid,
                    "messages": [
                        {"role": "user", "content": "start"},
                        {"role": "assistant", "content": first_replies[tid]},
                        {"role": "user", "content": "next"},
                    ],
                    "new_message": {"role": "user", "content": "next"},
                },
            )["content"]

        # t2 and t3 remain cached (native deps preserved); t1 was evicted and rebuilds history.
        assert _follow("t2") == "deps=2:hist=2:next"
        assert _follow("t3") == "deps=2:hist=2:next"
        assert _follow("t1") == "deps=1:hist=2:next"

        for idx, bad_value in enumerate(("0", "-3", "not-a-number")):
            monkeypatch.setenv("ALK_CALLBACK_MAX_THREADS", bad_value)
            bad_mod = _load_fresh_adapter_module(
                monkeypatch,
                "pyd_limit_fixture:limit_agent",
                module_name=f"cb_pai_bad_{idx}",
            )
            assert bad_mod.MAX_THREADS == bad_mod.DEFAULT_MAX_THREADS == 256
            assert "callback_max_threads_invalid" in capsys.readouterr().err


_STAND_IN_OPENAI_AGENTS = """
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

TContext = TypeVar("TContext")


@dataclass
class AgentBase(Generic[TContext]):
    name: str


@dataclass
class RealtimeAgent(AgentBase[TContext], Generic[TContext]):
    pass


@dataclass
class Agent(AgentBase[TContext], Generic[TContext]):
    handoffs: list = field(default_factory=list)
    handler: Any = None


@dataclass
class Handoff:
    _agent_ref: Any


@dataclass
class RunResult:
    final_output: Any
    last_agent: Agent
    _items: list

    def to_input_list(self):
        return list(self._items)


class Runner:
    calls = []

    @classmethod
    async def run(cls, starting_agent, input, *, context=None):
        cls.calls.append((starting_agent.name, list(input), context))
        return starting_agent.handler(starting_agent, list(input), context)
"""


def test_openai_agents_sdk_agent_runs_via_runner_with_context_and_handoffs(
    tmp_path, monkeypatch
):
    (tmp_path / "agents.py").write_text(_STAND_IN_OPENAI_AGENTS, encoding="utf-8")
    (tmp_path / "oai_fixture.py").write_text(
        "from __future__ import annotations\n"
        "import weakref\n"
        "from dataclasses import dataclass\n"
        "from agents import Agent, Handoff, RunResult\n"
        "\n"
        "@dataclass\n"
        "class TaskContext:\n"
        "    stage: str | None = None\n"
        "    choice: str | None = None\n"
        "\n"
        "def _worker_handler(agent, items, context):\n"
        "    assert context is not None and context.stage is not None\n"
        "    last = items[-1]['content']\n"
        "    previous, context.choice = context.choice, last\n"
        "    reply = f'picked {last} at {context.stage} (prev={previous}, items={len(items)})'\n"
        "    return RunResult(\n"
        "        final_output=reply,\n"
        "        last_agent=agent,\n"
        "        _items=[*items, {'role': 'assistant', 'content': reply}],\n"
        "    )\n"
        "\n"
        "worker_agent = Agent[TaskContext](name='Worker', handler=_worker_handler)\n"
        "\n"
        "def _router_handler(agent, items, context):\n"
        "    assert context is not None\n"
        "    context.stage = 'STG-1'\n"
        "    reply = f'routed (items={len(items)})'\n"
        "    return RunResult(\n"
        "        final_output=reply,\n"
        "        last_agent=worker_agent,\n"
        "        _items=[*items, {'role': 'assistant', 'content': reply}],\n"
        "    )\n"
        "\n"
        "router_agent = Agent[TaskContext](\n"
        "    name='Router',\n"
        "    handoffs=[worker_agent],\n"
        "    handler=_router_handler,\n"
        ")\n"
        "untyped_router = Agent(\n"
        "    name='UntypedRouter',\n"
        "    handoffs=[Handoff(_agent_ref=weakref.ref(worker_agent))],\n"
        "    handler=_router_handler,\n"
        ")\n"
        "\n"
        "@dataclass\n"
        "class RequiredCtx:\n"
        "    token: str\n"
        "\n"
        "def _simple_handler(agent, items, context):\n"
        "    reply = f'ctx={context} msg={items[-1][\"content\"]} items={len(items)}'\n"
        "    return RunResult(\n"
        "        final_output=reply,\n"
        "        last_agent=agent,\n"
        "        _items=[*items, {'role': 'assistant', 'content': reply}],\n"
        "    )\n"
        "\n"
        "required_ctx_agent = Agent[RequiredCtx](name='Req', handler=_simple_handler)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("agents", "oai_fixture"):
        module = _load_fresh_adapter_module(
            monkeypatch, "oai_fixture:router_agent", module_name="cb_adapter_oai"
        )
        cb = module._load_callback()

        t1 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "call-1",
                "messages": [{"role": "user", "content": "pick option"}],
                "new_message": {"role": "user", "content": "pick option"},
            },
        )
        assert t1["content"] == "routed (items=1)"

        turn2_payload = {
            "thread_id": "call-1",
            "messages": [
                {"role": "user", "content": "pick option"},
                {"role": "assistant", "content": t1["content"]},
                {"role": "user", "content": "opt-A"},
            ],
            "new_message": {"role": "user", "content": "opt-A"},
        }
        t2 = _run_adapter_turn(module, cb, turn2_payload)
        assert t2["content"] == "picked opt-A at STG-1 (prev=None, items=3)"

        # Retrying turn 2 must reuse turn 1's state and unmutated context, not turn 2's first attempt.
        t2_retry = _run_adapter_turn(module, cb, turn2_payload)
        assert t2_retry["content"] == "picked opt-A at STG-1 (prev=None, items=3)"

        # Without thread_id or after a restart, prior messages are rebuilt from the kit's history.
        no_tid = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "",
                "messages": turn2_payload["messages"],
                "new_message": turn2_payload["new_message"],
            },
        )
        assert no_tid["content"] == "routed (items=3)"

        mod_restarted = _load_fresh_adapter_module(
            monkeypatch,
            "oai_fixture:router_agent",
            module_name="cb_adapter_oai_restart",
        )
        cb_restarted = mod_restarted._load_callback()
        restarted = _run_adapter_turn(mod_restarted, cb_restarted, turn2_payload)
        assert restarted["content"] == "routed (items=3)"

        # A separate thread_id starts back at router_agent with a fresh context.
        other = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "call-2",
                "messages": [{"role": "user", "content": "new task"}],
                "new_message": {"role": "user", "content": "new task"},
            },
        )
        assert other["content"] == "routed (items=1)"

        # Context schema inferred through a Handoff wrapper's weakref.
        mod_untyped = _load_fresh_adapter_module(
            monkeypatch,
            "oai_fixture:untyped_router",
            module_name="cb_adapter_oai_untyped",
        )
        cb_untyped = mod_untyped._load_callback()
        r_untyped = _run_adapter_turn(
            mod_untyped,
            cb_untyped,
            {
                "thread_id": "call-u",
                "messages": [{"role": "user", "content": "pick option"}],
                "new_message": {"role": "user", "content": "pick option"},
            },
        )
        assert r_untyped["content"] == "routed (items=1)"

        # An agent whose context schema requires arguments still runs without crashing.
        mod_req = _load_fresh_adapter_module(
            monkeypatch,
            "oai_fixture:required_ctx_agent",
            module_name="cb_adapter_oai_req",
        )
        cb_req = mod_req._load_callback()
        r_req = _run_adapter_turn(
            mod_req,
            cb_req,
            {
                "thread_id": "call-3",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert r_req["content"] == "ctx=None msg=hello items=1"


def _serve_custom(tmp_path, files, entrypoint):
    for rel_path, content in files.items():
        path = tmp_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    script = tmp_path / "adapter.py"
    script.write_text(ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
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
        process.terminate()
        process.wait(timeout=10)
        pytest.fail("adapter did not answer /health in time")
    yield base
    process.terminate()
    process.wait(timeout=10)
    if process.stderr is not None:
        process.stderr.close()


def test_http_adapter_serves_pydantic_ai_and_openai_agents_end_to_end(tmp_path):
    pai_dir = tmp_path / "pai"
    pai_served = _serve_custom(
        pai_dir,
        {
            "pydantic_ai/messages.py": _STAND_IN_PYDANTIC_AI_MESSAGES,
            "pydantic_ai/capabilities.py": _STAND_IN_PYDANTIC_AI_CAPABILITIES,
            "pydantic_ai/agent.py": _STAND_IN_PYDANTIC_AI_AGENT,
            "pydantic_ai/__init__.py": _STAND_IN_PYDANTIC_AI_INIT,
            "pyd_http_mod.py": "from pydantic_ai import Agent\nhelper_agent = Agent()\n",
        },
        "pyd_http_mod:helper_agent",
    )
    try:
        base = next(pai_served)
        assert _ask(base) == "turn=1:hello"
    finally:
        next(pai_served, None)

    oai_dir = tmp_path / "oai"
    oai_served = _serve_custom(
        oai_dir,
        {
            "agents.py": _STAND_IN_OPENAI_AGENTS,
            "oai_http_mod.py": (
                "from agents import Agent, RunResult\n"
                "def _h(agent, items, context):\n"
                "    return RunResult(final_output='hi:' + items[-1]['content'], last_agent=agent, _items=items)\n"
                "router_agent = Agent(name='Router', handler=_h)\n"
            ),
        },
        "oai_http_mod:router_agent",
    )
    try:
        base = next(oai_served)
        assert _ask(base) == "hi:hello"
    finally:
        next(oai_served, None)


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        ("pyd_sub_fixture:SyncStrAgent", "sync-str:hello"),
        ("pyd_sub_fixture:SyncStrAgent.run", "sync-str:hello"),
        ("pyd_sub_fixture:sync_str_agent", "sync-str:hello"),
        ("pyd_sub_fixture:sync_str_agent.run", "sync-str:hello"),
        ("pyd_sub_fixture:AsyncStrAgent", "async-str:hello"),
        ("pyd_sub_fixture:async_str_agent", "async-str:hello"),
        ("pyd_sub_fixture:async_str_agent.run", "async-str:hello"),
        ("pyd_sub_fixture:AsyncDictAgent", "async-dict:hello"),
        ("pyd_sub_fixture:async_dict_agent", "async-dict:hello"),
        ("pyd_sub_fixture:async_dict_agent.run", "async-dict:hello"),
        ("pyd_sub_fixture:RunSyncStrAgent.run_sync", "run-sync-str:hello"),
        ("pyd_sub_fixture:run_sync_str_agent.run_sync", "run-sync-str:hello"),
        ("pyd_sub_fixture:AsyncKwargsStrAgent", "kw-str:hello"),
        ("pyd_sub_fixture:async_kwargs_str_agent.run", "kw-str:hello"),
        ("pyd_sub_fixture:HistoryStrAgent", "hist-str:hello"),
        ("pyd_sub_fixture:history_str_agent", "hist-str:hello"),
        ("pyd_sub_fixture:history_str_agent.run", "hist-str:hello"),
    ],
)
def test_pydantic_ai_subclass_with_overridden_run_or_run_sync_uses_plain_path(
    tmp_path, monkeypatch, entrypoint, expected
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_sub_fixture.py").write_text(
        "from pydantic_ai import Agent\n"
        "\n"
        "class SyncStrAgent(Agent):\n"
        "    def run(self, message):\n"
        "        return f'sync-str:{message}'\n"
        "\n"
        "class AsyncStrAgent(Agent):\n"
        "    async def run(self, message):\n"
        "        return f'async-str:{message}'\n"
        "\n"
        "class AsyncDictAgent(Agent):\n"
        "    async def run(self, message):\n"
        "        return {'content': f'async-dict:{message}'}\n"
        "\n"
        "class RunSyncStrAgent(Agent):\n"
        "    def run_sync(self, message):\n"
        "        return f'run-sync-str:{message}'\n"
        "\n"
        "class AsyncKwargsStrAgent(Agent):\n"
        "    async def run(self, user_prompt, **kwargs):\n"
        "        return f'kw-str:{user_prompt}'\n"
        "\n"
        "class HistoryStrAgent(Agent):\n"
        "    async def run(self, user_prompt=None, *, message_history=None):\n"
        "        return f'hist-str:{user_prompt}'\n"
        "\n"
        "sync_str_agent = SyncStrAgent()\n"
        "async_str_agent = AsyncStrAgent()\n"
        "async_dict_agent = AsyncDictAgent()\n"
        "run_sync_str_agent = RunSyncStrAgent()\n"
        "async_kwargs_str_agent = AsyncKwargsStrAgent()\n"
        "history_str_agent = HistoryStrAgent()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_sub_fixture"):
        module = _load_fresh_adapter_module(
            monkeypatch,
            entrypoint,
            module_name=f"cb_pai_sub_{entrypoint.replace(':', '_').replace('.', '_')}",
        )
        cb = module._load_callback()
        turn1 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert turn1["content"] == expected
        turn2 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": turn1["content"]},
                    {"role": "user", "content": "next"},
                ],
                "new_message": {"role": "user", "content": "next"},
            },
        )
        assert turn2["content"] == expected.replace("hello", "next")


@pytest.mark.parametrize(
    "entrypoint",
    [
        "pyd_fw_sub:DomainAgent",
        "pyd_fw_sub:domain_agent",
        "pyd_fw_sub:domain_agent.run",
        "pyd_fw_sub:domain_agent.run_sync",
        "pyd_fw_sub:delegating_agent",
        "pyd_fw_sub:delegating_agent.run",
        "pyd_fw_sub:delegating_agent.run_sync",
    ],
)
def test_pydantic_ai_non_overriding_and_delegating_subclasses_keep_framework_wrapping(
    tmp_path, monkeypatch, entrypoint
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_fw_sub.py").write_text(
        "from pydantic_ai import Agent\n"
        "\n"
        "class DomainAgent(Agent):\n"
        "    def __init__(self):\n"
        "        super().__init__(system_prompt='Be brief.')\n"
        "\n"
        "class DelegatingAgent(Agent):\n"
        "    def __init__(self):\n"
        "        super().__init__(system_prompt='Be brief.')\n"
        "        self.seen = []\n"
        "\n"
        "    async def run(\n"
        "        self,\n"
        "        user_prompt=None,\n"
        "        *,\n"
        "        message_history=None,\n"
        "        conversation_id=None,\n"
        "        deps=None,\n"
        "        capabilities=None,\n"
        "    ):\n"
        "        self.seen.append(user_prompt)\n"
        "        return await super().run(\n"
        "            user_prompt,\n"
        "            message_history=message_history,\n"
        "            conversation_id=conversation_id,\n"
        "            deps=deps,\n"
        "            capabilities=capabilities,\n"
        "        )\n"
        "\n"
        "domain_agent = DomainAgent()\n"
        "delegating_agent = DelegatingAgent()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_fw_sub"):
        module = _load_fresh_adapter_module(
            monkeypatch,
            entrypoint,
            module_name=f"cb_pai_fw_{entrypoint.replace(':', '_').replace('.', '_')}",
        )
        cb = module._load_callback()
        turn1 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert turn1["content"] == "turn=1:hello"
        turn2 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": turn1["content"]},
                    {"role": "user", "content": "follow up"},
                ],
                "new_message": {"role": "user", "content": "follow up"},
            },
        )
        assert turn2["content"] == "turn=2:follow up"


@pytest.mark.parametrize(
    ("entrypoint", "expected_t1", "expected_t2"),
    [
        (
            "pyd_bind_sub:kwargs_super",
            "deps=default:turn=1:hello",
            "deps=default:turn=2:next",
        ),
        (
            "pyd_bind_sub:kwargs_super.run",
            "deps=default:turn=1:hello",
            "deps=default:turn=2:next",
        ),
        ("pyd_bind_sub:varargs_super", "turn=1:hello", "turn=2:next"),
        ("pyd_bind_sub:varargs_super.run", "turn=1:hello", "turn=2:next"),
        ("pyd_bind_sub:sync_def_coro", "turn=1:hello", "turn=2:next"),
        ("pyd_bind_sub:sync_def_coro.run", "turn=1:hello", "turn=2:next"),
        ("pyd_bind_sub:wrapped_coro", "turn=1:hello", "turn=2:next"),
        ("pyd_bind_sub:wrapped_coro.run", "turn=1:hello", "turn=2:next"),
        (
            "pyd_bind_sub:sync_super_agent.run_sync",
            "sync:turn=1:hello",
            "sync:turn=2:next",
        ),
        ("pyd_bind_sub:plain_question", "plain:hello", "plain:next"),
        ("pyd_bind_sub:plain_question.run", "plain:hello", "plain:next"),
        ("pyd_bind_sub:str_kwargs", "str-hist=0:hello", "str-hist=2:next"),
        ("pyd_bind_sub:str_kwargs.run", "str-hist=0:hello", "str-hist=2:next"),
    ],
)
def test_pydantic_ai_bind_check_preserves_history_across_subclass_override_shapes(
    tmp_path, monkeypatch, entrypoint, expected_t1, expected_t2
):
    _write_stand_in_pydantic_ai(tmp_path)
    (tmp_path / "pyd_bind_sub.py").write_text(
        "import asyncio\n"
        "import functools\n"
        "from dataclasses import dataclass\n"
        "from pydantic_ai import Agent\n"
        "\n"
        "@dataclass\n"
        "class DefaultDeps:\n"
        "    tag: str = 'default'\n"
        "\n"
        "class KwargsSuperAgent(Agent):\n"
        "    def __init__(self):\n"
        "        super().__init__(\n"
        "            deps_type=DefaultDeps,\n"
        "            output_factory=lambda prompt, hist, deps: (\n"
        '                f\'deps={deps.tag if deps else None}:turn={sum(1 for m in hist for p in m.parts if hasattr(p, "content") and type(p).__name__ == "UserPromptPart") + 1}:{prompt}\'\n'
        "            ),\n"
        "        )\n"
        "    async def run(self, user_prompt, **kwargs):\n"
        "        return await super().run(user_prompt, **kwargs)\n"
        "\n"
        "class VarargsSuperAgent(Agent):\n"
        "    async def run(self, *args, **kwargs):\n"
        "        return await super().run(*args, **kwargs)\n"
        "\n"
        "class SyncDefReturningCoroAgent(Agent):\n"
        "    def run(self, user_prompt, **kwargs):\n"
        "        return super().run(user_prompt, **kwargs)\n"
        "\n"
        "def _keep_wraps(fn):\n"
        "    @functools.wraps(fn)\n"
        "    def wrapper(self, user_prompt, **kwargs):\n"
        "        return fn(self, user_prompt, **kwargs)\n"
        "    return wrapper\n"
        "\n"
        "class WrappedCoroAgent(Agent):\n"
        "    @_keep_wraps\n"
        "    def run(self, user_prompt, **kwargs):\n"
        "        return super().run(user_prompt, **kwargs)\n"
        "\n"
        "class SyncBaseAgent(Agent):\n"
        "    def run_sync(self, user_prompt, **kwargs):\n"
        "        res = asyncio.run(self.run(user_prompt, **kwargs))\n"
        "        res.output = f'sync:{res.output}'\n"
        "        return res\n"
        "\n"
        "class SyncSuperOverrideAgent(SyncBaseAgent):\n"
        "    def run_sync(self, user_prompt, **kw):\n"
        "        return super().run_sync(user_prompt, **kw)\n"
        "\n"
        "class PlainQuestionAgent(Agent):\n"
        "    def run(self, question):\n"
        "        return f'plain:{question}'\n"
        "\n"
        "class StrWithKwargsAgent(Agent):\n"
        "    def run(self, question, **kwargs):\n"
        "        hist = kwargs.get('message_history') or []\n"
        "        return f'str-hist={len(hist)}:{question}'\n"
        "\n"
        "kwargs_super = KwargsSuperAgent()\n"
        "varargs_super = VarargsSuperAgent()\n"
        "sync_def_coro = SyncDefReturningCoroAgent()\n"
        "wrapped_coro = WrappedCoroAgent()\n"
        "sync_super_agent = SyncSuperOverrideAgent()\n"
        "plain_question = PlainQuestionAgent()\n"
        "str_kwargs = StrWithKwargsAgent()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("pydantic_ai", "pyd_bind_sub"):
        module = _load_fresh_adapter_module(
            monkeypatch,
            entrypoint,
            module_name=f"cb_pai_bind_{entrypoint.replace(':', '_').replace('.', '_')}",
        )
        cb = module._load_callback()
        turn1 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert turn1["content"] == expected_t1
        turn2 = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": turn1["content"]},
                    {"role": "user", "content": "next"},
                ],
                "new_message": {"role": "user", "content": "next"},
            },
        )
        assert turn2["content"] == expected_t2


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


# --- Hayhooks pipeline wrappers: setup(), the run methods and their streams. ---


_STAND_IN_HAYHOOKS = """
from abc import ABC, abstractmethod


class BasePipelineWrapper(ABC):
    @abstractmethod
    def setup(self):
        pass

    def run_api(self):
        raise NotImplementedError("run_api not implemented")

    async def run_api_async(self):
        raise NotImplementedError("run_api_async not implemented")

    def run_chat_completion(self, model, messages, body):
        raise NotImplementedError("run_chat_completion not implemented")

    async def run_chat_completion_async(self, model, messages, body):
        raise NotImplementedError("run_chat_completion_async not implemented")
"""

_HAYHOOKS_WRAPPERS = """
from dataclasses import dataclass, field

from hayhooks import BasePipelineWrapper


@dataclass
class StreamingChunk:
    content: str
    meta: dict = field(default_factory=dict)
    index: int = None
    tool_calls: list = None
    tool_call_result: object = None
    start: bool = False
    finish_reason: str = None
    reasoning: object = None


@dataclass
class StatusEvent:
    type: str
    data: dict


@dataclass
class WholeMessage:
    role: str
    content: str


CHUNKS = [
    StreamingChunk("The ", start=True),
    StreamingChunk("answer "),
    StreamingChunk("is 42"),
    StreamingChunk("", finish_reason="stop"),
]
STREAMS = {
    "chunks": CHUNKS,
    "strings": ["The ", "answer ", "is 42"],
    "repeated_piece": [StreamingChunk("4"), StreamingChunk("4")],
    "chunks_and_events": [StatusEvent("status", {"description": "searching"}), *CHUNKS],
    "chunks_then_a_message": [*CHUNKS, WholeMessage("assistant", "The answer is 42")],
    "chunks_then_a_dict": [*CHUNKS, {"content": "The answer is 42"}],
    "strings_then_a_dict": ["The ", "answer ", "is 42", {"content": "The answer is 42"}],
    "dicts_ending_on_the_answer": [{"content": "The "}, {"content": "The answer is 42"}],
    "one_message": [WholeMessage("assistant", "The answer is 42")],
    "empty_chunks": [StreamingChunk(""), StreamingChunk("", finish_reason="stop")],
    "empty_chunks_then_meta": [StreamingChunk(""), {"status": "done"}],
    "empty_strings_then_meta": ["", {"status": "done"}],
    "nothing": [],
}


class Wrapper(BasePipelineWrapper):
    setups = 0

    def setup(self):
        self.setups += 1


class ApiWrapper(Wrapper):
    def run_api(self, query, image_path=None):
        return f"api:setup={self.setups}:{query}"


class ApiAndChatWrapper(Wrapper):
    def run_api(self, query):
        return f"api:setup={self.setups}:{query}"

    def run_chat_completion(self, model, messages, body):
        assert body["model"] == model and body["messages"] == messages
        joined = "|".join(m["content"] for m in messages)
        return f"chat:setup={self.setups}:{joined}"


class ApiAndAsyncChatWrapper(Wrapper):
    def run_api(self, query):
        return f"api:setup={self.setups}:{query}"

    async def run_chat_completion_async(self, model, messages, body):
        assert body["model"] == model and body["messages"] == messages
        joined = "|".join(m["content"] for m in messages)
        return f"async-chat:setup={self.setups}:{joined}"


class AsyncApiAndChatWrapper(Wrapper):
    async def run_api_async(self, query):
        return f"async-api:setup={self.setups}:{query}"

    def run_chat_completion(self, model, messages, body):
        joined = "|".join(m["content"] for m in messages)
        return f"chat:setup={self.setups}:{joined}"


class AsyncApiWrapper(Wrapper):
    async def run_api_async(self, query):
        return f"async-api:setup={self.setups}:{query}"


class ChatWrapper(Wrapper):
    def run_chat_completion(self, model, messages, body):
        assert body["model"] == model and body["messages"] == messages
        return f"chat:setup={self.setups}:{messages[-1]['content']}"


class HelperMethodWrapper(Wrapper):
    def process(self, text):
        return f"helper:{text}"

    def run_api(self, query):
        return f"api:setup={self.setups}:{query}"


class HelperChatWrapper(Wrapper):
    def run(self, text):
        return f"helper:{text}"

    def run_chat_completion(self, model, messages, body):
        return f"chat:setup={self.setups}:{messages[-1]['content']}"


class ModelWrapper(Wrapper):
    def run_chat_completion(self, model, messages, body):
        return model


class NeedsArgSetup(BasePipelineWrapper):
    def setup(self, config):
        raise AssertionError("a setup that needs an argument must not be called")

    def run_api(self, query):
        return f"req-arg:{query}"


class StreamWrapper(Wrapper):
    def run_chat_completion(self, model, messages, body):
        return (item for item in STREAMS[messages[-1]["content"]])


class AsyncStreamWrapper(Wrapper):
    async def run_chat_completion_async(self, model, messages, body):
        async def stream():
            for item in STREAMS[messages[-1]["content"]]:
                yield item

        return stream()


class AsyncGeneratorWrapper(Wrapper):
    async def run_chat_completion_async(self, model, messages, body):
        for item in STREAMS[messages[-1]["content"]]:
            yield item


class ApiStreamWrapper(Wrapper):
    def run_api(self, query):
        yield from STREAMS[query]


class PlainAgent:
    def setup(self):
        raise AssertionError("a plain class's setup must not be called")

    def run_api(self, query):
        return f"plain:{query}"

    def run_chat_completion(self, messages, model=None, body=None):
        yield from STREAMS[messages[-1]["content"]]


class PlainRunAgent(PlainAgent):
    def run(self, query):
        return f"plain-run:{query}"
"""


def _hayhooks_turn(
    tmp_path, monkeypatch, entrypoint, text="weather in Paris", history=None
):
    import asyncio

    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_mod.py").write_text(_HAYHOOKS_WRAPPERS, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("hayhooks", "hh_mod"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", f"hh_mod:{entrypoint}")
    spec = importlib.util.spec_from_file_location("cb_hayhooks", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.CALLBACK = module._load_callback()
    message = {"role": "user", "content": text}
    messages = [*(history or []), message]
    payload = {"thread_id": "t1", "messages": messages, "new_message": message}

    async def turn():
        module.LOOP = asyncio.get_running_loop()
        return await asyncio.to_thread(module._invoke, payload)

    return asyncio.run(turn())["content"]


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        ("ApiWrapper", "api:setup=1:weather in Paris"),
        ("ApiWrapper.run_api", "api:setup=1:weather in Paris"),
        ("AsyncApiWrapper", "async-api:setup=1:weather in Paris"),
        ("AsyncApiWrapper.run_api_async", "async-api:setup=1:weather in Paris"),
        ("ChatWrapper", "chat:setup=1:weather in Paris"),
        ("ChatWrapper.run_chat_completion", "chat:setup=1:weather in Paris"),
        ("HelperMethodWrapper", "api:setup=1:weather in Paris"),
        ("HelperChatWrapper", "chat:setup=1:weather in Paris"),
        ("NeedsArgSetup.run_api", "req-arg:weather in Paris"),
    ],
)
def test_a_hayhooks_wrapper_is_set_up_once_and_runs_the_method_it_overrides(
    tmp_path, monkeypatch, entrypoint, expected
):
    assert _hayhooks_turn(tmp_path, monkeypatch, entrypoint) == expected


@pytest.mark.parametrize(
    ("entrypoint", "single_expected", "multi_expected"),
    [
        ("ApiAndChatWrapper", "chat:setup=1:second", "chat:setup=1:first|reply|second"),
        (
            "ApiAndAsyncChatWrapper",
            "async-chat:setup=1:second",
            "async-chat:setup=1:first|reply|second",
        ),
        (
            "AsyncApiAndChatWrapper",
            "chat:setup=1:second",
            "chat:setup=1:first|reply|second",
        ),
        (
            "ApiAndChatWrapper.run_api",
            "chat:setup=1:second",
            "chat:setup=1:first|reply|second",
        ),
    ],
)
def test_a_hayhooks_wrapper_overriding_chat_and_api_prefers_chat_and_keeps_history(
    tmp_path, monkeypatch, entrypoint, single_expected, multi_expected
):
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
    ]
    assert (
        _hayhooks_turn(tmp_path, monkeypatch, entrypoint, text="second")
        == single_expected
    )
    assert (
        _hayhooks_turn(
            tmp_path, monkeypatch, entrypoint, text="second", history=history
        )
        == multi_expected
    )


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ("chunks", "The answer is 42"),
        ("strings", "The answer is 42"),
        ("repeated_piece", "44"),
        ("chunks_and_events", "The answer is 42"),
        ("chunks_then_a_message", "The answer is 42"),
        ("chunks_then_a_dict", "The answer is 42"),
        ("strings_then_a_dict", "The answer is 42"),
        ("dicts_ending_on_the_answer", "The answer is 42"),
        ("one_message", "The answer is 42"),
        ("empty_chunks", ""),
        ("empty_chunks_then_meta", ""),
        ("empty_strings_then_meta", ""),
        ("nothing", ""),
    ],
)
@pytest.mark.parametrize(
    "entrypoint",
    [
        "StreamWrapper",
        "StreamWrapper.run_chat_completion",
        "AsyncStreamWrapper",
        "AsyncGeneratorWrapper.run_chat_completion_async",
        "ApiStreamWrapper",
    ],
)
def test_a_hayhooks_stream_is_read_as_one_reply(
    tmp_path, monkeypatch, entrypoint, stream, expected
):
    assert _hayhooks_turn(tmp_path, monkeypatch, entrypoint, stream) == expected


def test_a_hayhooks_model_label_does_not_come_from_a_provider_variable(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    label = _hayhooks_turn(tmp_path, monkeypatch, "ModelWrapper")
    monkeypatch.setenv("OPENAI_MODEL", "provider-model")
    assert label and _hayhooks_turn(tmp_path, monkeypatch, "ModelWrapper") == label


@pytest.mark.parametrize(
    ("entrypoint", "text", "expected"),
    [
        ("PlainAgent.run_api", "hi", "plain:hi"),
        ("PlainRunAgent", "hi", "plain-run:hi"),
        ("PlainAgent.run_chat_completion", "strings", "is 42"),
        ("PlainAgent.run_chat_completion", "chunks_then_a_dict", "The answer is 42"),
    ],
)
def test_a_plain_class_with_hayhooks_method_names_is_not_a_hayhooks_wrapper(
    tmp_path, monkeypatch, entrypoint, text, expected
):
    assert _hayhooks_turn(tmp_path, monkeypatch, entrypoint, text) == expected


def test_a_plain_class_with_only_hayhooks_method_names_must_name_its_method(
    tmp_path, monkeypatch
):
    with pytest.raises(RuntimeError):
        _hayhooks_turn(tmp_path, monkeypatch, "PlainAgent")


@pytest.mark.parametrize(
    ("entrypoint", "text", "expected"),
    [
        ("ApiWrapper", "hello", "api:setup=1:hello"),
        ("ApiWrapper.run_api", "hello", "api:setup=1:hello"),
        ("StreamWrapper", "chunks", "The answer is 42"),
        ("StreamWrapper.run_chat_completion", "chunks", "The answer is 42"),
    ],
)
def test_a_served_hayhooks_wrapper_answers_over_http(
    tmp_path, entrypoint, text, expected
):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_mod.py").write_text(_HAYHOOKS_WRAPPERS, encoding="utf-8")
    served = _serve(tmp_path, f"hh_mod:{entrypoint}")
    try:
        body = json.dumps(
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": text}],
                "new_message": {"role": "user", "content": text},
            }
        ).encode()
        request = urllib.request.Request(
            f"{next(served)}/invoke",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            assert json.loads(response.read())["content"] == expected
    finally:
        next(served, None)


_HAYHOOKS_FILLABLE_WRAPPERS = """
from hayhooks import BasePipelineWrapper


class BaseWrapper(BasePipelineWrapper):
    setups = 0

    def setup(self):
        self.setups += 1


class RunAndUnfillableApiWrapper(BaseWrapper):
    def run(self, message):
        return f"run:setup={self.setups}:{message}"

    def run_api(self, urls, question):
        return f"api:{urls}:{question}"


class RunAndUnfillableQueryApiWrapper(BaseWrapper):
    def run(self, message):
        return f"run:setup={self.setups}:{message}"

    def run_api(self, urls, query):
        return f"api:{urls}:{query}"


class AsyncRunAndUnfillableAsyncApiWrapper(BaseWrapper):
    async def run(self, message):
        return f"async-run:setup={self.setups}:{message}"

    async def run_api_async(self, urls, question):
        return f"async-api:{urls}:{question}"


class UnfillableApiAndChatWrapper(BaseWrapper):
    def run_api(self, urls, question):
        return f"api:{urls}:{question}"

    def run_chat_completion(self, model, messages, body):
        joined = "|".join(m["content"] for m in messages)
        return f"chat:setup={self.setups}:{joined}"


class FillableApiAndUnfillableChatWrapper(BaseWrapper):
    def run_api(self, query):
        return f"api:setup={self.setups}:{query}"

    def run_chat_completion(self, model, messages, body, tenant_id):
        return f"chat:{tenant_id}:{messages[-1]['content']}"


class FillableApiAndChatWrapper(BaseWrapper):
    def run_api(self, query):
        return f"api:setup={self.setups}:{query}"

    def run_chat_completion(self, model, messages, body):
        assert body["model"] == model and body["messages"] == messages
        joined = "|".join(m["content"] for m in messages)
        return f"chat:setup={self.setups}:{joined}"


class ApiOnlyFillableWrapper(BaseWrapper):
    def run_api(self, query):
        return f"api-only:setup={self.setups}:{query}"


class ApiOnlyUnfillableWrapper(BaseWrapper):
    def run_api(self, urls, question):
        return f"api:{urls}:{question}"
"""


def _hayhooks_fillable_turn(
    tmp_path,
    monkeypatch,
    entrypoint,
    text="weather in Paris",
    history=None,
    method_order=None,
):
    import asyncio

    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_fill_mod.py").write_text(
        _HAYHOOKS_FILLABLE_WRAPPERS, encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("hayhooks", "hh_fill_mod"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", f"hh_fill_mod:{entrypoint}")
    spec = importlib.util.spec_from_file_location("cb_hayhooks_fill", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if method_order is not None:
        monkeypatch.setattr(module, "_HAYHOOKS_RUN_METHODS", method_order)
    module.CALLBACK = module._load_callback()
    message = {"role": "user", "content": text}
    messages = [*(history or []), message]
    payload = {"thread_id": "t1", "messages": messages, "new_message": message}

    async def turn():
        module.LOOP = asyncio.get_running_loop()
        return await asyncio.to_thread(module._invoke, payload)

    return asyncio.run(turn())["content"]


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        ("RunAndUnfillableApiWrapper", "run:setup=1:weather in Paris"),
        ("RunAndUnfillableQueryApiWrapper", "run:setup=1:weather in Paris"),
        ("AsyncRunAndUnfillableAsyncApiWrapper", "async-run:setup=1:weather in Paris"),
        ("UnfillableApiAndChatWrapper", "chat:setup=1:weather in Paris"),
        ("FillableApiAndUnfillableChatWrapper", "api:setup=1:weather in Paris"),
        ("ApiOnlyFillableWrapper", "api-only:setup=1:weather in Paris"),
        ("FillableApiAndChatWrapper.run_api", "chat:setup=1:weather in Paris"),
    ],
)
def test_hayhooks_wrapper_prefers_fillable_run_method(
    tmp_path, monkeypatch, entrypoint, expected
):
    assert _hayhooks_fillable_turn(tmp_path, monkeypatch, entrypoint) == expected


def test_hayhooks_wrapper_respects_chat_first_priority_when_both_are_fillable(
    tmp_path, monkeypatch
):
    chat_first = (
        "run_chat_completion",
        "run_chat_completion_async",
        "run_api",
        "run_api_async",
    )
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
    ]
    assert (
        _hayhooks_fillable_turn(
            tmp_path,
            monkeypatch,
            "FillableApiAndChatWrapper",
            text="second",
            history=history,
            method_order=chat_first,
        )
        == "chat:setup=1:first|reply|second"
    )
    assert (
        _hayhooks_fillable_turn(
            tmp_path,
            monkeypatch,
            "FillableApiAndUnfillableChatWrapper",
            text="second",
            history=history,
            method_order=chat_first,
        )
        == "api:setup=1:second"
    )


def test_hayhooks_wrapper_with_only_unfillable_run_api_still_selects_run_api(
    tmp_path, monkeypatch
):
    with pytest.raises(TypeError) as exc_info:
        _hayhooks_fillable_turn(tmp_path, monkeypatch, "ApiOnlyUnfillableWrapper")
    assert "'run_api'" in str(exc_info.value) and "'question'" in str(exc_info.value)


def test_hayhooks_unfillable_run_api_beats_none_tier_chat_but_not_guess_or_plain_run(
    tmp_path, monkeypatch
):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_unfill_api_fixture.py").write_text(
        "import functools\n"
        "from hayhooks import BasePipelineWrapper\n"
        "\n"
        "def _with_wraps(fn):\n"
        "    @functools.wraps(fn)\n"
        "    def wrapper(self, *args, **kwargs):\n"
        "        return fn(self, *args, **kwargs)\n"
        "    return wrapper\n"
        "\n"
        "def _bare(fn):\n"
        "    def wrapper(self, *args, **kwargs):\n"
        "        return fn(self, *args, **kwargs)\n"
        "    return wrapper\n"
        "\n"
        "class _Base(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "def _unfillable_api(self, urls, question): return f'api:{urls}:{question}'\n"
        "async def _unfillable_api_async(self, urls, question): return f'aapi:{urls}:{question}'\n"
        "\n"
        "def _no_arg(self): return 'chat:none'\n"
        "async def _a_no_arg(self): return 'chat:none'\n"
        "def _thread_id(self, thread_id): return f'chat:{thread_id}'\n"
        "async def _a_thread_id(self, thread_id): return f'chat:{thread_id}'\n"
        "def _session_id(self, session_id): return f'chat:{session_id}'\n"
        "async def _a_session_id(self, session_id): return f'chat:{session_id}'\n"
        "def _conv_id(self, conversation_id): return f'chat:{conversation_id}'\n"
        "async def _a_conv_id(self, conversation_id): return f'chat:{conversation_id}'\n"
        "def _model(self, model): return f'chat:{model}'\n"
        "async def _a_model(self, model): return f'chat:{model}'\n"
        "def _body(self, body): return f'chat:{body}'\n"
        "async def _a_body(self, body): return f'chat:{body}'\n"
        "def _var_kw(self, **kwargs): return 'chat:' + kwargs['prompt']\n"
        "async def _a_var_kw(self, **kwargs): return 'chat:' + kwargs['prompt']\n"
        "def _tid_kw(self, thread_id, **kwargs): return f'chat:{thread_id}'\n"
        "async def _a_tid_kw(self, thread_id, **kwargs): return f'chat:{thread_id}'\n"
        "def _question(self, question): return f'chat:{question}'\n"
        "async def _a_question(self, question): return f'chat:{question}'\n"
        "\n"
        "_NONE_SHAPES = (\n"
        "    ('NoArg', _no_arg, _a_no_arg),\n"
        "    ('ThreadId', _thread_id, _a_thread_id),\n"
        "    ('SessionId', _session_id, _a_session_id),\n"
        "    ('ConvId', _conv_id, _a_conv_id),\n"
        "    ('Model', _model, _a_model),\n"
        "    ('Body', _body, _a_body),\n"
        "    ('VarKw', _var_kw, _a_var_kw),\n"
        "    ('TidKw', _tid_kw, _a_tid_kw),\n"
        ")\n"
        "_DECORATORS = (\n"
        "    ('Plain', lambda fn: fn),\n"
        "    ('Wraps', _with_wraps),\n"
        "    ('Bare', _bare),\n"
        ")\n"
        "for _shape, _sync_fn, _async_fn in _NONE_SHAPES:\n"
        "    for _mode, _chat_attr, _base_fn in (\n"
        "        ('Sync', 'run_chat_completion', _sync_fn),\n"
        "        ('Async', 'run_chat_completion_async', _async_fn),\n"
        "    ):\n"
        "        for _dec_name, _dec in _DECORATORS:\n"
        "            _fn = _dec(_base_fn)\n"
        "            for _api_tag, _api_attrs in (\n"
        "                ('Api', {'run_api': _unfillable_api}),\n"
        "                ('ApiAsync', {'run_api_async': _unfillable_api_async}),\n"
        "                ('BothApi', {'run_api': _unfillable_api, 'run_api_async': _unfillable_api_async}),\n"
        "            ):\n"
        "                _cls = f'{_shape}{_mode}{_dec_name}{_api_tag}'\n"
        "                globals()[_cls] = type(_cls, (_Base,), {_chat_attr: _fn, **_api_attrs})\n"
        "\n"
        "class GuessChatSyncAndUnfillableApi(_Base):\n"
        "    run_chat_completion = _question\n"
        "    run_api = _unfillable_api\n"
        "\n"
        "class GuessChatAsyncAndUnfillableApiAsync(_Base):\n"
        "    run_chat_completion_async = _a_question\n"
        "    run_api_async = _unfillable_api_async\n"
        "\n"
        "class NoneChatAndUnfillablePlainRun(_Base):\n"
        "    run_chat_completion = _no_arg\n"
        "    def run(self, a, b): return f'run:{a}:{b}'\n"
        "\n"
        "class NoneKwargsChatAndUnfillablePlainRun(_Base):\n"
        "    run_chat_completion = _var_kw\n"
        "    def run(self, a, b): return f'run:{a}:{b}'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    payload = {
        "thread_id": "t1",
        "messages": [{"role": "user", "content": "weather"}],
        "new_message": {"role": "user", "content": "weather"},
    }
    with _isolated_modules("hayhooks", "hh_unfill_api_fixture"):
        for shape in (
            "NoArg",
            "ThreadId",
            "SessionId",
            "ConvId",
            "Model",
            "Body",
            "VarKw",
            "TidKw",
        ):
            for mode in ("Sync", "Async"):
                for dec_name in ("Plain", "Wraps", "Bare"):
                    for api_tag, expected_api in (
                        ("Api", "'run_api'"),
                        ("ApiAsync", "'run_api_async'"),
                        ("BothApi", "'run_api'"),
                    ):
                        cls_name = f"{shape}{mode}{dec_name}{api_tag}"
                        module = _load_fresh_adapter_module(
                            monkeypatch,
                            f"hh_unfill_api_fixture:{cls_name}",
                            module_name=f"cb_hh_unfill_{cls_name}",
                        )
                        cb = module._load_callback()
                        with pytest.raises(TypeError) as exc_info:
                            _run_adapter_turn(module, cb, payload)
                        msg = str(exc_info.value)
                        assert expected_api in msg and "'question'" in msg, (
                            cls_name,
                            msg,
                        )

        for cls_name, expected in (
            ("GuessChatSyncAndUnfillableApi", "chat:weather"),
            ("GuessChatAsyncAndUnfillableApiAsync", "chat:weather"),
            ("NoneChatAndUnfillablePlainRun", "chat:none"),
            ("NoneKwargsChatAndUnfillablePlainRun", "chat:weather"),
        ):
            module = _load_fresh_adapter_module(
                monkeypatch,
                f"hh_unfill_api_fixture:{cls_name}",
                module_name=f"cb_hh_unfill_{cls_name}",
            )
            cb = module._load_callback()
            turn = _run_adapter_turn(module, cb, payload)
            assert turn["content"] == expected, cls_name


def test_class_entrypoint_lookup_is_lazy_and_skips_raising_later_properties(
    tmp_path, monkeypatch
):
    (tmp_path / "lazy_cls_fixture.py").write_text(
        "class LazyRunAgent:\n"
        "    def run(self, message):\n"
        "        return f'lazy-run:{message}'\n"
        "\n"
        "    @property\n"
        "    def chat(self):\n"
        "        raise RuntimeError('chat property must not be evaluated')\n"
        "\n"
        "    @property\n"
        "    def process(self):\n"
        "        raise RuntimeError('process property must not be evaluated')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("lazy_cls_fixture"):
        module = _load_fresh_adapter_module(
            monkeypatch,
            "lazy_cls_fixture:LazyRunAgent",
            module_name="cb_lazy_cls_fixture",
        )
        cb = module._load_callback()
        turn = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [{"role": "user", "content": "hello"}],
                "new_message": {"role": "user", "content": "hello"},
            },
        )
        assert turn["content"] == "lazy-run:hello"


def test_hayhooks_decorated_run_chat_completion_without_wraps_uses_lookup_name(
    tmp_path, monkeypatch
):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_decorated_fixture.py").write_text(
        "from hayhooks import BasePipelineWrapper\n"
        "\n"
        "def _decorate_no_wraps(fn):\n"
        "    def wrapper(self, *args, **kwargs):\n"
        "        return fn(self, *args, **kwargs)\n"
        "    return wrapper\n"
        "\n"
        "def _decorate_extra_no_wraps(fn):\n"
        "    def wrapper(self, model, messages, body, tenant_id):\n"
        "        return fn(self, model, messages, body, tenant_id)\n"
        "    return wrapper\n"
        "\n"
        "class DecoratedChatAndApiWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    @_decorate_no_wraps\n"
        "    def run_chat_completion(self, model, messages, body):\n"
        "        return 'chat:' + '|'.join(m['content'] for m in messages)\n"
        "\n"
        "    def run_api(self, question: str) -> str:\n"
        "        return f'api:{question}'\n"
        "\n"
        "class BareTenantChatAndApiWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    @_decorate_no_wraps\n"
        "    def run_chat_completion(self, model, messages, body, tenant):\n"
        "        return f'chat:{tenant}'\n"
        "\n"
        "    def run_api(self, question: str) -> str:\n"
        "        return f'api-tenant:{question}'\n"
        "\n"
        "class BareQuestionChatAndApiWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    @_decorate_no_wraps\n"
        "    def run_chat_completion(self, question: str) -> str:\n"
        "        return f'chat-q:{question}'\n"
        "\n"
        "    def run_api(self, question: str) -> str:\n"
        "        return f'api-q:{question}'\n"
        "\n"
        "class DecoratedExtraChatAndApiWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    @_decorate_extra_no_wraps\n"
        "    def run_chat_completion(self, model, messages, body, tenant_id):\n"
        "        return f'chat:{tenant_id}'\n"
        "\n"
        "    def run_api(self, question: str) -> str:\n"
        "        return f'api-extra:{question}'\n"
        "\n"
        "class HiddenChatAndRunWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    @_decorate_no_wraps\n"
        "    def run_chat_completion(self, model, messages, body):\n"
        "        return 'chat:' + '|'.join(m['content'] for m in messages)\n"
        "\n"
        "    def run(self, message: str) -> str:\n"
        "        return f'run:{message}'\n"
        "\n"
        "class HiddenChatOnlyWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    @_decorate_no_wraps\n"
        "    def run_chat_completion(self, prompt, messages, **kwargs):\n"
        "        assert prompt == messages[-1]['content'] and kwargs['thread_id'] == 't1'\n"
        "        return 'chat-only:' + '|'.join(m['content'] for m in messages)\n"
        "\n"
        "class QueryOnlyChatWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    def run_chat_completion(self, query: str) -> str:\n"
        "        return f'chat-query:{query}'\n"
        "\n"
        "    def run_api(self, question: str) -> str:\n"
        "        return f'api:{question}'\n"
        "\n"
        "class AliasedChatWrapper(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "    def run_chat_completion(self, model, messages, body):\n"
        "        return 'chat:' + '|'.join(m['content'] for m in messages)\n"
        "\n"
        "    def run_api(self, question: str):\n"
        "        yield f'stream:{question}'\n"
        "\n"
        "_aliased = AliasedChatWrapper()\n"
        "_aliased.setup()\n"
        "chat_handler = _aliased.run_chat_completion\n"
        "api_handler = _aliased.run_api\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with _isolated_modules("hayhooks", "hh_decorated_fixture"):
        for target_name, expected in (
            ("DecoratedChatAndApiWrapper", "api:weather"),
            ("BareTenantChatAndApiWrapper", "api-tenant:weather"),
            ("BareQuestionChatAndApiWrapper", "api-q:weather"),
            ("DecoratedExtraChatAndApiWrapper", "api-extra:weather"),
            ("HiddenChatAndRunWrapper", "run:weather"),
            ("HiddenChatOnlyWrapper", "chat-only:weather"),
            ("QueryOnlyChatWrapper", "chat-query:weather"),
            ("chat_handler", "chat:weather"),
            ("api_handler", "stream:weather"),
        ):
            module = _load_fresh_adapter_module(
                monkeypatch,
                f"hh_decorated_fixture:{target_name}",
                module_name=f"cb_hh_dec_{target_name}",
            )
            cb = module._load_callback()
            turn = _run_adapter_turn(
                module,
                cb,
                {
                    "thread_id": "t1",
                    "messages": [{"role": "user", "content": "weather"}],
                    "new_message": {"role": "user", "content": "weather"},
                },
            )
            assert turn["content"] == expected

        # A wrapper with only a hidden (*args, **kwargs) chat method still uses it with history.
        module = _load_fresh_adapter_module(
            monkeypatch,
            "hh_decorated_fixture:HiddenChatOnlyWrapper",
            module_name="cb_hh_dec_hidden_only_history",
        )
        cb = module._load_callback()
        turn = _run_adapter_turn(
            module,
            cb,
            {
                "thread_id": "t1",
                "messages": [
                    {"role": "user", "content": "first"},
                    {"role": "assistant", "content": "reply"},
                    {"role": "user", "content": "weather"},
                ],
                "new_message": {"role": "user", "content": "weather"},
            },
        )
        assert turn["content"] == "chat-only:first|reply|weather"


def test_plan_hayhooks_call_matches_call_hayhooks_method_parity(adapter_module):
    assert not hasattr(adapter_module, "_can_fill_hayhooks_method")

    class UninspectableCallable:
        __signature__ = "invalid"

        def __call__(self, value):
            if hasattr(value, "new_message"):
                msg = value.new_message
                return msg["content"] if isinstance(msg, dict) else msg.content
            return value

    class Shapes:
        def run_chat_completion(self, model, messages, body):
            return ("chat", model, messages, body["stream"])

        def run_chat_completion_async(self, model, messages, body):
            return ("async-chat", model, messages, body["stream"])

        def chat_extra(self, model, messages, body, tenant_id):
            return (model, messages, body, tenant_id)

        def chat_messages_only(self, messages):
            return ("messages-only", messages)

        def chat_no_args(self):
            return ("no-args",)

        def chat_model_only(self, model):
            return ("model-only", model)

        def chat_body_only(self, body):
            return ("body-only", body)

        def chat_thread_id_only(self, thread_id):
            return ("thread-id", thread_id)

        def chat_session_id_only(self, session_id):
            return ("session-id", session_id)

        def chat_conversation_id_only(self, conversation_id):
            return ("conversation-id", conversation_id)

        def chat_thread_id_and_question(self, thread_id="", question=""):
            return ("thread-and-question", thread_id, question)

        def chat_temperature_only(self, temperature):
            return ("temperature", temperature)

        def chat_user_id_only(self, user_id):
            return ("user-id", user_id)

        def chat_model_and_config(self, model="m", config=None):
            return ("model-config", model, config)

        def chat_model_and_question(self, model="m", question=None):
            return ("model-question", model, question)

        def chat_model_and_query(self, model="m", query=None):
            return ("model-query", model, query)

        def chat_var_pos(self, *args):
            return ("var-pos", args)

        def chat_kwargs(self, *args, **kwargs):
            return (
                "kwargs",
                kwargs["prompt"],
                kwargs["message"],
                kwargs["query"],
                kwargs["task"],
                kwargs["input"],
                kwargs["messages"],
                kwargs["thread_id"],
            )

        def chat_model_and_kwargs(self, model, **kwargs):
            return ("model-kwargs", model, kwargs)

        def chat_question_and_kwargs(self, question, **kwargs):
            return ("question-kwargs", question, kwargs)

        def chat_opt_question_and_kwargs(self, question=None, **kwargs):
            return ("opt-question-kwargs", question, kwargs["query"])

        def chat_kwonly_thread_only(self, *, thread_id=None):
            return ("thread-only", thread_id)

        def chat_kwonly_thread_and_kwargs(self, *, thread_id=None, **kwargs):
            return ("thread-kwargs", thread_id, kwargs["query"])

        def chat_two_req_and_kwargs(self, req_a, req_b, **kwargs):
            return (req_a, req_b, kwargs)

        def chat_kwonly_req_and_kwargs(self, *, req_extra, **kwargs):
            return (req_extra, kwargs)

        def chat_posonly_messages(self, messages, /, body=None):
            return (messages, body)

        def chat_messages_and_query(self, messages, query, model="m", body=None):
            return (messages, query, model, body)

        def chat_user_prompt_only(self, user_prompt):
            return ("chat-user-prompt", user_prompt)

        def chat_message_only(self, message):
            return ("chat-message", message)

        def chat_history_only(self, history):
            return ("chat-history", history)

        def chat_payload_only(self, payload):
            return ("chat-payload", payload)

        def chat_agent_input(self, agent_input):
            return (
                "chat-agent-input",
                agent_input.new_message["content"]
                if isinstance(agent_input.new_message, dict)
                else agent_input.new_message.content,
            )

        def chat_question_only(self, question):
            return ("chat-question", question)

        def chat_query_only(self, query):
            return ("chat-query", query)

        def chat_unfillable_no_messages(self, urls, question):
            return (urls, question)

        def run_api(self, query):
            return ("api", query)

        def api_unfillable(self, urls, question):
            return (urls, question)

        def api_chat_signature(self, model, messages, body):
            return (model, messages, body)

        def run(self, message):
            return ("run", message)

    shapes = Shapes()
    payload = {
        "thread_id": "t-hh-parity",
        "messages": [
            {"role": "user", "content": "prior"},
            {"role": "user", "content": "Check weather"},
        ],
        "new_message": {"role": "user", "content": "Check weather"},
    }
    cases = [
        (
            "chat_standard",
            shapes.run_chat_completion,
            "run_chat_completion",
            "message",
            ("chat", "default", payload["messages"], False),
            (),
        ),
        (
            "chat_async_standard",
            shapes.run_chat_completion_async,
            "run_chat_completion_async",
            "message",
            ("async-chat", "default", payload["messages"], False),
            (),
        ),
        (
            "chat_extra_required",
            shapes.chat_extra,
            "run_chat_completion",
            None,
            None,
            ("'run_chat_completion'", "'tenant_id'"),
        ),
        (
            "chat_messages_only",
            shapes.chat_messages_only,
            "run_chat_completion",
            "message",
            ("messages-only", payload["messages"]),
            (),
        ),
        (
            "chat_no_args",
            shapes.chat_no_args,
            "run_chat_completion",
            "none",
            ("no-args",),
            (),
        ),
        (
            "chat_model_only",
            shapes.chat_model_only,
            "run_chat_completion",
            "none",
            ("model-only", "Check weather"),
            (),
        ),
        (
            "chat_body_only",
            shapes.chat_body_only,
            "run_chat_completion",
            "none",
            ("body-only", "Check weather"),
            (),
        ),
        (
            "chat_thread_id_only",
            shapes.chat_thread_id_only,
            "run_chat_completion",
            "none",
            ("thread-id", "Check weather"),
            (),
        ),
        (
            "chat_session_id_only",
            shapes.chat_session_id_only,
            "run_chat_completion",
            "none",
            ("session-id", "Check weather"),
            (),
        ),
        (
            "chat_conversation_id_only",
            shapes.chat_conversation_id_only,
            "run_chat_completion",
            "none",
            ("conversation-id", "Check weather"),
            (),
        ),
        (
            "chat_thread_id_and_question",
            shapes.chat_thread_id_and_question,
            "run_chat_completion",
            "none",
            ("thread-and-question", "Check weather", ""),
            (),
        ),
        (
            "chat_temperature_only",
            shapes.chat_temperature_only,
            "run_chat_completion",
            "guess",
            ("temperature", "Check weather"),
            (),
        ),
        (
            "chat_user_id_only",
            shapes.chat_user_id_only,
            "run_chat_completion",
            "guess",
            ("user-id", "Check weather"),
            (),
        ),
        (
            "chat_model_and_config",
            shapes.chat_model_and_config,
            "run_chat_completion",
            "none",
            ("model-config", "Check weather", None),
            (),
        ),
        (
            "chat_model_and_question",
            shapes.chat_model_and_question,
            "run_chat_completion",
            "none",
            ("model-question", "Check weather", None),
            (),
        ),
        (
            "chat_model_and_query",
            shapes.chat_model_and_query,
            "run_chat_completion",
            "message",
            ("model-query", "m", "Check weather"),
            (),
        ),
        (
            "chat_var_pos",
            shapes.chat_var_pos,
            "run_chat_completion",
            "none",
            ("var-pos", ("Check weather",)),
            (),
        ),
        (
            "chat_var_kwargs",
            shapes.chat_kwargs,
            "run_chat_completion",
            "none",
            (
                "kwargs",
                "Check weather",
                "Check weather",
                "Check weather",
                "Check weather",
                "Check weather",
                payload["messages"],
                "t-hh-parity",
            ),
            (),
        ),
        (
            "chat_model_and_kwargs",
            shapes.chat_model_and_kwargs,
            "run_chat_completion",
            "none",
            ("model-kwargs", "Check weather", {}),
            (),
        ),
        (
            "chat_question_and_kwargs",
            shapes.chat_question_and_kwargs,
            "run_chat_completion",
            "guess",
            ("question-kwargs", "Check weather", {}),
            (),
        ),
        (
            "chat_opt_question_and_kwargs",
            shapes.chat_opt_question_and_kwargs,
            "run_chat_completion",
            "none",
            ("opt-question-kwargs", None, "Check weather"),
            (),
        ),
        (
            "chat_kwonly_thread_only",
            shapes.chat_kwonly_thread_only,
            "run_chat_completion",
            "none",
            ("thread-only", None),
            (),
        ),
        (
            "chat_kwonly_thread_and_kwargs",
            shapes.chat_kwonly_thread_and_kwargs,
            "run_chat_completion",
            "none",
            ("thread-kwargs", "t-hh-parity", "Check weather"),
            (),
        ),
        (
            "chat_two_req_and_kwargs",
            shapes.chat_two_req_and_kwargs,
            "run_chat_completion",
            None,
            None,
            ("'run_chat_completion'", "'req_b'"),
        ),
        (
            "chat_kwonly_req_and_kwargs",
            shapes.chat_kwonly_req_and_kwargs,
            "run_chat_completion",
            None,
            None,
            ("'run_chat_completion'", "'req_extra'"),
        ),
        (
            "chat_posonly_messages",
            shapes.chat_posonly_messages,
            "run_chat_completion",
            None,
            None,
            ("'run_chat_completion'", "messages"),
        ),
        (
            "chat_messages_and_query",
            shapes.chat_messages_and_query,
            "run_chat_completion",
            None,
            None,
            ("'run_chat_completion'", "'query'"),
        ),
        (
            "chat_user_prompt_only",
            shapes.chat_user_prompt_only,
            "run_chat_completion",
            "message",
            ("chat-user-prompt", "Check weather"),
            (),
        ),
        (
            "chat_message_only",
            shapes.chat_message_only,
            "run_chat_completion",
            "message",
            ("chat-message", "Check weather"),
            (),
        ),
        (
            "chat_history_only",
            shapes.chat_history_only,
            "run_chat_completion",
            "message",
            ("chat-history", payload["messages"]),
            (),
        ),
        (
            "chat_payload_only",
            shapes.chat_payload_only,
            "run_chat_completion",
            "message",
            ("chat-payload", payload),
            (),
        ),
        (
            "chat_agent_input",
            shapes.chat_agent_input,
            "run_chat_completion",
            "message",
            ("chat-agent-input", "Check weather"),
            (),
        ),
        (
            "chat_question_only",
            shapes.chat_question_only,
            "run_chat_completion",
            "guess",
            ("chat-question", "Check weather"),
            (),
        ),
        (
            "chat_query_without_messages",
            shapes.chat_query_only,
            "run_chat_completion",
            "message",
            ("chat-query", "Check weather"),
            (),
        ),
        (
            "chat_unfillable_without_messages",
            shapes.chat_unfillable_no_messages,
            "run_chat_completion",
            None,
            None,
            ("'run_chat_completion'", "'question'"),
        ),
        (
            "api_query",
            shapes.run_api,
            "run_api",
            "message",
            ("api", "Check weather"),
            (),
        ),
        (
            "api_unfillable",
            shapes.api_unfillable,
            "run_api",
            None,
            None,
            ("'run_api'", "'question'"),
        ),
        (
            "api_chat_signature",
            shapes.api_chat_signature,
            "run_api",
            None,
            None,
            ("'run_api'", "'model'", "'body'"),
        ),
        (
            "plain_run",
            shapes.run,
            "run",
            "message",
            ("run", "Check weather"),
            (),
        ),
        (
            "uninspectable_chat",
            UninspectableCallable(),
            "run_chat_completion",
            "none",
            "Check weather",
            (),
        ),
        (
            "uninspectable_api",
            UninspectableCallable(),
            "run_api",
            "message",
            "Check weather",
            (),
        ),
    ]
    for (
        label,
        method,
        method_name,
        expected_tier,
        expected_result,
        expected_error_parts,
    ) in cases:
        probe_plan = adapter_module._plan_hayhooks_call(
            method, adapter_module._PROBE_PAYLOAD, method_name, probe=True
        )
        plan = adapter_module._plan_hayhooks_call(method, payload, method_name)
        if expected_tier is not None:
            assert probe_plan is not None and probe_plan[2] == expected_tier, label
            assert plan is not None and plan[2] == expected_tier, label
            result = adapter_module._call_hayhooks_method(method, payload, method_name)
            assert result == expected_result, label
        else:
            assert probe_plan is None and plan is None, label
            with pytest.raises(TypeError) as exc_info:
                adapter_module._call_hayhooks_method(method, payload, method_name)
            for part in expected_error_parts:
                assert part in str(exc_info.value), (label, str(exc_info.value))


def test_hayhooks_loader_three_way_chat_priority(tmp_path, monkeypatch):
    (tmp_path / "hayhooks.py").write_text(_STAND_IN_HAYHOOKS, encoding="utf-8")
    (tmp_path / "hh_delivers_fixture.py").write_text(
        "from hayhooks import BasePipelineWrapper\n"
        "\n"
        "def _bare(fn):\n"
        "    def wrapper(self, *args, **kwargs):\n"
        "        return fn(self, *args, **kwargs)\n"
        "    return wrapper\n"
        "\n"
        "class _Base(BasePipelineWrapper):\n"
        "    def setup(self):\n"
        "        self.ready = True\n"
        "\n"
        "# Helper builders for sync and async chat shapes across (with run_api, with run, alone)\n"
        "def _make_variants(prefix, chat_fn, async_chat_fn):\n"
        "    ns = {}\n"
        "    for mode, attr, fn in (\n"
        "        ('Sync', 'run_chat_completion', chat_fn),\n"
        "        ('Async', 'run_chat_completion_async', async_chat_fn),\n"
        "    ):\n"
        "        ns[f'{prefix}{mode}AndApi'] = type(\n"
        "            f'{prefix}{mode}AndApi',\n"
        "            (_Base,),\n"
        "            {attr: fn, 'run_api': lambda self, question: f'api:{question}'},\n"
        "        )\n"
        "        ns[f'{prefix}{mode}AndRun'] = type(\n"
        "            f'{prefix}{mode}AndRun',\n"
        "            (_Base,),\n"
        "            {attr: fn, 'run': lambda self, message: f'run:{message}'},\n"
        "        )\n"
        "        ns[f'{prefix}{mode}Only'] = type(\n"
        "            f'{prefix}{mode}Only',\n"
        "            (_Base,),\n"
        "            {attr: fn},\n"
        "        )\n"
        "    return ns\n"
        "\n"
        "def _thread_id(self, thread_id): return f'chat:{thread_id}'\n"
        "async def _a_thread_id(self, thread_id): return f'chat:{thread_id}'\n"
        "def _session_id(self, session_id): return f'chat:{session_id}'\n"
        "async def _a_session_id(self, session_id): return f'chat:{session_id}'\n"
        "def _conv_id(self, conversation_id): return f'chat:{conversation_id}'\n"
        "async def _a_conv_id(self, conversation_id): return f'chat:{conversation_id}'\n"
        "def _tid_question(self, thread_id='', question=''): return f'chat:{thread_id}:{question}'\n"
        "async def _a_tid_question(self, thread_id='', question=''): return f'chat:{thread_id}:{question}'\n"
        "def _temperature(self, temperature): return f'chat:{temperature}'\n"
        "async def _a_temperature(self, temperature): return f'chat:{temperature}'\n"
        "def _user_id(self, user_id): return f'chat:{user_id}'\n"
        "async def _a_user_id(self, user_id): return f'chat:{user_id}'\n"
        "def _question(self, question): return f'chat:{question}'\n"
        "async def _a_question(self, question): return f'chat:{question}'\n"
        "def _question_kw(self, question, **kwargs): return f'chat:{question}'\n"
        "async def _a_question_kw(self, question, **kwargs): return f'chat:{question}'\n"
        "def _user_prompt(self, user_prompt): return f'chat:{user_prompt}'\n"
        "async def _a_user_prompt(self, user_prompt): return f'chat:{user_prompt}'\n"
        "def _message(self, message): return f'chat:{message}'\n"
        "async def _a_message(self, message): return f'chat:{message}'\n"
        "def _messages(self, messages): return 'chat:' + messages[-1]['content']\n"
        "async def _a_messages(self, messages): return 'chat:' + messages[-1]['content']\n"
        "def _history(self, history): return 'chat:' + history[-1]['content']\n"
        "async def _a_history(self, history): return 'chat:' + history[-1]['content']\n"
        "def _payload(self, payload): return 'chat:' + payload['new_message']['content']\n"
        "async def _a_payload(self, payload): return 'chat:' + payload['new_message']['content']\n"
        "def _standard(self, model, messages, body): return 'chat:' + messages[-1]['content']\n"
        "async def _a_standard(self, model, messages, body): return 'chat:' + messages[-1]['content']\n"
        "def _no_arg(self): return 'chat:none'\n"
        "async def _a_no_arg(self): return 'chat:none'\n"
        "def _model(self, model): return f'chat:{model}'\n"
        "async def _a_model(self, model): return f'chat:{model}'\n"
        "def _body(self, body): return f'chat:{body}'\n"
        "async def _a_body(self, body): return f'chat:{body}'\n"
        "def _model_cfg(self, model='m', config=None): return f'chat:{model}:{config}'\n"
        "async def _a_model_cfg(self, model='m', config=None): return f'chat:{model}:{config}'\n"
        "def _model_q(self, model='m', question=None): return f'chat:{model}:{question}'\n"
        "async def _a_model_q(self, model='m', question=None): return f'chat:{model}:{question}'\n"
        "def _model_query(self, model='m', query=None): return f'chat:{model}:{query}'\n"
        "async def _a_model_query(self, model='m', query=None): return f'chat:{model}:{query}'\n"
        "def _var_pos(self, *args): return f'chat:{args[0]}'\n"
        "async def _a_var_pos(self, *args): return f'chat:{args[0]}'\n"
        "def _var_kw(self, **kwargs):\n"
        "    assert sorted(kwargs) == ['input', 'message', 'messages', 'prompt', 'query', 'task', 'thread_id']\n"
        "    return 'chat:' + kwargs['prompt']\n"
        "async def _a_var_kw(self, **kwargs):\n"
        "    assert sorted(kwargs) == ['input', 'message', 'messages', 'prompt', 'query', 'task', 'thread_id']\n"
        "    return 'chat:' + kwargs['prompt']\n"
        "@_bare\n"
        "def _bare_std(self, model, messages, body): return 'chat:' + messages[-1]['content']\n"
        "@_bare\n"
        "async def _a_bare_std(self, model, messages, body): return 'chat:' + messages[-1]['content']\n"
        "@_bare\n"
        "def _bare_prompt(self, prompt, **kwargs): return f'chat:{prompt}'\n"
        "@_bare\n"
        "async def _a_bare_prompt(self, prompt, **kwargs): return f'chat:{prompt}'\n"
        "@_bare\n"
        "def _bare_message(self, message, **kwargs): return f'chat:{message}'\n"
        "@_bare\n"
        "async def _a_bare_message(self, message, **kwargs): return f'chat:{message}'\n"
        "@_bare\n"
        "def _bare_query(self, query, **kwargs): return f'chat:{query}'\n"
        "@_bare\n"
        "async def _a_bare_query(self, query, **kwargs): return f'chat:{query}'\n"
        "@_bare\n"
        "def _bare_input(self, input, **kwargs): return f'chat:{input}'\n"
        "@_bare\n"
        "async def _a_bare_input(self, input, **kwargs): return f'chat:{input}'\n"
        "@_bare\n"
        "def _bare_task(self, task, **kwargs): return f'chat:{task}'\n"
        "@_bare\n"
        "async def _a_bare_task(self, task, **kwargs): return f'chat:{task}'\n"
        "def _tenant(self, model, messages, body, tenant): return f'chat:{tenant}'\n"
        "async def _a_tenant(self, model, messages, body, tenant): return f'chat:{tenant}'\n"
        "\n"
        "for _prefix, _sync_fn, _async_fn in (\n"
        "    ('ThreadId', _thread_id, _a_thread_id),\n"
        "    ('SessionId', _session_id, _a_session_id),\n"
        "    ('ConvId', _conv_id, _a_conv_id),\n"
        "    ('TidQuestion', _tid_question, _a_tid_question),\n"
        "    ('Temp', _temperature, _a_temperature),\n"
        "    ('UserId', _user_id, _a_user_id),\n"
        "    ('Question', _question, _a_question),\n"
        "    ('QuestionKw', _question_kw, _a_question_kw),\n"
        "    ('UserPrompt', _user_prompt, _a_user_prompt),\n"
        "    ('Message', _message, _a_message),\n"
        "    ('Messages', _messages, _a_messages),\n"
        "    ('History', _history, _a_history),\n"
        "    ('Payload', _payload, _a_payload),\n"
        "    ('Standard', _standard, _a_standard),\n"
        "    ('NoArg', _no_arg, _a_no_arg),\n"
        "    ('Model', _model, _a_model),\n"
        "    ('Body', _body, _a_body),\n"
        "    ('ModelCfg', _model_cfg, _a_model_cfg),\n"
        "    ('ModelQ', _model_q, _a_model_q),\n"
        "    ('ModelQuery', _model_query, _a_model_query),\n"
        "    ('VarPos', _var_pos, _a_var_pos),\n"
        "    ('VarKw', _var_kw, _a_var_kw),\n"
        "    ('Bare', _bare_std, _a_bare_std),\n"
        "    ('BarePrompt', _bare_prompt, _a_bare_prompt),\n"
        "    ('BareMessage', _bare_message, _a_bare_message),\n"
        "    ('BareQuery', _bare_query, _a_bare_query),\n"
        "    ('BareInput', _bare_input, _a_bare_input),\n"
        "    ('BareTask', _bare_task, _a_bare_task),\n"
        "    ('Tenant', _tenant, _a_tenant),\n"
        "):\n"
        "    globals().update(_make_variants(_prefix, _sync_fn, _async_fn))\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    table = [
        # (prefix, with_run_api, with_run, alone)
        ("ThreadId", "api:weather", "run:weather", "chat:weather"),
        ("SessionId", "api:weather", "run:weather", "chat:weather"),
        ("ConvId", "api:weather", "run:weather", "chat:weather"),
        ("TidQuestion", "api:weather", "run:weather", "chat:weather:"),
        ("Temp", "api:weather", "chat:weather", "chat:weather"),
        ("UserId", "api:weather", "chat:weather", "chat:weather"),
        ("Question", "api:weather", "chat:weather", "chat:weather"),
        ("QuestionKw", "api:weather", "chat:weather", "chat:weather"),
        ("UserPrompt", "chat:weather", "chat:weather", "chat:weather"),
        ("Message", "chat:weather", "chat:weather", "chat:weather"),
        ("Messages", "chat:weather", "chat:weather", "chat:weather"),
        ("History", "chat:weather", "chat:weather", "chat:weather"),
        ("Payload", "chat:weather", "chat:weather", "chat:weather"),
        ("Standard", "chat:weather", "chat:weather", "chat:weather"),
        ("NoArg", "api:weather", "run:weather", "chat:none"),
        ("Model", "api:weather", "run:weather", "chat:weather"),
        ("Body", "api:weather", "run:weather", "chat:weather"),
        ("ModelCfg", "api:weather", "run:weather", "chat:weather:None"),
        ("ModelQ", "api:weather", "run:weather", "chat:weather:None"),
        ("ModelQuery", "chat:m:weather", "chat:m:weather", "chat:m:weather"),
        ("VarPos", "api:weather", "run:weather", "chat:weather"),
        ("VarKw", "api:weather", "run:weather", "chat:weather"),
        ("Bare", "api:weather", "run:weather", None),
        ("BarePrompt", "api:weather", "run:weather", "chat:weather"),
        ("BareMessage", "api:weather", "run:weather", "chat:weather"),
        ("BareQuery", "api:weather", "run:weather", "chat:weather"),
        ("BareInput", "api:weather", "run:weather", "chat:weather"),
        ("BareTask", "api:weather", "run:weather", "chat:weather"),
        ("Tenant", "api:weather", "run:weather", None),
    ]
    with _isolated_modules("hayhooks", "hh_delivers_fixture"):
        for prefix, exp_api, exp_run, exp_alone in table:
            for mode in ("Sync", "Async"):
                for suffix, expected in (
                    ("AndApi", exp_api),
                    ("AndRun", exp_run),
                    ("Only", exp_alone),
                ):
                    if expected is None:
                        continue
                    cls_name = f"{prefix}{mode}{suffix}"
                    module = _load_fresh_adapter_module(
                        monkeypatch,
                        f"hh_delivers_fixture:{cls_name}",
                        module_name=f"cb_hh_tier_{cls_name}",
                    )
                    cb = module._load_callback()
                    turn = _run_adapter_turn(
                        module,
                        cb,
                        {
                            "thread_id": "t1",
                            "messages": [{"role": "user", "content": "weather"}],
                            "new_message": {"role": "user", "content": "weather"},
                        },
                    )
                    assert turn["content"] == expected, cls_name
