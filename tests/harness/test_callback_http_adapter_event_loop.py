import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ADAPTER = (
    Path(__file__).resolve().parents[2] / "src/fi/alk/harness/callback_http_adapter.py"
)

PAYLOAD = {
    "thread_id": "t1",
    "messages": [{"role": "user", "content": "hello"}],
    "new_message": {"role": "user", "content": "hello"},
}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def start_adapter(tmp_path):
    processes = []

    def start(
        source, entrypoint="agent_mod:agent_callback", extra_paths=(), extra_env=None
    ):
        (tmp_path / "agent_mod.py").write_text(source, encoding="utf-8")
        # Bundles embed the adapter's source and run it from the bundle, not the package.
        script = tmp_path / "adapter.py"
        script.write_text(ADAPTER.read_text(encoding="utf-8"), encoding="utf-8")
        port = _free_port()
        python_path = os.pathsep.join(str(p) for p in (*extra_paths, tmp_path))
        process = subprocess.Popen(
            [sys.executable, str(script)],
            env={
                **os.environ,
                "ALK_CALLBACK_ENTRYPOINT": entrypoint,
                "PORT": str(port),
                "PYTHONPATH": python_path,
                **(extra_env or {}),
            },
            stderr=subprocess.PIPE,
        )
        processes.append(process)
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1).close()
                return base
            except OSError:
                if process.poll() is not None:
                    pytest.fail(process.stderr.read().decode())
                time.sleep(0.2)
        pytest.fail("adapter did not answer /health in time")

    yield start
    for process in processes:
        process.terminate()
        process.wait(timeout=10)
        process.stderr.close()


def _invoke(base):
    request = urllib.request.Request(
        f"{base}/invoke",
        data=json.dumps(PAYLOAD).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        assert response.status == 200
        return json.loads(response.read())


def test_a_async_turns_share_one_live_loop(start_adapter):
    base = start_adapter(
        "import asyncio\n"
        "state = {'turns': 0}\n"
        "async def agent_callback(agent_input):\n"
        "    loop = asyncio.get_running_loop()\n"
        "    state['turns'] += 1\n"
        "    if state['turns'] == 1:\n"
        "        state['ready'] = asyncio.Event()\n"
        "        state['waiter'] = loop.create_task(state['ready'].wait())\n"
        "        await asyncio.sleep(0)\n"
        "    else:\n"
        "        if state['waiter'].get_loop() is not loop:\n"
        "            raise RuntimeError('turns must share a loop')\n"
        "        state['ready'].set()\n"
        "        await state['waiter']\n"
        "    return {'content': 'turn %d' % state['turns']}\n"
    )
    assert _invoke(base)["content"] == "turn 1"
    assert _invoke(base)["content"] == "turn 2"


def test_b_async_generator_turns_share_one_loop(start_adapter):
    base = start_adapter(
        "import asyncio\n"
        "state = {'turns': 0}\n"
        "async def agent_callback(agent_input):\n"
        "    loop = asyncio.get_running_loop()\n"
        "    state['turns'] += 1\n"
        "    if state.setdefault('loop', loop) is not loop:\n"
        "        raise RuntimeError('turns must share a loop')\n"
        "    yield 'partial'\n"
        "    yield 'final %d' % state['turns']\n"
    )
    assert _invoke(base)["content"] == "final 1"
    assert _invoke(base)["content"] == "final 2"


def test_c_sync_callback_needing_a_loop_runs_on_one_loop(start_adapter):
    base = start_adapter(
        "import asyncio\n"
        "state = {'turns': 0}\n"
        "def agent_callback(agent_input):\n"
        "    loop = asyncio.get_running_loop()\n"
        "    state['turns'] += 1\n"
        "    if state.setdefault('loop', loop) is not loop:\n"
        "        raise RuntimeError('turns must share a loop')\n"
        "    return 'sync %d' % state['turns']\n"
    )
    assert _invoke(base)["content"] == "sync 1"
    assert _invoke(base)["content"] == "sync 2"


def test_d_adapter_runs_when_fi_simulate_cannot_be_imported(start_adapter, tmp_path):
    """Pins the guarded import; it may also pass on the code before the shared loop."""
    package = tmp_path / "broken" / "fi"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "raise ImportError('fi is not installed')\n", encoding="utf-8"
    )
    base = start_adapter(
        "def agent_callback(agent_input):\n"
        "    return {'content': 'got ' + agent_input.new_message['content']}\n",
        extra_paths=(tmp_path / "broken",),
    )
    assert _invoke(base)["content"] == "got hello"


def _status_and_body(request, timeout):
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


def test_e_blocked_loop_times_out_the_turn_and_health_reports_it(start_adapter):
    base = start_adapter(
        "import time\n"
        "async def agent_callback(agent_input):\n"
        "    time.sleep(10)\n"
        "    return {'content': 'late'}\n",
        extra_env={"ALK_CALLBACK_TURN_TIMEOUT_SECONDS": "1"},
    )
    request = urllib.request.Request(
        f"{base}/invoke",
        data=json.dumps(PAYLOAD).encode(),
        headers={"Content-Type": "application/json"},
    )
    started = time.monotonic()
    status, body = _status_and_body(request, timeout=4.5)
    elapsed = time.monotonic() - started
    assert status == 500
    assert "did not finish within 1 seconds" in body["error"]
    assert elapsed < 4

    # The callback is still blocking the loop (about 10 s from the turn start).
    status, body = _status_and_body(
        urllib.request.Request(f"{base}/health"), timeout=4.5
    )
    assert status == 503
    assert body == {"status": "loop_unresponsive"}


def test_f_unreadable_turn_timeout_keeps_the_default_and_says_so(monkeypatch, capsys):
    from fi.alk.harness import callback_http_adapter as adapter

    monkeypatch.setenv("ALK_CALLBACK_TURN_TIMEOUT_SECONDS", "15m")
    assert adapter._read_turn_timeout() == adapter.DEFAULT_TURN_TIMEOUT_SECONDS
    err = capsys.readouterr().err
    assert "callback_turn_timeout_invalid value='15m' using=900" in err
