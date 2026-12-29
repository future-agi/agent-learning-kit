from __future__ import annotations

import contextlib
import gc
import importlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def test_declared_graph_receives_chat_and_returns_report(
    tmp_path: Path, monkeypatch,
) -> None:
    source = tmp_path / "source"
    package = source / "src" / "fixture_graph"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "graph.py").write_text(
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        assert state['messages'][-1]['content'] == 'Research this'\n"
        "        return {'final_report': 'Finished report'}\n"
        "graph = Graph()\n"
    )
    monkeypatch.chdir(source)
    monkeypatch.setenv("ALK_LANGGRAPH_ENTRYPOINT", "src/fixture_graph/graph.py:graph")
    sys.modules.pop("fi.alk.harness.langgraph_http_adapter", None)
    adapter = importlib.import_module("fi.alk.harness.langgraph_http_adapter")

    try:
        assert adapter._invoke({"new_message": {"content": "Research this"}}) == {
            "content": "Finished report"
        }
    finally:
        adapter.close()
        sys.modules.pop("fi.alk.harness.langgraph_http_adapter", None)
        sys.modules.pop("fixture_graph.graph", None)
        sys.modules.pop("fixture_graph", None)
        sys.path.remove(str(source / "src"))


def _load_adapter(tmp_path: Path, monkeypatch, graph_source: str, name: str):
    source = tmp_path / "source"
    package = source / "src" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "graph.py").write_text(graph_source)
    monkeypatch.chdir(source)
    monkeypatch.setenv("ALK_LANGGRAPH_ENTRYPOINT", f"src/{name}/graph.py:graph")
    sys.modules.pop("fi.alk.harness.langgraph_http_adapter", None)
    adapter = importlib.import_module("fi.alk.harness.langgraph_http_adapter")
    return adapter, source, name


def _unload(adapter, source: Path, name: str) -> None:
    adapter.close()
    sys.modules.pop("fi.alk.harness.langgraph_http_adapter", None)
    sys.modules.pop(f"{name}.graph", None)
    sys.modules.pop(name, None)
    if str(source / "src") in sys.path:
        sys.path.remove(str(source / "src"))


@pytest.fixture
def load(tmp_path: Path, monkeypatch):
    loaded = []

    def _load(graph_source: str, name: str = "loop_graph"):
        item = _load_adapter(tmp_path, monkeypatch, graph_source, name)
        loaded.append(item)
        return item[0]

    yield _load
    for item in loaded:
        _unload(*item)


def _turn(adapter, text: str = "hi") -> str:
    return adapter._invoke({"new_message": {"content": text}})["content"]


REAL_CONTEXT_GRAPH = '''
from dataclasses import dataclass, field
from langgraph.graph import StateGraph, MessagesState, START, END
from langgraph.runtime import Runtime

@dataclass
class Context:
    model: str = "source-default-model"
    calls: list = field(default_factory=list)

async def call_model(state, runtime: Runtime[Context]):
    runtime.context.calls.append("call")
    return {"messages": [{"role": "assistant", "content":
        f"{runtime.context.model}:{len(runtime.context.calls)}"}]}

builder = StateGraph(MessagesState, context_schema=Context)
builder.add_node("call_model", call_model)
builder.add_edge(START, "call_model")
builder.add_edge("call_model", END)
graph = builder.compile()
'''


def test_declared_context_defaults_reach_real_langgraph_and_are_fresh_each_turn(load):
    pytest.importorskip("langgraph")
    adapter = load(REAL_CONTEXT_GRAPH)

    assert _turn(adapter) == "source-default-model:1"
    assert _turn(adapter) == "source-default-model:1"
    assert adapter._invoke({"thread_id": "another", "new_message": {"content": "hi"}}) == {
        "content": "source-default-model:1"
    }


@pytest.mark.parametrize("binding", ["with_retry()", "bind()", "with_config(tags=['source'])"])
def test_declared_context_defaults_reach_wrapped_langgraph(load, binding):
    pytest.importorskip("langgraph")
    adapter = load(REAL_CONTEXT_GRAPH + f"\ngraph = graph.{binding}\n")

    assert _turn(adapter) == "source-default-model:1"


def test_source_bound_context_is_preserved(load):
    pytest.importorskip("langgraph")
    adapter = load(REAL_CONTEXT_GRAPH + '\ngraph = graph.bind(context=Context(model="bound-model")).with_retry()\n')

    assert _turn(adapter) == "bound-model:1"


@pytest.mark.parametrize("schema_kind", ["dataclass", "pydantic"])
def test_required_context_values_are_not_invented(load, schema_kind):
    pytest.importorskip("langgraph")
    source = REAL_CONTEXT_GRAPH.replace('model: str = "source-default-model"', 'model: str')
    source = source.replace('    runtime.context.calls.append("call")', '''    if runtime.context is None:
        return {"messages": [{"role": "assistant", "content": "anon"}]}
    runtime.context.calls.append("call")''')
    if schema_kind == "pydantic":
        source = source.replace(
            '@dataclass\nclass Context:',
            'from pydantic import BaseModel\nclass Context(BaseModel):',
        ).replace('calls: list = field(default_factory=list)', 'calls: list = []')
    adapter = load(source)

    assert _turn(adapter) == "anon"
    assert _turn(adapter) == "anon"


def test_context_constructor_failure_preserves_missing_context_and_is_checked_once(load):
    pytest.importorskip("langgraph")
    source = REAL_CONTEXT_GRAPH.replace('@dataclass', 'attempts = []\n\n@dataclass')
    source = source.replace('async def call_model', '''    def __post_init__(self):
        attempts.append("construct")
        raise ValueError("source requires configuration")

async def call_model''')
    source = source.replace('    runtime.context.calls.append("call")', '''    assert runtime.context is None
    return {"messages": [{"role": "assistant", "content": str(len(attempts))}]}
    runtime.context.calls.append("call")''')
    adapter = load(source)

    assert _turn(adapter) == "1"
    assert _turn(adapter) == "1"


def test_pydantic_context_defaults_reach_real_langgraph(load):
    pytest.importorskip("langgraph")
    adapter = load(REAL_CONTEXT_GRAPH.replace(
        '@dataclass\nclass Context:', 'from pydantic import BaseModel\nclass Context(BaseModel):'
    ).replace('calls: list = field(default_factory=list)', 'calls: list = []'))

    assert _turn(adapter) == "source-default-model:1"
    assert _turn(adapter) == "source-default-model:1"


def test_unrelated_runnable_context_schema_is_not_interpreted(load):
    adapter = load('''
class Graph:
    context_schema = dict
    async def ainvoke(self, state):
        return {"final_report": "unchanged"}
graph = Graph()
''')

    assert _turn(adapter) == "unchanged"


BOUND_CLIENT_GRAPH = """
import asyncio


class Client:
    # Like an SDK client built at import: it keeps the first loop it ran on.
    def __init__(self):
        self.loop = None

    async def call(self):
        if self.loop is None:
            self.loop = asyncio.get_running_loop()
        done = asyncio.get_running_loop().create_future()
        self.loop.call_soon(done.set_result, "ok")
        return await done


client = Client()


class Graph:
    async def ainvoke(self, state):
        return {"final_report": await client.call()}


graph = Graph()
"""


def test_client_bound_to_its_first_loop_survives_later_turns(load) -> None:
    adapter = load(BOUND_CLIENT_GRAPH)

    assert [_turn(adapter) for _ in range(3)] == ["ok", "ok", "ok"]


def test_httpx_client_built_at_import_answers_two_turns(load) -> None:
    class Echo(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive, so the pooled connection outlives the first turn

        def do_GET(self) -> None:  # noqa: N802
            body = b"pong"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        adapter = load(
            "import httpx\n"
            f"client = httpx.AsyncClient(base_url='http://127.0.0.1:{server.server_address[1]}')\n"
            "class Graph:\n"
            "    async def ainvoke(self, state):\n"
            "        return {'final_report': (await client.get('/')).text}\n"
            "graph = Graph()\n",
            "httpx_graph",
        )

        assert [_turn(adapter), _turn(adapter)] == ["pong", "pong"]
    finally:
        server.shutdown()
        server.server_close()


def test_two_requests_in_flight_overlap(load) -> None:
    adapter = load(
        """
import asyncio
import threading

arrived = []
both = threading.Event()


class Graph:
    async def ainvoke(self, state):
        arrived.append(1)
        if len(arrived) == 2:
            both.set()
        for _ in range(500):
            if both.is_set():
                return {"final_report": "met"}
            await asyncio.sleep(0.01)
        return {"final_report": "alone"}


graph = Graph()
""",
        "overlap_graph",
    )
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(_turn(adapter))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert results == ["met", "met"]


SLOW_GRAPH = """
import asyncio
import threading

release = threading.Event()


class Graph:
    async def ainvoke(self, state):
        while not release.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                if MODE == "swallow":
                    continue
                raise
        return {"final_report": "late"}


MODE = "%s"
graph = Graph()
"""


def _post(url: str) -> tuple[int, dict]:
    request = urllib.request.Request(
        url, data=json.dumps({"new_message": {"content": "hi"}}).encode(), method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _serve(adapter):
    server = ThreadingHTTPServer(("127.0.0.1", 0), adapter.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/invoke"


def test_inner_timeout_answers_500(load, monkeypatch) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.2")
    adapter = load(SLOW_GRAPH % "plain", "slow_graph")
    server, url = _serve(adapter)
    try:
        status, body = _post(url)
    finally:
        server.shutdown()
        server.server_close()

    assert status == 500
    assert "RequestTimeout" in body["error"]
    assert body["content"] == ""


def test_node_that_ignores_cancellation_still_answers_500(load, monkeypatch) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.2")
    adapter = load(SLOW_GRAPH % "swallow", "stubborn_graph")
    monkeypatch.setattr(adapter, "_WAIT_MARGIN_SECONDS", 0.3)
    server, url = _serve(adapter)
    try:
        status, body = _post(url)
    finally:
        sys.modules["stubborn_graph.graph"].release.set()
        server.shutdown()
        server.server_close()

    assert status == 500
    assert "RequestTimeout" in body["error"]


def test_close_stops_and_joins_the_loop_thread_for_good(load) -> None:
    adapter = load(
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        return {'final_report': 'ok'}\n"
        "graph = Graph()\n",
        "close_graph",
    )
    _turn(adapter)
    thread = adapter._LOOP_THREAD
    assert thread is not None and thread.is_alive()

    adapter.close()

    assert not thread.is_alive()
    assert adapter._LOOP is None
    adapter.close()
    # Clients built at import may be bound to the closed loop, so no new one is started.
    with pytest.raises(RuntimeError, match="closed"):
        _turn(adapter)


def test_a_graph_that_raises_its_own_timeout_error_answers_500_with_its_message(
    load, monkeypatch
) -> None:
    adapter = load(
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        raise TimeoutError('upstream tool timed out')\n"
        "graph = Graph()\n",
        "own_timeout_graph",
    )
    server, url = _serve(adapter)
    try:
        status, body = _post(url)
    finally:
        server.shutdown()
        server.server_close()

    assert status == 500
    assert "upstream tool timed out" in body["error"]
    assert "RequestTimeout" not in body["error"]


def test_the_deadline_fires_without_waiting_for_the_margin(load, monkeypatch) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.2")
    adapter = load(SLOW_GRAPH % "plain", "deadline_graph")
    monkeypatch.setattr(adapter, "_WAIT_MARGIN_SECONDS", 30.0)
    server, url = _serve(adapter)
    started = time.monotonic()
    try:
        status, body = _post(url)
    finally:
        server.shutdown()
        server.server_close()

    assert status == 500
    assert "RequestTimeout" in body["error"]
    assert time.monotonic() - started < 5


SECOND_CANCEL_GRAPH = """
import asyncio

cancels = []


class Graph:
    async def ainvoke(self, state):
        while True:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                cancels.append(1)
                if len(cancels) == 2:
                    raise


graph = Graph()
"""


def test_a_graph_that_outlives_its_deadline_is_cancelled_again(load, monkeypatch, caplog) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.2")
    adapter = load(SECOND_CANCEL_GRAPH, "second_cancel_graph")
    monkeypatch.setattr(adapter, "_WAIT_MARGIN_SECONDS", 0.3)
    graph_module = sys.modules["second_cancel_graph.graph"]

    with pytest.raises(adapter.RequestTimeout):
        _turn(adapter)
    deadline = time.monotonic() + 5
    while len(graph_module.cancels) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)

    # The first cancel is the deadline's, which the node swallows; the second is the
    # abandoned request's.
    assert graph_module.cancels == [1, 1]
    # Nobody is waiting for that request any more, so its end must not be logged as an
    # exception never retrieved.
    time.sleep(0.2)
    gc.collect()
    assert "never retrieved" not in caplog.text


ABANDON_GRAPH = """
import threading

runs = []
unblock = threading.Event()


class Graph:
    async def ainvoke(self, state):
        text = state["messages"][-1]["content"]
        runs.append(text)
        if text == "block":
            unblock.wait(10)
        return {"final_report": text}


graph = Graph()
"""


def test_a_request_answered_with_a_timeout_never_starts_its_graph(load, monkeypatch) -> None:
    adapter = load(ABANDON_GRAPH, "abandon_graph")
    graph_module = sys.modules["abandon_graph.graph"]
    blocker = threading.Thread(target=lambda: _turn(adapter, "block"))
    blocker.start()
    while graph_module.runs != ["block"]:
        time.sleep(0.01)
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setattr(adapter, "_WAIT_MARGIN_SECONDS", 0.1)

    with pytest.raises(adapter.RequestTimeout):
        _turn(adapter, "late")
    graph_module.unblock.set()
    blocker.join(timeout=10)
    time.sleep(0.2)

    assert graph_module.runs == ["block"]


def test_close_answers_a_request_in_flight_at_once(load, monkeypatch) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "30")
    adapter = load(SLOW_GRAPH % "plain", "close_in_flight_graph")
    outcome: list[BaseException] = []

    def ask() -> None:
        try:
            _turn(adapter)
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            outcome.append(exc)

    asker = threading.Thread(target=ask)
    asker.start()
    while adapter._LOOP is None:
        time.sleep(0.01)
    time.sleep(0.2)
    started = time.monotonic()
    adapter.close()
    asker.join(timeout=10)

    assert not asker.is_alive()
    assert time.monotonic() - started < 5
    (error,) = outcome
    assert not isinstance(error, adapter.RequestTimeout)
    assert "closed" in str(error)


def test_close_from_two_threads_returns_only_once_the_loop_has_stopped(load) -> None:
    adapter = load(
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        return {'final_report': 'ok'}\n"
        "graph = Graph()\n",
        "double_close_graph",
    )
    _turn(adapter)
    thread = adapter._LOOP_THREAD
    stopped: list[bool] = []

    def close_it() -> None:
        adapter.close()
        stopped.append(not thread.is_alive())

    closers = [threading.Thread(target=close_it) for _ in range(2)]
    for closer in closers:
        closer.start()
    for closer in closers:
        closer.join(timeout=10)

    assert stopped == [True, True]


def test_a_graph_that_raises_system_exit_answers_500_and_the_loop_lives_on(
    load, monkeypatch
) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "2")
    adapter = load(
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        if state['messages'][-1]['content'] == 'exit':\n"
        "            raise SystemExit(3)\n"
        "        return {'final_report': 'ok'}\n"
        "graph = Graph()\n",
        "exit_graph",
    )
    started = time.monotonic()

    with pytest.raises(RuntimeError, match="SystemExit"):
        _turn(adapter, "exit")

    assert time.monotonic() - started < 2
    assert _turn(adapter) == "ok"


def _runner_code_for(tmp_path: Path, monkeypatch, status: int) -> str:
    """The failure code the hosted chat runner gives an HTTP failure with `status`."""
    import asyncio
    from types import SimpleNamespace

    from test_chat_call_runner import _Adapter, _context, _ToolWorld

    from fi.alk.harness import chat_call_runner as chat
    from fi.alk.harness.hosted_scheduler import CallAborted
    from fi.alk.harness.process_runtime import (
        EnvironmentRuntime,
        RuntimeEndpoint,
        RuntimeState,
    )
    from fi.simulate.agent.wrappers.http import HTTPCallFailure

    async def failed(*_args, **_kwargs):
        raise HTTPCallFailure({"success": False, "status_code": status, "failure_stage": "http"})

    monkeypatch.setattr(chat, "tool_world", lambda *_args: _ToolWorld())
    monkeypatch.setattr(chat, "_drive_conversation", failed)
    runtime = EnvironmentRuntime(
        runtime_id="runtime",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "target_http": RuntimeEndpoint(
                capability="target_http", protocol="http", address="http://localhost:18080"
            )
        },
    )
    with pytest.raises(CallAborted) as caught:
        asyncio.run(
            chat.HostedChatCallRunner(_Adapter(), _context(tmp_path)).run(
                SimpleNamespace(scenario_key="one", scenario_id="scenario-1"), runtime
            )
        )
    return caught.value.code


@pytest.mark.parametrize("graph", ["slow", "own_timeout"])
def test_a_slow_graph_is_the_agents_failure_and_is_not_retried(
    load, monkeypatch, tmp_path: Path, graph: str
) -> None:
    from fi.alk.harness import hosted_scheduler
    from fi.alk.harness.hosted_scheduler import FailureDomain

    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.2")
    source = (
        SLOW_GRAPH % "plain"
        if graph == "slow"
        else "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        raise TimeoutError('upstream tool timed out')\n"
        "graph = Graph()\n"
    )
    adapter = load(source, f"classified_{graph}_graph")
    server, url = _serve(adapter)
    try:
        status, _ = _post(url)
    finally:
        server.shutdown()
        server.server_close()

    # Followed through the runner's status mapping to the scheduler's class: a 504 would be
    # `call_failed`, an infrastructure fault retried once on a fresh world.
    code = _runner_code_for(tmp_path / "runner", monkeypatch, status)
    assert code == "target_agent_failed"
    assert hosted_scheduler._domain_for(code) is FailureDomain.AGENT
    assert not hosted_scheduler._is_retryable(code)


def test_a_graph_that_cancels_itself_is_not_reported_as_a_close(load) -> None:
    adapter = load(
        "import asyncio\n"
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        asyncio.current_task().cancel()\n"
        "        await asyncio.sleep(1)\n"
        "graph = Graph()\n",
        "self_cancel_graph",
    )

    with pytest.raises(RuntimeError, match="cancelled") as raised:
        _turn(adapter)

    assert "closed" not in str(raised.value)


def test_a_loop_stopped_by_the_graph_is_refused_and_health_says_so(load, monkeypatch) -> None:
    monkeypatch.setenv("ALK_LANGGRAPH_TIMEOUT_SECONDS", "0.3")
    adapter = load(
        "import asyncio, sys\n"
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        asyncio.get_running_loop().call_soon(sys.exit, 3)\n"
        "        await asyncio.sleep(5)\n"
        "graph = Graph()\n",
        "stopping_graph",
    )
    monkeypatch.setattr(adapter, "_WAIT_MARGIN_SECONDS", 0.3)
    with pytest.raises(adapter.RequestTimeout):
        _turn(adapter)
    adapter._LOOP_THREAD.join(timeout=5)
    server = ThreadingHTTPServer(("127.0.0.1", 0), adapter.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        health = f"http://127.0.0.1:{server.server_address[1]}/health"
        with pytest.raises(urllib.error.HTTPError) as unhealthy:
            urllib.request.urlopen(health, timeout=10)
    finally:
        server.shutdown()
        server.server_close()

    # Clients built at import may be bound to the stopped loop, so no new one is started.
    with pytest.raises(RuntimeError, match="stopped"):
        _turn(adapter)
    assert unhealthy.value.code == 503


def test_close_refuses_to_run_on_the_adapters_own_loop(load) -> None:
    adapter = load(
        "import sys\n"
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        sys.modules['fi.alk.harness.langgraph_http_adapter'].close()\n"
        "graph = Graph()\n",
        "closing_graph",
    )

    with pytest.raises(RuntimeError, match="own event loop"):
        _turn(adapter)


def test_a_block_list_reply_keeps_only_its_text(load) -> None:
    adapter = load(
        "class Message:\n"
        "    content = [\n"
        "        {'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'},\n"
        "        {'type': 'text', 'text': 'The status '},\n"
        "        {'type': 'text', 'text': 'is complete.'},\n"
        "    ]\n"
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        return {'messages': [Message()]}\n"
        "graph = Graph()\n",
        name="text_graph",
    )
    assert adapter._invoke({"new_message": {"content": "hi"}}) == {
        "content": "The status is complete."
    }


@pytest.mark.parametrize(
    "content",
    ["[]", "[{'type': 'thinking', 'thinking': 'hmm', 'signature': 'sig-abc'}]", "''"],
    ids=["empty-list", "only-thinking", "empty-string"],
)
def test_a_reply_with_no_text_is_an_empty_answer_whatever_its_form(
    load, content
) -> None:
    adapter = load(
        "class Message:\n"
        f"    content = {content}\n"
        "class Graph:\n"
        "    async def ainvoke(self, state):\n"
        "        return {'messages': [Message()]}\n"
        "graph = Graph()\n",
        name="empty_graph",
    )
    assert adapter._invoke({"new_message": {"content": "hi"}}) == {"content": ""}


THREAD_GRAPH = """
SEEN = []
NO_CONFIG = "no config"


class Graph:
    checkpointer = None

    async def ainvoke(self, state, config=NO_CONFIG):
        SEEN.append(config)
        return {"final_report": "ok"}


graph = Graph()
"""


def test_each_requests_thread_reaches_the_graph_as_its_langgraph_thread(load) -> None:
    adapter = load(THREAD_GRAPH, "thread_graph")
    graph = sys.modules["thread_graph.graph"]

    for thread in ("one", "two"):
        adapter._invoke({"thread_id": thread, "new_message": {"content": "hi"}})
    # A request with no thread, or a blank one, calls the graph as before.
    for payload in ({}, {"thread_id": ""}, {"thread_id": "  "}, {"thread_id": 7}):
        adapter._invoke({**payload, "new_message": {"content": "hi"}})

    assert graph.SEEN == [
        {"configurable": {"thread_id": "one"}},
        {"configurable": {"thread_id": "two"}},
        *[graph.NO_CONFIG] * 4,
    ]


@pytest.fixture
def stand_in_langgraph(monkeypatch):
    """A ``Pregel`` and a ``RunnableBindingBase`` for the adapter to recognise, whether or not
    the real libraries are installed."""
    pregel = types.ModuleType("langgraph.pregel")
    runnables = types.ModuleType("langchain_core.runnables.base")
    exec("class Pregel:\n    checkpointer = None\n", pregel.__dict__)
    exec(
        "class RunnableBindingBase:\n"
        "    def __init__(self, bound):\n"
        "        self.bound = bound\n"
        "    def __getattr__(self, name):\n"
        "        return getattr(self.bound, name)\n",
        runnables.__dict__,
    )
    for name, module in (
        ("langgraph", types.ModuleType("langgraph")),
        ("langgraph.pregel", pregel),
        ("langchain_core", types.ModuleType("langchain_core")),
        ("langchain_core.runnables", types.ModuleType("langchain_core.runnables")),
        ("langchain_core.runnables.base", runnables),
    ):
        monkeypatch.setitem(sys.modules, name, module)


CHECKPOINTED_GRAPH = """
from langchain_core.runnables.base import RunnableBindingBase
from langgraph.pregel import Pregel


class InMemorySaver:
    pass


class Graph(Pregel):
    checkpointer = CHECKPOINTER

    async def ainvoke(self, state, config=None):
        return {"final_report": "ok"}


graph = GRAPH
"""


@pytest.mark.parametrize(
    "checkpointer,graph,named",
    [
        ("InMemorySaver()", "Graph()", "InMemorySaver"),
        ("True", "Graph()", "True"),
        # with_retry() or bind() around it; with_config returns a Pregel, the first case.
        ("InMemorySaver()", "RunnableBindingBase(RunnableBindingBase(Graph()))", "InMemorySaver"),
    ],
    ids=["saver", "inherit", "in_a_binding"],
)
def test_a_langgraph_graph_compiled_with_a_checkpointer_is_refused_when_it_is_loaded(
    tmp_path, monkeypatch, stand_in_langgraph, checkpointer, graph, named
) -> None:
    # It would keep every turn, and every turn carries the whole history.
    graph_source = CHECKPOINTED_GRAPH.replace("CHECKPOINTER", checkpointer).replace(
        "GRAPH", graph
    )
    source = tmp_path / "source"
    try:
        with pytest.raises(ValueError) as refused:
            _load_adapter(tmp_path, monkeypatch, graph_source, "checkpointed_graph")
    finally:
        sys.modules.pop("fi.alk.harness.langgraph_http_adapter", None)
        sys.modules.pop("checkpointed_graph.graph", None)
        sys.modules.pop("checkpointed_graph", None)
        if str(source / "src") in sys.path:
            sys.path.remove(str(source / "src"))

    message = str(refused.value)
    assert f"compiled with a checkpointer ({named})" in message
    assert "sends the whole conversation every turn" in message


def test_another_object_with_a_checkpointer_is_called_with_no_thread(
    load, stand_in_langgraph
) -> None:
    # Not a LangGraph graph: it answered before threads were passed, and is called as it was.
    adapter = load(
        THREAD_GRAPH.replace("checkpointer = None", "checkpointer = object()"),
        "wrapped_graph",
    )

    assert adapter._invoke({"thread_id": "one", "new_message": {"content": "hi"}}) == {
        "content": "ok"
    }
    assert sys.modules["wrapped_graph.graph"].SEEN == ["no config"]


@pytest.mark.parametrize(
    "signature,receives",
    [
        ("self, state", None),
        ("self, state, **options", {"configurable": {"thread_id": "one"}}),
        ("self, state, *, config=None", {"configurable": {"thread_id": "one"}}),
    ],
    ids=["no_config", "kwargs", "keyword_config"],
)
def test_an_ainvoke_that_takes_no_config_is_called_with_the_state_alone(
    load, signature, receives
) -> None:
    # The loader accepts any object with an ainvoke; one written without config ran before
    # threads were passed, and still does.
    adapter = load(
        "SEEN = []\n"
        "class Graph:\n"
        f"    async def ainvoke({signature}):\n"
        "        SEEN.append(locals().get('config', locals().get('options', {}).get('config')))\n"
        "        return {'final_report': 'ok'}\n"
        "graph = Graph()\n",
        "plain_graph",
    )

    assert adapter._invoke({"thread_id": "one", "new_message": {"content": "hi"}}) == {
        "content": "ok"
    }
    assert sys.modules["plain_graph.graph"].SEEN == [receives]


@pytest.mark.parametrize(
    "state, text",
    [
        (
            {
                "messages": [
                    {"role": "assistant", "content": "Let me check."},
                    {"role": "tool", "content": "TOOL-OUTPUT status=shipped"},
                ]
            },
            "Let me check.",
        ),
        ({"messages": [{"role": "user", "content": "CALLER-WORDS"}]}, ""),
        (
            {
                "messages": [
                    {"role": "assistant", "content": "Let me check."},
                    {"role": "user", "content": "CALLER-WORDS"},
                ]
            },
            "",
        ),
        (
            {
                "messages": [
                    {"role": "assistant", "content": "Let me check."},
                    {"type": "tool", "content": [{"type": "text", "text": "TOOL-OUT"}]},
                ]
            },
            "Let me check.",
        ),
        (
            {
                "final_report": "The report.",
                "messages": [{"role": "tool", "content": "TOOL-OUTPUT"}],
            },
            "The report.",
        ),
    ],
    ids=[
        "ends-on-a-tool-message",
        "only-the-callers-words",
        "ends-on-the-callers-message",
        "ends-on-a-tool-block-list",
        "final-report-first",
    ],
)
def test_a_graph_state_gives_its_last_agent_turn(load, state, text) -> None:
    adapter = load(
        "class Graph:\n    async def ainvoke(self, state):\n        return {}\ngraph = Graph()\n",
        name="state_graph",
    )
    assert adapter._response_text(state) == text


_Q1 = {"role": "user", "content": "Q1"}
_OLD = {"role": "assistant", "content": "A1-OLD-REPLY"}
_Q2 = {"role": "user", "content": "Q2"}


@pytest.mark.parametrize(
    "messages, text",
    [
        ([_Q1, _OLD, _Q2], ""),
        ([_Q1, _OLD, _Q2, {"role": "ai", "content": "NEW-REPLY"}], "NEW-REPLY"),
        ([_Q1, {"role": "ai", "content": "Hello from ai"}], "Hello from ai"),
        (
            [
                _Q1,
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "pay",
                                "arguments": '{"card": "4111-TOOLARG"}',
                            },
                        }
                    ],
                },
            ],
            "",
        ),
        (
            [
                _Q1,
                {
                    "role": "model",
                    "parts": [
                        {"text": "PRIVATE-THOUGHT", "thought": True},
                        {"text": "visible"},
                    ],
                },
            ],
            "",
        ),
        (
            [
                _Q1,
                {
                    "role": "assistant",
                    "content": {"answer": "A", "reasoning": "PRIVATE-REASONING"},
                },
            ],
            "",
        ),
    ],
    ids=[
        "stopped-before-answering",
        "ai-role-reply-after-an-older-one",
        "ai-role-reply",
        "tool-call-arguments-only",
        "gemini-parts-with-a-thought",
        "content-with-reasoning",
    ],
)
def test_a_graph_state_sends_only_this_turns_readable_reply(
    load, messages, text
) -> None:
    adapter = load(
        "class Graph:\n    async def ainvoke(self, state):\n        return {}\ngraph = Graph()\n",
        name="turn_graph",
    )
    reply = adapter._response_text({"messages": messages})
    assert reply == text
    for private in ("A1-OLD-REPLY", "4111", "PRIVATE", "{"):
        if private not in text:
            assert private not in reply


def test_a_graph_state_with_no_messages_is_still_refused(load) -> None:
    adapter = load(
        "class Graph:\n    async def ainvoke(self, state):\n        return {}\ngraph = Graph()\n",
        name="empty_state_graph",
    )
    with pytest.raises(ValueError):
        adapter._response_text({"messages": []})


CONTEXT_GRAPH = """
from dataclasses import dataclass
from typing import Optional
from typing_extensions import TypedDict
from langgraph.pregel import Pregel
from langchain_core.runnables.base import RunnableBindingBase

SEEN = []


@dataclass
class Context:
    pass


class PlainContext:
    pass


class TypedDictContext(TypedDict, total=False):
    model: str


class Graph(Pregel):
    context_schema = SCHEMA

    async def ainvoke(self, state, config=None, EXTRA_PARAM):
        SEEN.append(RECEIVED)
        return {"final_report": "ok"}


graph = GRAPH
"""


@pytest.mark.parametrize(
    ("schema_expr", "extra_param", "received_expr", "graph_expr", "expected"),
    [
        ("Context", "*, context='MISSING'", "context", "Graph()", [{}]),
        ("None", "*, context='MISSING'", "context", "Graph()", ["MISSING"]),
        ("PlainContext", "*, context='MISSING'", "context", "Graph()", ["MISSING"]),
        ("TypedDictContext", "*, context='MISSING'", "context", "Graph()", ["MISSING"]),
        ("Optional[dict]", "*, context='MISSING'", "context", "Graph()", ["MISSING"]),
        ("dict[str, int]", "*, context='MISSING'", "context", "Graph()", ["MISSING"]),
        (
            "Context",
            "**kwargs",
            "kwargs.get('context', 'MISSING')",
            "Graph()",
            ["MISSING"],
        ),
        (
            "Context",
            "*, context='MISSING'",
            "context",
            "RunnableBindingBase(bound=Graph())",
            [{}],
        ),
    ],
    ids=[
        "with_dataclass_schema",
        "without_schema",
        "plain_class_schema",
        "typeddict_schema",
        "non_class_schema",
        "generic_alias_schema",
        "without_context_param",
        "wrapped_binding",
    ],
)
def test_context_schema_gating_with_stand_in_langgraph(
    load,
    request,
    stand_in_langgraph,
    schema_expr,
    extra_param,
    received_expr,
    graph_expr,
    expected,
) -> None:
    source = (
        CONTEXT_GRAPH.replace("SCHEMA", schema_expr)
        .replace("EXTRA_PARAM", extra_param)
        .replace("RECEIVED", received_expr)
        .replace("GRAPH", graph_expr)
    )
    pkg = f"ctx_graph_{request.node.callspec.id}"
    adapter = load(source, pkg)

    assert adapter._invoke({"new_message": {"content": "hi"}}) == {"content": "ok"}
    assert sys.modules[f"{pkg}.graph"].SEEN == expected


def test_context_schema_passes_fresh_dict_per_turn(load, stand_in_langgraph) -> None:
    source = (
        CONTEXT_GRAPH.replace("SCHEMA", "Context")
        .replace("EXTRA_PARAM", "*, context='MISSING'")
        .replace("RECEIVED", "context")
        .replace("GRAPH", "Graph()")
    )
    adapter = load(source, "ctx_fresh_graph")
    assert adapter._invoke({"new_message": {"content": "turn 1"}}) == {"content": "ok"}
    assert adapter._invoke({"new_message": {"content": "turn 2"}}) == {"content": "ok"}
    seen = sys.modules["ctx_fresh_graph.graph"].SEEN
    assert len(seen) == 2
    assert seen[0] == {} and seen[1] == {}
    assert seen[0] is not seen[1]


def test_real_langgraph_context_schema_builds_defaults_per_turn(
    load, monkeypatch
) -> None:
    pytest.importorskip("langgraph.graph")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    graph_source = """
import os
from dataclasses import dataclass, field, fields
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.runtime import Runtime


@dataclass(kw_only=True)
class Context:
    model: str = field(default="default-model")

    def __post_init__(self) -> None:
        for f in fields(self):
            if f.init and getattr(self, f.name) == f.default:
                setattr(self, f.name, os.environ.get(f.name.upper(), f.default))


async def node(state: MessagesState, runtime: Runtime[Context]):
    return {"messages": [AIMessage(content=f"model={runtime.context.model}")]}


builder = StateGraph(MessagesState, context_schema=Context)
builder.add_node("agent", node)
builder.add_edge("__start__", "agent")
graph = builder.compile()
"""
    monkeypatch.delenv("MODEL", raising=False)
    adapter = load(graph_source, "real_ctx_graph")
    assert adapter._invoke({"new_message": {"content": "hi"}}) == {
        "content": "model=default-model"
    }
    monkeypatch.setenv("MODEL", "override-model")
    assert adapter._invoke({"new_message": {"content": "hi again"}}) == {
        "content": "model=override-model"
    }


def test_real_langgraph_pydantic_and_typeddict_context_schemas(load) -> None:
    pytest.importorskip("langgraph.graph")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    pydantic_source = """
from pydantic import BaseModel
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.runtime import Runtime


class Context(BaseModel):
    model: str = "pydantic-default"


async def node(state: MessagesState, runtime: Runtime[Context]):
    return {"messages": [AIMessage(content=f"pydantic={runtime.context.model}")]}


builder = StateGraph(MessagesState, context_schema=Context)
builder.add_node("agent", node)
builder.add_edge("__start__", "agent")
graph = builder.compile()
"""
    pydantic_adapter = load(pydantic_source, "real_pydantic_ctx_graph")
    assert pydantic_adapter._CONTEXTUAL is True
    assert pydantic_adapter._invoke({"new_message": {"content": "hi"}}) == {
        "content": "pydantic=pydantic-default"
    }

    typeddict_source = """
from typing_extensions import TypedDict
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.runtime import Runtime


class Context(TypedDict, total=False):
    model: str


async def node(state: MessagesState, runtime: Runtime[Context]):
    return {"messages": [AIMessage(content=f"typeddict={runtime.context!r}")]}


builder = StateGraph(MessagesState, context_schema=Context)
builder.add_node("agent", node)
builder.add_edge("__start__", "agent")
graph = builder.compile()
"""
    td_adapter = load(typeddict_source, "real_typeddict_ctx_graph")
    assert td_adapter._CONTEXTUAL is False
    assert td_adapter._invoke({"new_message": {"content": "hi"}}) == {
        "content": "typeddict=None"
    }


def test_real_langgraph_non_class_context_schema_skips_context(load) -> None:
    pytest.importorskip("langgraph.graph")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    non_class_source = """
from typing import Optional
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.runtime import Runtime


async def node(state: MessagesState, runtime: Runtime[Optional[dict]]):
    return {"messages": [AIMessage(content=f"optional_dict={runtime.context!r}")]}


builder = StateGraph(MessagesState, context_schema=Optional[dict])
builder.add_node("agent", node)
builder.add_edge("__start__", "agent")
graph = builder.compile()
"""
    non_class_adapter = load(non_class_source, "real_optional_dict_ctx_graph")
    # Passing context={} to a non-class context_schema crashes LangGraph's issubclass() check;
    # the adapter must skip context={} and leave runtime.context as None.
    assert non_class_adapter._CONTEXTUAL is False
    assert non_class_adapter._invoke({"new_message": {"content": "hi"}}) == {
        "content": "optional_dict=None"
    }


def test_real_langgraph_required_context_field_fails_with_clear_error(load) -> None:
    pytest.importorskip("langgraph.graph")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    graph_source = """
from dataclasses import dataclass
from langchain_core.messages import AIMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.runtime import Runtime


@dataclass(kw_only=True)
class RequiredContext:
    user_id: str


async def node(state: MessagesState, runtime: Runtime[RequiredContext]):
    return {"messages": [AIMessage(content=runtime.context.user_id)]}


builder = StateGraph(MessagesState, context_schema=RequiredContext)
builder.add_node("agent", node)
builder.add_edge("__start__", "agent")
graph = builder.compile()
"""
    adapter = load(graph_source, "real_req_ctx_graph")
    server, url = _serve(adapter)
    try:
        status, body = _post(url)
    finally:
        server.shutdown()
        server.server_close()

    assert status == 500
    assert "user_id" in body["error"]


RECORDING_GRAPH = """
SEEN = []


class Graph:
    async def ainvoke(self, state):
        SEEN.append(state["messages"])
        return {"final_report": "ok"}


graph = Graph()
"""


@pytest.mark.parametrize(
    "blank_entry",
    [
        {"role": "user"},
        {"role": "user", "content": None},
        {"role": "user", "content": ""},
        {"role": "user", "content": "   \t\n"},
        {"content": "   "},
        {"role": "assistant"},
        {"role": "assistant", "content": None},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": " \n "},
        {"role": "ASSISTANT", "content": "  "},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "assistant", "content": None, "tool_calls": None},
    ],
    ids=[
        "user-missing",
        "user-none",
        "user-empty",
        "user-whitespace",
        "default-role-whitespace",
        "assistant-missing",
        "assistant-none",
        "assistant-empty",
        "assistant-whitespace",
        "assistant-uppercase-whitespace",
        "assistant-empty-tool-calls",
        "assistant-none-tool-calls",
    ],
)
def test_invoke_drops_blank_user_and_assistant_history_entries(
    load, blank_entry
) -> None:
    adapter = load(RECORDING_GRAPH, "history_blank_graph")
    kept = {"role": "user", "content": "Hello"}

    assert adapter._invoke({"messages": [blank_entry, kept], "new_message": kept}) == {
        "content": "ok"
    }
    assert sys.modules["history_blank_graph.graph"].SEEN == [[kept]]


def test_invoke_keeps_tool_calls_tool_results_system_and_normal_turns(load) -> None:
    adapter = load(RECORDING_GRAPH, "history_keep_graph")
    tool_calls = [{"id": "call_1", "name": "lookup", "args": {"order": "42"}}]
    history = [
        {"role": "system", "content": "Be concise."},
        {"role": "system", "content": ""},
        {"role": "system", "content": None},
        {"role": "user", "content": None},
        {"role": "user", "content": "  Check order 42  "},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": "", "tool_calls": tool_calls},
        {"role": "assistant", "content": None, "tool_calls": tool_calls},
        {"role": "tool", "tool_call_id": "call_1", "name": "lookup", "content": ""},
        {
            "role": "tool",
            "tool_call_id": "call_2",
            "name": "lookup",
            "content": "shipped",
        },
        {"role": "assistant", "content": "   "},
        {"role": "assistant", "content": "Order 42 shipped."},
        {"role": "user", "content": "Thanks"},
    ]

    assert adapter._invoke(
        {"messages": history, "new_message": {"role": "user", "content": "Thanks"}}
    ) == {"content": "ok"}
    assert sys.modules["history_keep_graph.graph"].SEEN == [
        [
            {"role": "system", "content": "Be concise."},
            {"role": "system", "content": ""},
            {"role": "system", "content": ""},
            {"role": "user", "content": "  Check order 42  "},
            {"role": "assistant", "content": "", "tool_calls": tool_calls},
            {"role": "assistant", "content": "", "tool_calls": tool_calls},
            {
                "role": "tool",
                "content": "",
                "tool_call_id": "call_1",
                "name": "lookup",
            },
            {
                "role": "tool",
                "content": "shipped",
                "tool_call_id": "call_2",
                "name": "lookup",
            },
            {"role": "assistant", "content": "Order 42 shipped."},
            {"role": "user", "content": "Thanks"},
        ]
    ]


def test_invoke_skips_blank_new_message_and_deduplicates_tool_result(load) -> None:
    adapter = load(RECORDING_GRAPH, "history_new_message_graph")
    kept = {"role": "user", "content": "Hello"}
    for blank_new_message in (
        {},
        {"content": None},
        {"content": ""},
        {"role": "user", "content": "   "},
        {"role": "assistant", "content": "\n"},
    ):
        assert adapter._invoke(
            {"messages": [kept], "new_message": blank_new_message}
        ) == {"content": "ok"}

    tool_result = {
        "role": "tool",
        "tool_call_id": "call_1",
        "name": "lookup",
        "content": "shipped",
    }
    assert adapter._invoke(
        {"messages": [kept, tool_result], "new_message": dict(tool_result)}
    ) == {"content": "ok"}
    assert sys.modules["history_new_message_graph.graph"].SEEN == [
        [kept],
        [kept],
        [kept],
        [kept],
        [kept],
        [kept, tool_result],
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "messages": [
                {"role": "user", "content": ""},
                {"role": "assistant", "content": None},
            ]
        },
        {
            "messages": [{"role": "user", "content": "   "}],
            "new_message": {"content": "   "},
        },
        {"new_message": {"content": None}},
        {"new_message": {"content": ""}},
        {"new_message": {}},
    ],
    ids=[
        "only-blank-history",
        "blank-history-and-new-message",
        "none-new-message",
        "empty-new-message",
        "missing-new-message-content",
    ],
)
def test_invoke_rejects_requests_with_only_blank_messages(load, payload) -> None:
    adapter = load(RECORDING_GRAPH, "history_empty_graph")

    with pytest.raises(ValueError, match="chat request contains no messages"):
        adapter._invoke(payload)
    assert sys.modules["history_empty_graph.graph"].SEEN == []


def test_invoke_decodes_fi_alk_json_string_tool_calls(load) -> None:
    from fi.simulate.agent.wrappers.http import _messages_for_protocol

    adapter = load(RECORDING_GRAPH, "history_alk_protocol_graph")
    first_call = [{"id": "c1", "name": "lookup", "args": {"order": "42"}}]
    second_call = [
        {
            "id": "c2",
            "type": "function",
            "function": {"name": "status", "arguments": '{"order":"42"}'},
        }
    ]
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": first_call},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {
            "role": "assistant",
            "content": "Checking status.",
            "tool_calls": second_call,
        },
        {"role": "tool", "tool_call_id": "c2", "content": "shipped"},
    ]
    encoded = _messages_for_protocol(history, "fi.alk")
    assert isinstance(encoded[1]["tool_calls"], str)
    assert isinstance(encoded[3]["tool_calls"], str)

    assert adapter._invoke(
        {"messages": encoded, "new_message": dict(history[-1])}
    ) == {"content": "ok"}

    assistant_turn = {"role": "assistant", "content": None, "tool_calls": first_call}
    assert adapter._invoke(
        {
            "messages": _messages_for_protocol([history[0], assistant_turn], "fi.alk"),
            "new_message": dict(assistant_turn),
        }
    ) == {"content": "ok"}

    assert sys.modules["history_alk_protocol_graph.graph"].SEEN == [
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": first_call},
            {"role": "tool", "content": "ok", "tool_call_id": "c1"},
            {
                "role": "assistant",
                "content": "Checking status.",
                "tool_calls": second_call,
            },
            {"role": "tool", "content": "shipped", "tool_call_id": "c2"},
        ],
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": first_call},
        ],
    ]


@pytest.mark.parametrize(
    "raw_tool_calls",
    ["", "   ", "{not json", "[]", "{}", "null", "123", '"[]"'],
    ids=[
        "empty-string",
        "whitespace-string",
        "invalid-json",
        "empty-json-list",
        "json-object",
        "json-null",
        "json-number",
        "double-encoded-list",
    ],
)
def test_invoke_ignores_empty_or_invalid_tool_calls_strings(
    load, raw_tool_calls: str
) -> None:
    adapter = load(RECORDING_GRAPH, "history_bad_tool_calls_graph")
    kept = {"role": "user", "content": "Hello"}
    with_text = {
        "role": "assistant",
        "content": "Still answering.",
        "tool_calls": raw_tool_calls,
    }
    blank = {"role": "assistant", "content": "", "tool_calls": raw_tool_calls}

    assert adapter._invoke(
        {"messages": [blank, with_text, kept], "new_message": kept}
    ) == {"content": "ok"}
    assert sys.modules["history_bad_tool_calls_graph.graph"].SEEN == [
        [{"role": "assistant", "content": "Still answering."}, kept]
    ]


REAL_STORE_GRAPH = """
from dataclasses import dataclass
from langchain_core.messages import AIMessage
from langgraph.graph import StateGraph, MessagesState, START, END
from langgraph.runtime import Runtime


@dataclass
class Context:
    user_id: str = "u1"


async def call_model(state: MessagesState, runtime: Runtime[Context]):
    user_id = runtime.context.user_id
    last = state["messages"][-1]
    query = last.content if hasattr(last, "content") else last["content"]
    memories = await runtime.store.asearch(("memories", user_id), query=query, limit=10)
    await runtime.store.aput(
        ("memories", user_id),
        f"mem-{len(memories)}",
        {"content": query},
    )
    return {
        "messages": [
            AIMessage(content=f"user={user_id} count={len(memories)} last={query}")
        ]
    }


builder = StateGraph(MessagesState, context_schema=Context)
builder.add_node("call_model", call_model)
builder.add_edge(START, "call_model")
builder.add_edge("call_model", END)
graph = builder.compile()
"""


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "\ngraph = graph.with_retry()\n",
        "\ngraph = graph.with_config(tags=['source'])\n",
    ],
    ids=["plain", "with-retry", "with-config"],
)
def test_real_langgraph_without_store_receives_default_in_memory_store(
    load, request, suffix: str
) -> None:
    pytest.importorskip("langgraph.store.memory")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    pkg = f"store_default_graph_{request.node.callspec.id.replace('-', '_')}"
    adapter = load(REAL_STORE_GRAPH + suffix, pkg)

    assert _turn(adapter, "likes hiking") == "user=u1 count=0 last=likes hiking"
    assert _turn(adapter, "moved to Seattle") == "user=u1 count=1 last=moved to Seattle"


def test_real_langgraph_with_explicit_store_preserves_source_store(load) -> None:
    pytest.importorskip("langgraph.store.memory")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    source = REAL_STORE_GRAPH.replace(
        "graph = builder.compile()",
        "from langgraph.store.memory import InMemoryStore\n"
        "explicit_store = InMemoryStore()\n"
        "explicit_store.put(('memories', 'u1'), 'seed-1', {'content': 'vegan'})\n"
        "graph = builder.compile(store=explicit_store)",
    )
    adapter = load(source, "store_explicit_graph")

    assert _turn(adapter, "dinner?") == "user=u1 count=1 last=dinner?"
    assert _turn(adapter, "dessert?") == "user=u1 count=2 last=dessert?"


def test_default_in_memory_store_persists_across_conversations_in_same_process(
    load,
) -> None:
    pytest.importorskip("langgraph.store.memory")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    adapter = load(REAL_STORE_GRAPH, "store_shared_process_graph")

    first = adapter._invoke(
        {"thread_id": "conv-1", "new_message": {"content": "likes tea"}}
    )
    second = adapter._invoke(
        {"thread_id": "conv-2", "new_message": {"content": "prefers green"}}
    )
    assert first == {"content": "user=u1 count=0 last=likes tea"}
    assert second == {"content": "user=u1 count=1 last=prefers green"}


def _callable_job(*, timeout_seconds: float | None = None):
    from fi.alk.harness.job import HarnessJob

    agent: dict = {"connector": "auto", "secret_refs": {}}
    if timeout_seconds is not None:
        agent["config"] = {"chat_call_timeout_seconds": timeout_seconds}
    return HarnessJob.model_validate(
        {
            "job_id": "job-lg-route",
            "run_id": "run-lg-route",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": agent,
            "scenario_count": 1,
            "metadata": {},
            "runtime": {
                "isolation": "dedicated_vm",
                "cpu_units": 2,
                "memory_mb": 4096,
                "parallelism": 1,
            },
        }
    )


def _plan_explicit_callable(
    repo: Path, entrypoint: str, *, timeout_seconds: float | None = None
):
    from fi.alk.harness.bundle_author_v2 import resolve_environment_plan

    plan = resolve_environment_plan(
        repo,
        _callable_job(timeout_seconds=timeout_seconds),
        contract_modality="chat",
        contract_interface_kind="callable",
        contract_runtime={
            "language": "python",
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": entrypoint,
            },
        },
    )
    return next(p for p in plan.processes if p.name == plan.control_service)


def _plan_implicit_langgraph(repo: Path, *, timeout_seconds: float | None = None):
    from fi.alk.harness.bundle_author_v2 import resolve_environment_plan

    plan = resolve_environment_plan(
        repo,
        _callable_job(timeout_seconds=timeout_seconds),
        contract_modality="chat",
        contract_interface_kind="callable",
        contract_runtime={
            "language": "python",
            "execution": "auto",
            "command": [],
        },
    )
    return next(p for p in plan.processes if p.name == plan.control_service)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _planned_command_and_env(
    control, port: int, *, extra_env: dict[str, str] | None = None
) -> tuple[list[str], dict[str, str]]:
    idx = control.run_command.index("-c")
    cmd = [sys.executable, *control.run_command[idx:]]
    env = {
        **os.environ,
        **{k: v for k, v in control.environment.items() if "{{" not in v},
        "PORT": str(port),
        **(extra_env or {}),
    }
    return cmd, env


@contextlib.contextmanager
def _serve_planned_adapter(
    repo: Path, control, *, extra_env: dict[str, str] | None = None
):
    port = _free_port()
    cmd, env = _planned_command_and_env(control, port, extra_env=extra_env)
    process = subprocess.Popen(
        cmd,
        cwd=repo,
        env=env,
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base}/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                try:
                    process.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    continue
                err = (
                    process.stderr.read().decode("utf-8", errors="replace")
                    if process.stderr
                    else ""
                )
                pytest.fail(f"adapter exited early ({process.returncode}): {err}")
        else:
            pytest.fail(f"adapter at {base} did not answer /health in time")
        yield base
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        if process.stderr is not None:
            process.stderr.close()


def _post_invoke(base: str, text: str, thread_id: str = "t1") -> str:
    payload = {
        "thread_id": thread_id,
        "messages": [{"role": "user", "content": text}],
        "new_message": {"role": "user", "content": text},
    }
    request = urllib.request.Request(
        f"{base}/invoke",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        assert response.status == 200
        return json.loads(response.read())["content"]


@pytest.mark.parametrize(
    ("entrypoint", "extra_graphs", "timeout_seconds", "expected_limit"),
    [
        ("memory_pkg.graph:graph", {}, None, "299.0"),
        ("memory_pkg.graph:graph", {}, 200, "199.0"),
        (
            "memory_pkg.graph:graph",
            {"other": "./src/memory_pkg/other.py:graph"},
            200,
            "199.0",
        ),
    ],
    ids=["default-deadline", "custom-timeout-200", "multi-graph-timeout-200"],
)
def test_explicit_entrypoint_defers_to_load_time_with_same_turn_limit_as_implicit_graph(
    tmp_path: Path,
    monkeypatch,
    entrypoint: str,
    extra_graphs: dict[str, str],
    timeout_seconds: float | None,
    expected_limit: str,
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _callback_adapter_source,
        _langgraph_adapter_source,
    )

    monkeypatch.delenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", raising=False)
    repo = tmp_path / "repo"
    pkg = repo / "src" / "memory_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "graph.py").write_text("graph = builder.compile()\n", encoding="utf-8")
    (pkg / "other.py").write_text("graph = builder.compile()\n", encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps(
            {
                "graphs": {
                    "primary": "./src/memory_pkg/graph.py:graph",
                    **extra_graphs,
                }
            }
        ),
        encoding="utf-8",
    )

    control = _plan_explicit_callable(
        repo, entrypoint, timeout_seconds=timeout_seconds
    )

    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == entrypoint
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment
    assert control.environment["ALK_LANGGRAPH_TIMEOUT_SECONDS"] == expected_limit
    assert control.run_command[-3:] == [
        "-c",
        _callback_adapter_source(),
        _langgraph_adapter_source(),
    ]

    if not extra_graphs:
        implicit = _plan_implicit_langgraph(repo, timeout_seconds=timeout_seconds)
        assert (
            implicit.environment["ALK_LANGGRAPH_ENTRYPOINT"]
            == "src/memory_pkg/graph.py:graph"
        )
        assert "ALK_CALLBACK_ENTRYPOINT" not in implicit.environment
        assert (
            implicit.environment["ALK_LANGGRAPH_TIMEOUT_SECONDS"]
            == control.environment["ALK_LANGGRAPH_TIMEOUT_SECONDS"]
        )
        assert implicit.run_command[-2:] == ["-c", _langgraph_adapter_source()]


def test_handed_over_graph_enforces_configured_chat_call_timeout_seconds(
    tmp_path: Path,
) -> None:
    pytest.importorskip("langgraph.graph")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "slow_graph.py").write_text(
        "import asyncio\n"
        "from langchain_core.messages import AIMessage\n"
        "from langgraph.graph import END, START, MessagesState, StateGraph\n"
        "async def slow(state: MessagesState):\n"
        "    delay = float(state['messages'][-1].content)\n"
        "    await asyncio.sleep(delay)\n"
        "    return {'messages': [AIMessage(content=f'slept={delay}')]}\n"
        "builder = StateGraph(MessagesState)\n"
        "builder.add_node('slow', slow)\n"
        "builder.add_edge(START, 'slow')\n"
        "builder.add_edge('slow', END)\n"
        "graph = builder.compile()\n",
        encoding="utf-8",
    )

    short_control = _plan_explicit_callable(
        repo, "slow_graph:graph", timeout_seconds=0.5
    )
    assert short_control.environment["ALK_LANGGRAPH_TIMEOUT_SECONDS"] == "0.45"
    with _serve_planned_adapter(repo, short_control) as base:
        payload = {
            "thread_id": "t1",
            "messages": [{"role": "user", "content": "1.5"}],
            "new_message": {"role": "user", "content": "1.5"},
        }
        request = urllib.request.Request(
            f"{base}/invoke",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        started = time.monotonic()
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(request, timeout=10)
        elapsed = time.monotonic() - started
        assert exc_info.value.code == 500
        body = json.loads(exc_info.value.read())
        assert "RequestTimeout" in body["error"]
        assert "0.45s" in body["error"]
        assert elapsed < 4.0

    long_control = _plan_explicit_callable(
        repo, "slow_graph:graph", timeout_seconds=3.0
    )
    assert long_control.environment["ALK_LANGGRAPH_TIMEOUT_SECONDS"] == "2.7"
    with _serve_planned_adapter(repo, long_control) as base:
        assert _post_invoke(base, "0.6") == "slept=0.6"


@pytest.mark.parametrize(
    "entrypoint",
    [
        "memory_pkg.graph:graph.ainvoke",
        "memory_pkg.graph:graph.invoke",
    ],
    ids=["bound-ainvoke", "bound-invoke"],
)
def test_explicit_bound_method_matching_langgraph_json_defers_to_load_time_check(
    tmp_path: Path, entrypoint: str
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _callback_adapter_source,
        _langgraph_adapter_source,
    )

    repo = tmp_path / "repo"
    pkg = repo / "src" / "memory_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "graph.py").write_text("graph = builder.compile()\n", encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"primary": "./src/memory_pkg/graph.py:graph"}}),
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, entrypoint)

    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == entrypoint
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment
    assert "ALK_LANGGRAPH_TIMEOUT_SECONDS" in control.environment
    assert control.run_command[-3:] == [
        "-c",
        _callback_adapter_source(),
        _langgraph_adapter_source(),
    ]


REAL_EXPLICIT_STORE_MODULE = (
    REAL_STORE_GRAPH
    + "\n"
    + "wrapped_graph = builder.compile().with_retry()\n"
    + "from langgraph.store.memory import InMemoryStore\n"
    + "seeded_store = InMemoryStore()\n"
    + "seeded_store.put(('memories', 'u1'), 'seed-1', {'content': 'vegan'})\n"
    + "seeded_graph = builder.compile(store=seeded_store)\n"
)


@pytest.mark.parametrize(
    ("layout", "entrypoint", "first_count", "second_count"),
    [
        ("config-root", "demo_graph.graph:graph", 0, 1),
        ("config-src-installed", "demo_graph.graph:graph", 0, 1),
        ("implicit-src", None, 0, 1),
        ("no-config", "demo_graph:graph", 0, 1),
        ("no-config", "demo_graph:wrapped_graph", 0, 1),
        ("no-config", "demo_graph:graph.ainvoke", 0, 1),
        ("no-config", "demo_graph:graph.invoke", 0, 1),
        ("no-config", "demo_graph:seeded_graph", 1, 2),
    ],
    ids=[
        "with-langgraph-json-root",
        "with-langgraph-json-src-installed",
        "implicit-langgraph-json-src",
        "no-config-plain",
        "no-config-with-retry",
        "no-config-bound-ainvoke",
        "no-config-bound-invoke",
        "no-config-explicit-store",
    ],
)
def test_explicit_module_graph_reaches_langgraph_adapter_with_default_store(
    tmp_path: Path,
    layout: str,
    entrypoint: str | None,
    first_count: int,
    second_count: int,
) -> None:
    pytest.importorskip("langgraph.store.memory")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    repo = tmp_path / "repo"
    extra_env: dict[str, str] | None = None
    if layout == "config-root":
        pkg = repo / "demo_graph"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "graph.py").write_text(REAL_EXPLICIT_STORE_MODULE, encoding="utf-8")
        (repo / "langgraph.json").write_text(
            json.dumps({"graphs": {"agent": "./demo_graph/graph.py:graph"}}),
            encoding="utf-8",
        )
    elif layout in ("config-src-installed", "implicit-src"):
        pkg = repo / "src" / "demo_graph"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "graph.py").write_text(REAL_EXPLICIT_STORE_MODULE, encoding="utf-8")
        (repo / "langgraph.json").write_text(
            json.dumps({"graphs": {"agent": "./src/demo_graph/graph.py:graph"}}),
            encoding="utf-8",
        )
        if layout == "config-src-installed":
            extra_env = {"PYTHONPATH": str(repo / "src")}
    else:
        repo.mkdir(parents=True)
        (repo / "demo_graph.py").write_text(
            REAL_EXPLICIT_STORE_MODULE, encoding="utf-8"
        )

    control = (
        _plan_implicit_langgraph(repo)
        if entrypoint is None
        else _plan_explicit_callable(repo, entrypoint)
    )
    with _serve_planned_adapter(repo, control, extra_env=extra_env) as base:
        assert (
            _post_invoke(base, "likes hiking")
            == f"user=u1 count={first_count} last=likes hiking"
        )
        assert (
            _post_invoke(base, "moved north")
            == f"user=u1 count={second_count} last=moved north"
        )


REAL_CHECKPOINTER_MODULE = """
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph


async def call_model(state: MessagesState):
    return {"messages": [{"role": "assistant", "content": f"seen {len(state['messages'])}"}]}


builder = StateGraph(MessagesState)
builder.add_node("call_model", call_model)
builder.add_edge(START, "call_model")
builder.add_edge("call_model", END)
graph = builder.compile(checkpointer=MemorySaver())
wrapped_graph = builder.compile(checkpointer=MemorySaver()).with_retry()
"""


@pytest.mark.parametrize(
    ("with_config", "entrypoint"),
    [
        (True, "cp_graph:graph"),
        (False, "cp_graph:graph"),
        (False, "cp_graph:graph.ainvoke"),
        (False, "cp_graph:wrapped_graph"),
    ],
    ids=[
        "with-langgraph-json",
        "no-config-plain",
        "no-config-bound-ainvoke",
        "no-config-with-retry",
    ],
)
def test_explicit_module_graph_with_checkpointer_is_refused_at_load(
    tmp_path: Path, with_config: bool, entrypoint: str
) -> None:
    pytest.importorskip("langgraph.checkpoint.memory")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "cp_graph.py").write_text(REAL_CHECKPOINTER_MODULE, encoding="utf-8")
    if with_config:
        (repo / "langgraph.json").write_text(
            json.dumps({"graphs": {"agent": "./cp_graph.py:graph"}}),
            encoding="utf-8",
        )

    control = _plan_explicit_callable(repo, entrypoint)
    cmd, env = _planned_command_and_env(control, _free_port())
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode != 0
    assert "compiled with a checkpointer (InMemorySaver)" in result.stderr
    assert "sends the whole conversation every turn" in result.stderr


PLAIN_CALLABLES_MODULE = """
def reply_fn(message: str, thread_id: str = "") -> str:
    return f"fn:{message}:{thread_id}"


class CallableBot:
    def __call__(self, message: str) -> str:
        return f"bot:{message}"


class RunnerClass:
    def run(self, message: str) -> str:
        return f"runner:{message}"

    def respond(self, message: str) -> str:
        return f"respond:{message}"


class CustomRunnable:
    async def ainvoke(self, prompt: str) -> str:
        return f"custom:{prompt}"


custom_runnable = CustomRunnable()
"""


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        ("plain_agents:reply_fn", "fn:hello:t1"),
        ("plain_agents:CallableBot", "bot:hello"),
        ("plain_agents:RunnerClass", "runner:hello"),
        ("plain_agents:RunnerClass.respond", "respond:hello"),
        ("plain_agents:custom_runnable.ainvoke", "custom:hello"),
    ],
    ids=[
        "plain-function",
        "callable-class",
        "class-run-method",
        "class-explicit-method",
        "non-langgraph-runnable-ainvoke",
    ],
)
def test_explicit_plain_callables_classes_and_other_runnables_use_callback_adapter(
    tmp_path: Path, entrypoint: str, expected: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "plain_agents.py").write_text(PLAIN_CALLABLES_MODULE, encoding="utf-8")
    (repo / "other_graph.py").write_text("graph = object()\n", encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"other": "./other_graph.py:graph"}}),
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, entrypoint)
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == entrypoint
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hello") == expected


def test_explicit_non_langgraph_runnable_instance_stays_on_callback_adapter(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "plain_agents.py").write_text(PLAIN_CALLABLES_MODULE, encoding="utf-8")

    control = _plan_explicit_callable(repo, "plain_agents:custom_runnable")
    assert (
        control.environment["ALK_CALLBACK_ENTRYPOINT"] == "plain_agents:custom_runnable"
    )
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    cmd, env = _planned_command_and_env(control, _free_port())
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode != 0
    assert (
        "callback entrypoint is not callable: 'plain_agents:custom_runnable'"
        in result.stderr
    )


def test_explicit_langchain_non_pregel_runnable_stays_on_callback_adapter(
    tmp_path: Path,
) -> None:
    pytest.importorskip("langchain_core.runnables")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "lcel_mod.py").write_text(
        "from langchain_core.runnables import RunnableLambda\n"
        "chain = RunnableLambda(lambda x: x)\n",
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, "lcel_mod:chain")
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == "lcel_mod:chain"
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    cmd, env = _planned_command_and_env(control, _free_port())
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode != 0
    assert "callback entrypoint is not callable: 'lcel_mod:chain'" in result.stderr


def test_explicit_callable_sees_same_event_loop_at_import_and_turn(
    tmp_path: Path,
) -> None:
    pytest.importorskip("aiohttp")

    class Echo(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args) -> None:
            return

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        repo = tmp_path / "repo"
        repo.mkdir(parents=True)
        (repo / "loop_agent.py").write_text(
            "import asyncio\n"
            "import aiohttp\n"
            "try:\n"
            "    IMPORT_LOOP = asyncio.get_event_loop()\n"
            "except RuntimeError:\n"
            "    IMPORT_LOOP = asyncio.new_event_loop()\n"
            "    asyncio.set_event_loop(IMPORT_LOOP)\n"
            "SESSION = aiohttp.ClientSession(loop=IMPORT_LOOP)\n"
            "async def reply(message: str) -> str:\n"
            "    same = asyncio.get_running_loop() is IMPORT_LOOP\n"
            f"    async with SESSION.get('http://127.0.0.1:{upstream.server_address[1]}/') as resp:\n"
            "        body = await resp.text()\n"
            "    return f'{body} same={same}'\n",
            encoding="utf-8",
        )

        control = _plan_explicit_callable(repo, "loop_agent:reply")
        with _serve_planned_adapter(repo, control) as base:
            assert _post_invoke(base, "hi") == "ok same=True"
            with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
                assert resp.status == 200
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_explicit_module_graph_handover_runs_on_same_import_event_loop(
    tmp_path: Path,
) -> None:
    pytest.importorskip("langgraph.graph")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "loop_graph.py").write_text(
        "import asyncio\n"
        "from langgraph.graph import END, START, MessagesState, StateGraph\n"
        "try:\n"
        "    IMPORT_LOOP = asyncio.get_event_loop()\n"
        "except RuntimeError:\n"
        "    IMPORT_LOOP = asyncio.new_event_loop()\n"
        "    asyncio.set_event_loop(IMPORT_LOOP)\n"
        "async def call_model(state: MessagesState):\n"
        "    same = asyncio.get_running_loop() is IMPORT_LOOP\n"
        "    return {'messages': [{'role': 'assistant', 'content': f'same={same}'}]}\n"
        "builder = StateGraph(MessagesState)\n"
        "builder.add_node('call_model', call_model)\n"
        "builder.add_edge(START, 'call_model')\n"
        "builder.add_edge('call_model', END)\n"
        "graph = builder.compile()\n",
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, "loop_graph:graph")
    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hi") == "same=True"
        with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
            assert resp.status == 200


def test_explicit_callable_failing_import_runs_only_once(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    marker = repo / "imports.log"
    (repo / "boom_mod.py").write_text(
        "from pathlib import Path\n"
        f"with Path({str(marker)!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write('imported\\n')\n"
        "raise RuntimeError('import boom')\n",
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, "boom_mod:reply")
    cmd, env = _planned_command_and_env(control, _free_port())
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode != 0
    assert "import boom" in result.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == ["imported"]


def test_explicit_callable_does_not_add_src_to_sys_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "shadow_mod.py").write_text(
        "def reply(message: str) -> str:\n    return 'root'\n",
        encoding="utf-8",
    )
    (repo / "src" / "shadow_mod.py").write_text(
        "def reply(message: str) -> str:\n    return 'src'\n",
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, "shadow_mod:reply")
    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hi") == "root"


def test_explicit_callable_compose_route_mode_accepts_two_adapter_command(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _callback_adapter_source,
        _langgraph_adapter_source,
        route_start_refusal,
    )
    from fi.alk.harness.releases import _code_agent_process

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "agent.py").write_text(
        "def lookup_order(order_id: str) -> str:\n"
        "    return order_id\n\n"
        "def run_agent(message: str) -> str:\n"
        "    return lookup_order(message)\n",
        encoding="utf-8",
    )
    code_agent = {
        "runtime": {
            "language": "python",
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "callable",
                "protocol": "fi.alk",
                "entrypoint": "agent:run_agent",
            },
        },
        "tool_entrypoints": [
            {
                "tool": "lookup_order",
                "mode": "import",
                "module": "agent",
                "callable": "lookup_order",
            }
        ],
    }

    control, _capabilities, _readiness = _code_agent_process(
        repo, _callable_job(), code_agent, agent_tools=["lookup_order"]
    )
    bound = [{"name": "lookup_order", "module": "agent", "callable": "lookup_order"}]

    assert control.name == "agent"
    assert "ALK_WORLD_DOOR_URL" in control.environment
    assert control.run_command[-3:] == [
        "-c",
        _callback_adapter_source(),
        _langgraph_adapter_source(),
    ]
    assert (
        route_start_refusal(
            control.run_command, bound, control.environment, source=repo
        )
        == ""
    )

    # Extra or swapped -c arguments must still be refused by Compose route mode.
    for rejected in (
        [".venv/bin/python", "-c", _callback_adapter_source(), "print(1)"],
        [
            ".venv/bin/python",
            "-c",
            _callback_adapter_source(),
            _langgraph_adapter_source(),
            "extra",
        ],
        [
            ".venv/bin/python",
            "-c",
            _langgraph_adapter_source(),
            _callback_adapter_source(),
        ],
    ):
        assert "-c" in route_start_refusal(rejected, bound, source=repo)


def test_discovered_callback_keeps_two_arg_adapter_command_even_with_non_callable_entrypoint(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import (
        _callback_adapter_source,
        resolve_environment_plan,
    )

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "agent.py").write_text(
        "def agent_callback(agent_input):\n    return {'content': 'ok'}\n",
        encoding="utf-8",
    )
    plan = resolve_environment_plan(
        repo,
        _callable_job(),
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python",
            "execution": "auto",
            "command": [],
            "interface": {
                "kind": "http",
                "protocol": "fi.alk",
                "entrypoint": "agent:agent_callback",
            },
        },
    )
    control = next(p for p in plan.processes if p.name == plan.control_service)
    assert control.run_command[-2:] == ["-c", _callback_adapter_source()]


REAL_FUNCTIONAL_API_MODULE = """
from langgraph.func import entrypoint
from langgraph.graph import END, START, StateGraph


@entrypoint()
def wf(prompt: str) -> str:
    return f"echo:{prompt}"


@entrypoint()
async def async_wf(prompt: str) -> str:
    return f"echo:{prompt}"


def _raw_wf(prompt: str) -> str:
    return f"echo:{prompt}"


wrapped_wf = entrypoint()(_raw_wf)

str_builder = StateGraph(str)
str_builder.add_node("echo", lambda text: f"echo:{text}")
str_builder.add_edge(START, "echo")
str_builder.add_edge("echo", END)
str_graph = str_builder.compile()
"""


@pytest.mark.parametrize(
    ("with_config", "entrypoint"),
    [
        (False, "wf_mod:wf.invoke"),
        (False, "wf_mod:wf.ainvoke"),
        (False, "wf_mod:async_wf.ainvoke"),
        (True, "wf_mod:wf.invoke"),
        (True, "wf_mod:wf.ainvoke"),
        (True, "wf_mod:wrapped_wf.invoke"),
        (False, "wf_mod:str_graph.invoke"),
        (True, "wf_mod:str_graph.ainvoke"),
    ],
    ids=[
        "no-config-wf-invoke",
        "no-config-wf-ainvoke",
        "no-config-async-wf-ainvoke",
        "with-config-wf-invoke",
        "with-config-wf-ainvoke",
        "with-config-wrapped-wf-invoke",
        "no-config-str-state-graph-invoke",
        "with-config-str-state-graph-ainvoke",
    ],
)
def test_functional_api_entrypoint_and_non_messages_graphs_stay_on_callback_adapter(
    tmp_path: Path, with_config: bool, entrypoint: str
) -> None:
    pytest.importorskip("langgraph.func")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "wf_mod.py").write_text(REAL_FUNCTIONAL_API_MODULE, encoding="utf-8")
    if with_config:
        (repo / "langgraph.json").write_text(
            json.dumps(
                {
                    "graphs": {
                        "wf": "./wf_mod.py:wf",
                        "wrapped": "./wf_mod.py:wrapped_wf",
                        "str_graph": "./wf_mod.py:str_graph",
                    }
                }
            ),
            encoding="utf-8",
        )

    control = _plan_explicit_callable(repo, entrypoint)
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == entrypoint
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hi") == "echo:hi"


@pytest.mark.parametrize(
    ("with_config", "entrypoint"),
    [
        (False, "wf_mod:wf"),
        (True, "wf_mod:wf"),
        (True, "wf_mod:wrapped_wf"),
    ],
    ids=[
        "no-config-bare-wf",
        "with-config-bare-wf",
        "with-config-bare-wrapped-wf",
    ],
)
def test_functional_api_bare_entrypoint_stays_not_callable_as_on_callback_adapter(
    tmp_path: Path, with_config: bool, entrypoint: str
) -> None:
    pytest.importorskip("langgraph.func")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "wf_mod.py").write_text(REAL_FUNCTIONAL_API_MODULE, encoding="utf-8")
    if with_config:
        (repo / "langgraph.json").write_text(
            json.dumps(
                {
                    "graphs": {
                        "wf": "./wf_mod.py:wf",
                        "wrapped": "./wf_mod.py:wrapped_wf",
                    }
                }
            ),
            encoding="utf-8",
        )

    control = _plan_explicit_callable(repo, entrypoint)
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == entrypoint
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    cmd, env = _planned_command_and_env(control, _free_port())
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode != 0
    assert f"callback entrypoint is not callable: {entrypoint!r}" in result.stderr


def test_root_messages_graph_bound_ainvoke_with_langgraph_json_hands_over_at_load(
    tmp_path: Path,
) -> None:
    pytest.importorskip("langgraph.store.memory")
    langgraph_runtime = pytest.importorskip("langgraph.runtime")
    if not hasattr(langgraph_runtime, "Runtime"):
        pytest.skip("installed langgraph version predates Runtime/context_schema")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "demo_graph.py").write_text(REAL_EXPLICIT_STORE_MODULE, encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"agent": "./demo_graph.py:graph"}}),
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, "demo_graph:graph.ainvoke")
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == "demo_graph:graph.ainvoke"
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "likes hiking") == "user=u1 count=0 last=likes hiking"
        assert _post_invoke(base, "moved north") == "user=u1 count=1 last=moved north"


def test_compiled_langgraph_target_accepts_only_messages_state_graphs() -> None:
    pytest.importorskip("langgraph.func")
    from typing import TypedDict

    from langgraph.func import entrypoint
    from langgraph.graph import END, START, MessagesState, StateGraph

    from fi.alk.harness.callback_http_adapter import _compiled_langgraph_target

    class QueryInput(TypedDict):
        query: str

    class FullState(TypedDict):
        query: str
        messages: list

    class CustomMsgState(TypedDict):
        messages: list
        extra: str

    msg_graph = (
        StateGraph(MessagesState)
        .add_node("n", lambda s: s)
        .add_edge(START, "n")
        .add_edge("n", END)
        .compile()
    )
    custom_msg_graph = (
        StateGraph(CustomMsgState)
        .add_node("n", lambda s: s)
        .add_edge(START, "n")
        .add_edge("n", END)
        .compile()
    )
    query_input_graph = (
        StateGraph(FullState, input_schema=QueryInput)
        .add_node("n", lambda s: s)
        .add_edge(START, "n")
        .add_edge("n", END)
        .compile()
    )
    query_only_graph = (
        StateGraph(QueryInput)
        .add_node("n", lambda s: s)
        .add_edge(START, "n")
        .add_edge("n", END)
        .compile()
    )
    str_graph = (
        StateGraph(str)
        .add_node("n", lambda s: s)
        .add_edge(START, "n")
        .add_edge("n", END)
        .compile()
    )
    dict_graph = (
        StateGraph(dict)
        .add_node("n", lambda s: s)
        .add_edge(START, "n")
        .add_edge("n", END)
        .compile()
    )

    @entrypoint()
    def wf(prompt: str) -> str:
        return f"echo:{prompt}"

    assert _compiled_langgraph_target(msg_graph) is msg_graph
    assert _compiled_langgraph_target(msg_graph.ainvoke) is msg_graph
    assert _compiled_langgraph_target(msg_graph.invoke) is msg_graph
    assert _compiled_langgraph_target(msg_graph.with_retry()) is not None
    assert _compiled_langgraph_target(msg_graph.with_config(tags=["t"])) is not None
    assert _compiled_langgraph_target(custom_msg_graph) is custom_msg_graph

    assert _compiled_langgraph_target(query_input_graph) is None
    assert _compiled_langgraph_target(query_only_graph) is None
    assert _compiled_langgraph_target(str_graph) is None
    assert _compiled_langgraph_target(str_graph.invoke) is None
    assert _compiled_langgraph_target(dict_graph) is None
    assert _compiled_langgraph_target(wf) is None
    assert _compiled_langgraph_target(wf.invoke) is None
    assert _compiled_langgraph_target(wf.ainvoke) is None
    assert _compiled_langgraph_target(wf.with_retry().invoke) is None
    assert _compiled_langgraph_target(wf.with_config(tags=["t"]).ainvoke) is None


def test_compiled_langgraph_target_skips_import_when_langgraph_unloaded(
    monkeypatch,
) -> None:
    from fi.alk.harness.callback_http_adapter import _compiled_langgraph_target

    monkeypatch.delitem(sys.modules, "langgraph.graph.state", raising=False)
    assert _compiled_langgraph_target(lambda message: message) is None
    assert "langgraph.graph.state" not in sys.modules


def test_plain_callable_does_not_import_langgraph_or_emit_langchain_tracing(
    tmp_path: Path,
) -> None:
    pytest.importorskip("langgraph.graph")
    import shutil

    from fi.alk.harness import simulation_mark_bootstrap

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "plain_mod.py").write_text(
        "import sys\n"
        "def chat(message: str) -> str:\n"
        "    loaded = [\n"
        "        name\n"
        "        for name in (\n"
        "            'langchain_core',\n"
        "            'langchain_core.runnables.base',\n"
        "            'langgraph',\n"
        "            'langgraph.graph.state',\n"
        "        )\n"
        "        if name in sys.modules\n"
        "    ]\n"
        "    return 'loaded:' + ','.join(loaded)\n",
        encoding="utf-8",
    )
    control = _plan_explicit_callable(repo, "plain_mod:chat")

    # Even in an environment where langgraph is installed, a plain callable must not load it.
    with _serve_planned_adapter(repo, control) as base:
        reply = _post_invoke(base, "hi")
    loaded = [part for part in reply.removeprefix("loaded:").split(",") if part]
    assert "langgraph" not in loaded
    assert "langgraph.graph.state" not in loaded
    assert "langchain_core.runnables.base" not in loaded

    # Without fi.simulate installed, neither langgraph nor langchain_core should be loaded
    # and the framework observer must not record a spurious langchain_core note.
    hook_dir = tmp_path / "hook"
    hook_dir.mkdir()
    harness_dir = Path(simulation_mark_bootstrap.__file__).resolve().parent
    for fname in (
        "simulation_mark_bootstrap.py",
        "simulation_measure.py",
        "simulation_worker_events.py",
    ):
        shutil.copy2(harness_dir / fname, hook_dir / fname)
    (hook_dir / "sitecustomize.py").write_text(
        "import sys\n"
        "class _BlockFi:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'fi' or name.startswith('fi.'):\n"
        "            raise ModuleNotFoundError(name)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockFi())\n"
        "import simulation_mark_bootstrap\n"
        "simulation_mark_bootstrap.install()\n",
        encoding="utf-8",
    )
    trace_path = tmp_path / "trace.jsonl"
    port = _free_port()
    cmd, env = _planned_command_and_env(control, port)
    env.update(
        {
            "PYTHONPATH": str(hook_dir),
            "ALK_OBSERVE_FRAMEWORKS": "1",
            "HARNESS_TOOL_TRACE": str(trace_path),
            "ALK_HOOK_AUTH_TOKEN": "test-token",
        }
    )
    proc = subprocess.Popen(cmd, cwd=repo, env=env, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base}/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                try:
                    proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    continue
                err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                pytest.fail(f"adapter exited early ({proc.returncode}): {err}")
        else:
            pytest.fail(f"adapter at {base} did not answer /health in time")
        assert _post_invoke(base, "hi") == "loaded:"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        if proc.stderr is not None:
            proc.stderr.close()

    observing_path = Path(f"{trace_path}.observing")
    assert not observing_path.exists()


@pytest.mark.parametrize(
    "extra_files",
    [
        {"langgraph.py": "import sys\nprint('script ran')\nsys.exit(3)\n"},
        {
            "langgraph/__init__.py": "",
            "langgraph/graph/__init__.py": "raise TypeError('version clash')\n",
        },
    ],
    ids=["shadowing-langgraph-script", "broken-langgraph-import"],
)
def test_plain_callable_survives_shadowing_or_broken_langgraph_module(
    tmp_path: Path, extra_files: dict[str, str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "app.py").write_text(
        "def chat(message: str) -> str:\n    return f'ok:{message}'\n",
        encoding="utf-8",
    )
    for rel, content in extra_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    control = _plan_explicit_callable(repo, "app:chat")
    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hello") == "ok:hello"


NON_GRAPH_DECLARATIONS_MODULE = """
import contextlib
import functools


def chat(message: str) -> str:
    return f"chat:{message}"


lam = lambda message: f"lam:{message}"  # noqa: E731
part = functools.partial(chat)


def deco(fn):
    @functools.wraps(fn)
    def wrapped(message: str) -> str:
        return f"w:{fn(message)}"

    return wrapped


decorated = deco(chat)


class CallableAgent:
    def __call__(self, message: str) -> str:
        return f"call:{message}"


class RunnerAgent:
    def run(self, message: str) -> str:
        return f"run:{message}"


inst = CallableAgent()
bound = RunnerAgent().run


class _DummyBuilder:
    def compile(self):
        return object()


class _OtherLibraryCompiler:
    def compile(self, *args):
        return CallableAgent()


builder = _DummyBuilder()
reassigned = builder.compile()
reassigned = chat

cond_graph = chat
if False:
    cond_graph = builder.compile()

for_rebound = builder.compile()
for for_rebound in [chat]:
    pass

with_rebound = builder.compile()
with contextlib.nullcontext(chat) as with_rebound:
    pass

walrus_rebound = builder.compile()
if (walrus_rebound := chat):
    pass

global_rebound = builder.compile()


def _rebind_global():
    global global_rebound
    global_rebound = chat


_rebind_global()

globals_rebound = builder.compile()
globals()["globals_rebound"] = chat

other_lib_compiled = _OtherLibraryCompiler().compile(1)
"""


@pytest.mark.parametrize(
    ("module_name", "file_rel", "attr", "expected"),
    [
        ("pkg.g", "pkg/g.py", "CallableAgent", "call:hi"),
        ("pkg.g", "pkg/g.py", "RunnerAgent", "run:hi"),
        ("pkg.g", "pkg/g.py", "inst", "call:hi"),
        ("pkg.g", "pkg/g.py", "bound", "run:hi"),
        ("pkg.g", "pkg/g.py", "lam", "lam:hi"),
        ("pkg.g", "pkg/g.py", "part", "chat:hi"),
        ("pkg.g", "pkg/g.py", "decorated", "w:chat:hi"),
        ("pkg.g", "pkg/g.py", "reassigned", "chat:hi"),
        ("pkg.g", "pkg/g.py", "cond_graph", "chat:hi"),
        ("pkg.g", "pkg/g.py", "for_rebound", "chat:hi"),
        ("pkg.g", "pkg/g.py", "with_rebound", "chat:hi"),
        ("pkg.g", "pkg/g.py", "walrus_rebound", "chat:hi"),
        ("pkg.g", "pkg/g.py", "global_rebound", "chat:hi"),
        ("pkg.g", "pkg/g.py", "globals_rebound", "chat:hi"),
        ("pkg.g", "pkg/g.py", "other_lib_compiled", "call:hi"),
        ("pkg.re", "pkg/re.py", "chat", "chat:hi"),
        ("pkg.re", "pkg/re.py", "inst", "call:hi"),
        ("pkg.re", "pkg/re.py", "decorated", "w:chat:hi"),
        ("pkg.re", "pkg/re.py", "CallableAgent", "call:hi"),
        ("pkg.re", "pkg/re.py", "bound", "run:hi"),
    ],
    ids=[
        "class-call",
        "class-run",
        "callable-instance",
        "bound-method",
        "lambda",
        "functools-partial",
        "decorated-callable",
        "reassigned-after-compile",
        "conditional-compile",
        "for-loop-rebound",
        "with-as-rebound",
        "walrus-rebound",
        "global-rebound",
        "globals-dict-rebound",
        "other-library-compile",
        "imported-function",
        "imported-instance",
        "imported-decorated",
        "imported-class",
        "imported-bound-method",
    ],
)
def test_langgraph_json_non_graph_callables_stay_on_callback_adapter(
    tmp_path: Path, module_name: str, file_rel: str, attr: str, expected: str
) -> None:
    repo = tmp_path / "repo"
    pkg = repo / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "g.py").write_text(NON_GRAPH_DECLARATIONS_MODULE, encoding="utf-8")
    (pkg / "re.py").write_text(
        "from pkg.g import CallableAgent, bound, chat, decorated, inst\n",
        encoding="utf-8",
    )
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"agent": f"./{file_rel}:{attr}"}}),
        encoding="utf-8",
    )

    entrypoint = f"{module_name}:{attr}"
    control = _plan_explicit_callable(repo, entrypoint)
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == entrypoint
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hi") == expected


REAL_LANGGRAPH_JSON_SUB_MODULE = """
import warnings

warnings.simplefilter("ignore")

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import create_react_agent


async def stnode(state: MessagesState, *, store):
    memories = await store.asearch(("memories", "u1"))
    last = state["messages"][-1]
    query = last.content if hasattr(last, "content") else last["content"]
    await store.aput(("memories", "u1"), f"m-{len(memories)}", {"content": query})
    return {"messages": [AIMessage(content=f"count={len(memories)} last={query}")]}


def make_builder():
    builder = StateGraph(MessagesState)
    builder.add_node("agent", stnode)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    return builder


def make_graph():
    return make_builder().compile()


def make_cp_graph():
    return make_builder().compile(checkpointer=MemorySaver())


imported_graph = make_builder().compile()
imported_cp_graph = make_builder().compile(checkpointer=MemorySaver())


class _FakeModel(GenericFakeChatModel):
    def bind_tools(self, *args, **kwargs):
        return self


def _fake_replies():
    index = 0
    while True:
        index += 1
        yield AIMessage(content=f"react{index}")


def make_react():
    return create_react_agent(_FakeModel(messages=_fake_replies()), [])
"""

REAL_LANGGRAPH_JSON_ENTRY_MODULE = """
from langgraph.checkpoint.memory import MemorySaver
from app.sub import (
    imported_cp_graph,
    imported_graph,
    make_builder,
    make_cp_graph,
    make_graph,
    make_react,
)

builder = make_builder()
local_compile = builder.compile()
chained_compile = make_builder().compile()
factory_graph = make_graph()
wrapped_config = builder.compile().with_config(tags=["prod"])
wrapped_retry = builder.compile().with_retry()
react_graph = make_react()
local_cp = builder.compile(checkpointer=MemorySaver())
factory_cp = make_cp_graph()
"""


@pytest.mark.parametrize(
    ("attr", "expected_replies"),
    [
        ("local_compile", ["count=0 last=hi", "count=1 last=two"]),
        ("chained_compile", ["count=0 last=hi", "count=1 last=two"]),
        ("imported_graph", ["count=0 last=hi", "count=1 last=two"]),
        ("factory_graph", ["count=0 last=hi", "count=1 last=two"]),
        ("wrapped_config", ["count=0 last=hi", "count=1 last=two"]),
        ("wrapped_retry", ["count=0 last=hi", "count=1 last=two"]),
        ("react_graph", ["react1", "react2"]),
    ],
    ids=[
        "local-compile",
        "chained-compile",
        "imported-graph",
        "factory-graph",
        "wrapped-with-config",
        "wrapped-with-retry",
        "create-react-agent",
    ],
)
def test_langgraph_json_real_graphs_hand_over_at_load(
    tmp_path: Path, attr: str, expected_replies: list[str]
) -> None:
    pytest.importorskip("langgraph.store.memory")
    pytest.importorskip("langgraph.prebuilt")

    repo = tmp_path / "repo"
    pkg = repo / "app"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sub.py").write_text(REAL_LANGGRAPH_JSON_SUB_MODULE, encoding="utf-8")
    (pkg / "entry.py").write_text(REAL_LANGGRAPH_JSON_ENTRY_MODULE, encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"agent": f"./app/entry.py:{attr}"}}),
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, f"app.entry:{attr}")
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == f"app.entry:{attr}"
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment
    assert "ALK_LANGGRAPH_TIMEOUT_SECONDS" in control.environment

    with _serve_planned_adapter(repo, control) as base:
        assert _post_invoke(base, "hi") == expected_replies[0]
        assert _post_invoke(base, "two") == expected_replies[1]


@pytest.mark.parametrize(
    "attr",
    ["local_cp", "imported_cp_graph", "factory_cp"],
    ids=["local-compile-cp", "imported-cp", "factory-cp"],
)
def test_langgraph_json_checkpointer_graphs_refused_at_load(
    tmp_path: Path, attr: str
) -> None:
    pytest.importorskip("langgraph.checkpoint.memory")
    pytest.importorskip("langgraph.prebuilt")

    repo = tmp_path / "repo"
    pkg = repo / "app"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sub.py").write_text(REAL_LANGGRAPH_JSON_SUB_MODULE, encoding="utf-8")
    (pkg / "entry.py").write_text(REAL_LANGGRAPH_JSON_ENTRY_MODULE, encoding="utf-8")
    (repo / "langgraph.json").write_text(
        json.dumps({"graphs": {"agent": f"./app/entry.py:{attr}"}}),
        encoding="utf-8",
    )

    control = _plan_explicit_callable(repo, f"app.entry:{attr}")
    assert control.environment["ALK_CALLBACK_ENTRYPOINT"] == f"app.entry:{attr}"
    assert "ALK_LANGGRAPH_ENTRYPOINT" not in control.environment

    cmd, env = _planned_command_and_env(control, _free_port())
    result = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert "compiled with a checkpointer (InMemorySaver)" in result.stderr
    assert "sends the whole conversation every turn" in result.stderr


def test_callback_adapter_shared_target_parser_and_not_callable_error(
    monkeypatch,
) -> None:
    from fi.alk.harness import callback_http_adapter as cb

    assert cb._parse_callback_entrypoint("pkg.mod:attr") == ("pkg.mod", ["attr"])
    assert cb._parse_callback_entrypoint("pkg.mod:Class.method") == (
        "pkg.mod",
        ["Class", "method"],
    )
    for malformed in ("", "no_colon", ":attr", "pkg:", "pkg:..."):
        assert cb._parse_callback_entrypoint(malformed) is None

    sentinel = object()
    holder = types.SimpleNamespace(nested=sentinel)
    mod = types.ModuleType("_alk_target_parse_test")
    mod.holder = holder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_alk_target_parse_test", mod)

    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", "_alk_target_parse_test:holder.nested")
    assert cb._cached_entrypoint_object() is sentinel

    with pytest.raises(cb._CallbackNotCallableError) as caught:
        cb._load_callback()
    assert isinstance(caught.value, RuntimeError)
    assert "callback entrypoint is not callable" in str(caught.value)

    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", "_alk_target_parse_test:missing")
    assert cb._cached_entrypoint_object() is None

    monkeypatch.setenv("ALK_CALLBACK_ENTRYPOINT", "malformed_no_colon")
    assert cb._cached_entrypoint_object() is None
    with pytest.raises(RuntimeError, match="invalid ALK_CALLBACK_ENTRYPOINT") as bad:
        cb._load_callback()
    assert not isinstance(bad.value, cb._CallbackNotCallableError)
