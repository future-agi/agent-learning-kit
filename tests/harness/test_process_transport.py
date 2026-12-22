"""The persistent process transport: one agent process per conversation, one JSON line per turn."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from _transport_echo_agents import END_MARKER, FRAME_SPEC, write_process_agent
from pydantic import ValidationError

from fi.alk.harness.bundle_author_v2 import (
    _subprocess_adapter_environment,
    _subprocess_adapter_source,
)
from fi.alk.harness.chat_transport import create_chat_wrapper, wrapper_type_for
from fi.alk.harness.contract import CommandInput, RuntimeInterface
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper
from fi.simulate.agent.wrappers.process import ProcessAgentWrapper


def _turn(text: str, index: int = 0) -> AgentInput:
    message = {"role": "user", "content": text}
    return AgentInput(
        thread_id="conversation-1",
        turn_index=index,
        messages=[message],
        new_message=message,
    )


def _pid_of(content: str) -> int:
    return int(next(line for line in content.splitlines() if line.startswith("pid="))[4:])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_process_is_started_once_and_keeps_its_memory_across_turns(tmp_path):
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path), end_marker=END_MARKER, timeout=10
    )

    async def converse():
        try:
            first = await wrapper.call(_turn("Remember FAGI-ABC123 please"))
            second = await wrapper.call(_turn("What was the code?", 1))
            return first, second
        finally:
            await wrapper.aclose()

    first, second = asyncio.run(converse())
    assert first.content.splitlines()[0] == "Noted."
    assert second.content.splitlines()[0] == "FAGI-ABC123"
    assert _pid_of(first.content) == _pid_of(second.content)
    trace = second.metadata["external_agent"]
    assert trace["success"] is True
    assert trace["transport"] == "process"
    assert trace["process_starts"] == 1
    assert first.metadata["external_agent"]["process_started"] is True
    assert trace["process_started"] is False
    assert END_MARKER not in second.content


def test_each_turn_is_one_json_line_from_the_request_template(tmp_path):
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path) + ["line"],
        request_template={"text": "{{new_message_content}}", "turn": "{{turn_index}}"},
        response_path="content",
        timeout=10,
    )

    async def converse():
        try:
            return await wrapper.call(_turn("hello\nthere"))
        finally:
            await wrapper.aclose()

    response = asyncio.run(converse())
    # The newline inside the turn stays inside the one JSON line.
    assert response.content == "echo: hello\nthere"


def test_frames_assemble_a_streamed_reply_until_completion(tmp_path):
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path) + ["frames"],
        frames=FRAME_SPEC,
        timeout=10,
    )

    async def converse():
        try:
            return await wrapper.call(_turn("say these words"))
        finally:
            await wrapper.aclose()

    response = asyncio.run(converse())
    assert response.content.strip() == "echo: say these words"
    assert response.metadata["external_agent"]["reply_frames"] == 5


def test_a_reply_that_never_completes_times_out_as_a_connection_problem(tmp_path):
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path) + ["hang"],
        end_marker=END_MARKER,
        timeout=0.5,
    )

    async def converse():
        started = time.monotonic()
        try:
            response = await wrapper.call(_turn("hello"))
            return response, time.monotonic() - started, wrapper.process.running
        finally:
            await wrapper.aclose()

    response, elapsed, running = asyncio.run(converse())
    trace = response.metadata["external_agent"]
    assert elapsed < 5
    assert trace["success"] is False
    assert trace["timeout_error"] is True
    assert trace["failure_stage"] == "process_turn_timeout"
    # A late reply must never be read as the next turn's, so the process was stopped.
    assert running is False


def test_a_process_that_exits_mid_turn_is_reported_with_its_stderr(tmp_path):
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path) + ["exit"], end_marker=END_MARKER, timeout=5
    )
    response = asyncio.run(wrapper.call(_turn("hello")))
    trace = response.metadata["external_agent"]
    assert trace["success"] is False
    assert trace["network_error"] is True
    assert "exited 3" in trace["error"]
    assert "agent crashed" in trace["error"]


def test_cancel_kills_the_whole_process_tree_and_records_it(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path) + ["child", str(child_pid_file)],
        end_marker=END_MARKER,
        timeout=10,
    )

    async def converse():
        await wrapper.call(_turn("hello"))
        child = int(child_pid_file.read_text())
        assert _alive(child)
        await wrapper.cancel()
        return child

    child = asyncio.run(converse())
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)
    assert wrapper.process.running is False
    assert wrapper.cancelled is True
    assert wrapper.events and wrapper.events[0]["event"] == "cancelled"


def test_a_cancelled_turn_stops_the_process(tmp_path):
    wrapper = ProcessAgentWrapper(
        command=write_process_agent(tmp_path) + ["hang"], end_marker=END_MARKER, timeout=30
    )

    async def converse():
        task = asyncio.create_task(wrapper.call(_turn("hello")))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(converse())
    assert wrapper.cancelled is True
    assert wrapper.process.running is False


def test_persistent_mode_is_a_mode_of_the_command_kind():
    interface = RuntimeInterface(
        kind="command", mode="persistent", end_marker=END_MARKER, frames=FRAME_SPEC
    )
    assert interface.mode == "persistent"
    # A persistent command is reached through the HTTP bridge that keeps its process.
    assert wrapper_type_for(interface) is HTTPAgentWrapper
    assert isinstance(create_chat_wrapper(interface, "http://agent:8080"), HTTPAgentWrapper)
    assert "mode" not in RuntimeInterface(kind="command").model_dump()
    with pytest.raises(ValidationError, match="runtime_persistent_mode_requires_command"):
        RuntimeInterface(kind="http", port=8000, path="/chat", mode="persistent")
    with pytest.raises(ValidationError, match="runtime_end_marker_requires_persistent"):
        RuntimeInterface(kind="command", end_marker=END_MARKER)
    with pytest.raises(ValidationError, match="runtime_persistent_mode_requires_stdin_json"):
        RuntimeInterface(
            kind="command",
            mode="persistent",
            command_input=CommandInput(mode="stdin_text"),
        )
    with pytest.raises(ValidationError, match="runtime_frames_require"):
        RuntimeInterface(kind="command", frames=FRAME_SPEC)


def test_bridge_environment_carries_the_persistent_settings():
    environment = _subprocess_adapter_environment(
        ["python", "agent.py"],
        None,
        {"mode": "persistent", "end_marker": END_MARKER, "frames": FRAME_SPEC},
    )
    assert environment["ALK_SUBPROCESS_MODE"] == "persistent"
    assert environment["ALK_SUBPROCESS_END_MARKER"] == END_MARKER
    assert json.loads(environment["ALK_SUBPROCESS_FRAMES"]) == FRAME_SPEC
    assert "ALK_SUBPROCESS_MODE" not in _subprocess_adapter_environment(
        ["python", "agent.py"], None, {"mode": ""}
    )


def _start_bridge(monkeypatch, command, **settings):
    monkeypatch.setenv("ALK_SUBPROCESS_COMMAND", json.dumps(command))
    monkeypatch.delenv("ALK_SUBPROCESS_INPUT", raising=False)
    monkeypatch.setenv("ALK_SUBPROCESS_MODE", "persistent")
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    namespace = {"__name__": "compiled_command_bridge"}
    exec(_subprocess_adapter_source(), namespace)
    server = ThreadingHTTPServer(("127.0.0.1", 0), namespace["Handler"])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, namespace


def _post(server, path, body, timeout_header=None):
    headers = {"Content-Type": "application/json"}
    if timeout_header:
        headers["X-ALK-Turn-Timeout"] = timeout_header
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_address[1]}{path}",
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _invoke(thread_id, text):
    message = {"role": "user", "content": text}
    return {"thread_id": thread_id, "messages": [message], "new_message": message}


def test_bridge_keeps_one_process_per_conversation(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path),
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
    )
    try:
        assert _post(server, "/invoke", _invoke("a", "Remember FAGI-AAA111"))[0] == 200
        assert _post(server, "/invoke", _invoke("b", "Remember FAGI-BBB222"))[0] == 200
        status_a, reply_a = _post(server, "/invoke", _invoke("a", "What was it?"))
        status_b, reply_b = _post(server, "/invoke", _invoke("b", "What was it?"))
        assert (status_a, status_b) == (200, 200)
        assert reply_a["content"].splitlines()[0] == "FAGI-AAA111"
        assert reply_b["content"].splitlines()[0] == "FAGI-BBB222"
        assert _pid_of(reply_a["content"]) != _pid_of(reply_b["content"])
        assert set(namespace["_SESSIONS"]) == {"a", "b"}
        assert _post(server, "/close", {"thread_id": "a"}) == (200, {"closed": True})
        assert set(namespace["_SESSIONS"]) == {"b"}
    finally:
        for session in list(namespace["_SESSIONS"].values()):
            session.close()
        server.shutdown()
        server.server_close()


def test_bridge_times_out_a_reply_that_never_completes(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["hang"],
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
    )
    try:
        status, body = _post(server, "/invoke", _invoke("a", "hello"), timeout_header="1")
        assert status == 500
        assert "TimeoutError" in body["error"]
        assert namespace["_SESSIONS"] == {}
    finally:
        server.shutdown()
        server.server_close()


def test_bridge_reads_frames_until_completion(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["frames"],
        ALK_SUBPROCESS_FRAMES=json.dumps(FRAME_SPEC),
    )
    try:
        status, body = _post(server, "/invoke", _invoke("a", "two words"))
        assert status == 200
        assert body["content"].strip() == "echo: two words"
    finally:
        for session in list(namespace["_SESSIONS"].values()):
            session.close()
        server.shutdown()
        server.server_close()
