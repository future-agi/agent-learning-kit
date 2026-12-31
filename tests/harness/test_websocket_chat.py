import asyncio
import json
import threading
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from websockets.sync.server import serve

from fi.alk.harness import provision
from fi.alk.harness.chat_transport import create_chat_wrapper
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.run import voice
from fi.alk.harness.run.targets import RepositoryChatTarget
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.websocket import WebSocketAgentWrapper


@contextmanager
def _server(handler):
    server = serve(handler, "127.0.0.1", 0, compression=None)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with server:
            yield server.socket.getsockname()[1]
    finally:
        thread.join()


def _interface():
    return RuntimeInterface.model_validate(
        {"kind": "websocket", "protocol": "fi.alk", "port": 8000, "path": "/ws"}
    )


def test_create_websocket_chat_wrapper():
    wrapper = create_chat_wrapper(
        _interface(), "ws://127.0.0.1:8000", wrapper_type=WebSocketAgentWrapper
    )
    assert isinstance(wrapper, WebSocketAgentWrapper)
    assert wrapper.endpoint == "ws://127.0.0.1:8000/ws"


def test_repository_websocket_chat_echo(tmp_path, monkeypatch):
    def echo(connection):
        request = json.loads(connection.recv(timeout=5))
        connection.send(json.dumps({"content": request["new_message"]["content"]}))

    contract = AgentContract(runtime=Runtime(interface=_interface()))
    target = RepositoryChatTarget(contract, Mock(), world_root=tmp_path)
    monkeypatch.setattr(voice, "WorldWebhook", Mock())
    monkeypatch.setattr(provision, "connect_runner_network", lambda *_: None)
    monkeypatch.setattr(provision, "start_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(provision, "stop_runtime", lambda *_: None)
    monkeypatch.setattr(target, "_wait_ready", lambda _: None)

    async def converse():
        await target.open()
        try:
            assert await target.say("Hello there") == "Hello there"
        finally:
            await target.close()

    with _server(echo) as port:
        monkeypatch.setattr(
            provision, "runtime_endpoint", lambda *args, scheme: f"{scheme}://127.0.0.1:{port}"
        )
        asyncio.run(converse())


@pytest.mark.parametrize("kind", ["ping", "fragmented", "binary"])
def test_websocket_call_reads_complete_reply(kind):
    def reply(connection):
        connection.recv(timeout=5)
        if kind == "ping":
            if not connection.ping(b"").wait(5):
                return
            connection.pong(b"keepalive")
            connection.send('{"content":"hello"}')
        elif kind == "fragmented":
            connection.send(['{"content":"', 'hello"}'])
        else:
            connection.send(b'{"content":"hello"}')

    with _server(reply) as port:
        wrapper = WebSocketAgentWrapper(endpoint=f"ws://127.0.0.1:{port}/ws", timeout=5)
        response = asyncio.run(wrapper.call(AgentInput(thread_id="one", messages=[])))
    assert response.content == "hello"
    assert response.metadata["external_agent"]["success"] is True


def test_websocket_empty_data_is_not_a_json_reply():
    def reply(connection):
        connection.recv(timeout=5)
        connection.send("")

    with _server(reply) as port:
        wrapper = WebSocketAgentWrapper(endpoint=f"ws://127.0.0.1:{port}/ws", timeout=5)
        response = asyncio.run(wrapper.call(AgentInput(thread_id="one", messages=[])))
    assert response.metadata["external_agent"]["success"] is False
