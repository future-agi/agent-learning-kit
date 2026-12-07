import asyncio
import inspect
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from fi.simulate import AgentInput, wrap_agent
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

ADAPTER = (
    Path(__file__).resolve().parents[2] / "src/fi/alk/harness/callback_http_adapter.py"
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _thread_reply(agent_input):
    return {"content": "thread " + agent_input.thread_id}


async def _async_chunks(agent_input):
    yield "hel"
    yield "lo"


def _sync_chunks(agent_input):
    yield "hel"
    yield "lo"


def _output_reply(agent_input):
    return {"output": "hello"}


def _empty_reply(agent_input):
    return None


async def _text_reply(agent_input):
    return "hello"


@pytest.fixture
def callback(request):
    return getattr(request, "param", _thread_reply)


@pytest.fixture
def adapter(tmp_path, callback):
    (tmp_path / "chat_agent.py").write_text(inspect.getsource(callback), encoding="utf-8")
    # Bundles embed the adapter's source and run it from the bundle, not from the package.
    script = tmp_path / "adapter.py"
    script.write_text(ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(script)],
        env={
            **os.environ,
            "ALK_CALLBACK_ENTRYPOINT": f"chat_agent:{callback.__name__}",
            "PORT": str(port),
            "PYTHONPATH": str(tmp_path),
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
def agent_input():
    message = {"role": "user", "content": "hello"}
    return AgentInput(thread_id="t1", messages=[message], new_message=message)


def _invoke(adapter, agent_input):
    endpoint = f"{adapter}/invoke"
    request = urllib.request.Request(
        endpoint,
        data=agent_input.model_dump_json().encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 200
        payload = json.load(response)
    wrapper = HTTPAgentWrapper(endpoint=endpoint, protocol="fi.alk")
    return wrapper._agent_response_from_payload(payload)


def test_a_callback_answers_from_the_request_thread(adapter, agent_input):
    """The request thread is not the main thread; nothing imported there may require it."""
    assert _invoke(adapter, agent_input).content == "thread t1"


@pytest.mark.parametrize(
    ("callback", "expected"),
    [
        (_async_chunks, "hello"),
        (_sync_chunks, "hello"),
        (_output_reply, "hello"),
        (_empty_reply, ""),
        (_text_reply, "hello"),
    ],
    indirect=["callback"],
)
def test_hosted_callback_content_matches_local(adapter, agent_input, callback, expected):
    local = asyncio.run(wrap_agent(callback).call(agent_input))
    local_content = local if isinstance(local, str) else local.content
    assert _invoke(adapter, agent_input).content == local_content == expected
