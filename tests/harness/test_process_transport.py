"""The persistent process transport: one agent process per conversation, one JSON line per turn.

The process runs behind the sandbox's command bridge (``subprocess_http_adapter.py``), the only
path that runs it in production.
"""

from __future__ import annotations

import json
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
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper
from fi.simulate.agent.wrappers.http_stream import (
    HTTPStreamSpec,
    SSEFrame,
    SSEProtocolError,
    SSEReducer,
)


def _pid_of(content: str) -> int:
    return int(next(line for line in content.splitlines() if line.startswith("pid="))[4:])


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


def test_persistent_mode_requires_an_end_marker_or_frames():
    # Timing cannot tell where an unframed reply ends, so one explicit end is required.
    with pytest.raises(
        ValidationError, match="runtime_persistent_mode_requires_end_marker_or_frames"
    ):
        RuntimeInterface(kind="command", mode="persistent")
    assert RuntimeInterface(kind="command", mode="persistent", end_marker=END_MARKER).frames is None
    assert RuntimeInterface(kind="command", mode="persistent", frames=FRAME_SPEC).end_marker == ""


def test_bridge_refuses_persistent_mode_without_an_end_marker_or_frames(tmp_path, monkeypatch):
    monkeypatch.delenv("ALK_SUBPROCESS_END_MARKER", raising=False)
    monkeypatch.delenv("ALK_SUBPROCESS_FRAMES", raising=False)
    with pytest.raises(
        RuntimeError,
        match="persistent requires ALK_SUBPROCESS_END_MARKER or ALK_SUBPROCESS_FRAMES",
    ):
        _start_bridge(monkeypatch, write_process_agent(tmp_path))
    # A marker that is only whitespace is no marker.
    with pytest.raises(RuntimeError, match="requires ALK_SUBPROCESS_END_MARKER"):
        _start_bridge(monkeypatch, write_process_agent(tmp_path), ALK_SUBPROCESS_END_MARKER="  ")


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


def _stop(server, namespace):
    for session in list(namespace["_SESSIONS"].values()):
        session.close()
    server.shutdown()
    server.server_close()


def _turn_trace(body):
    return body["metadata"]["persistent_process"]


def test_a_slow_start_and_slow_lines_never_shift_replies_with_an_end_marker(
    tmp_path, monkeypatch
):
    # The banner prints after the first turn was written, and a reply's two lines are 0.5s apart.
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["paced"],
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
    )
    try:
        replies = []
        for text in ("one", "two", "three"):
            status, body = _post(server, "/invoke", _invoke("a", text))
            assert status == 200
            replies.append(body)
        own = [
            f"reply to {text!r}\nsecond line of reply to {text!r}"
            for text in ("one", "two", "three")
        ]
        # Every line up to the marker belongs to the turn that was waiting for it.
        assert replies[0]["content"] == "agent ready\n" + own[0]
        assert [body["content"] for body in replies[1:]] == own[1:]
        assert [_turn_trace(body)["reply_lines"] for body in replies] == [3, 2, 2]
        assert [_turn_trace(body)["process_started"] for body in replies] == [True, False, False]
        assert [_turn_trace(body)["stale_lines_dropped"] for body in replies] == [0, 0, 0]
        assert replies[0]["events"][0]["name"] == "persistent_process_turn"
    finally:
        _stop(server, namespace)


def test_a_slow_start_and_slow_frames_never_shift_replies_with_frames(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["pacedframes"],
        ALK_SUBPROCESS_FRAMES=json.dumps(FRAME_SPEC),
    )
    try:
        replies = []
        for text in ("one", "two", "three"):
            status, body = _post(server, "/invoke", _invoke("a", text))
            assert status == 200
            replies.append(body)
        # The banner is no frame, so it is in no reply; each turn ends on its own "done".
        assert [body["content"] for body in replies] == [
            f"reply to {text!r}, continued" for text in ("one", "two", "three")
        ]
        assert [_turn_trace(body)["stale_lines_dropped"] for body in replies] == [0, 0, 0]
    finally:
        _stop(server, namespace)


def test_lines_left_over_from_a_turn_are_dropped_and_counted(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["badframe"],
        ALK_SUBPROCESS_FRAMES=json.dumps(FRAME_SPEC),
    )
    try:
        status, body = _post(server, "/invoke", _invoke("a", "bad"))
        assert status == 500
        assert "text value must be a string" in body["error"]
        time.sleep(0.3)  # the rest of the failed reply arrives
        status, body = _post(server, "/invoke", _invoke("a", "hello"))
        assert status == 200
        assert body["content"] == "echo: hello"
        assert _turn_trace(body)["stale_lines_dropped"] == 2
        assert _turn_trace(body)["process_started"] is False
    finally:
        _stop(server, namespace)


def test_an_over_long_line_fails_one_turn_and_never_becomes_two_replies(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["overlong"],
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
    )
    try:
        status, body = _post(server, "/invoke", _invoke("a", "a long one"))
        assert status == 500
        assert f"exceeds {namespace['MAX_LINE_BYTES']} bytes" in body["error"]
        time.sleep(0.3)
        status, body = _post(server, "/invoke", _invoke("a", "short"))
        assert status == 200
        assert body["content"] == "echo: short"
        # The first turn's own reply and its end marker.
        assert _turn_trace(body)["stale_lines_dropped"] == 2
    finally:
        _stop(server, namespace)


def test_the_line_buffer_holds_the_process_back_when_full(tmp_path, monkeypatch):
    _server, namespace = _start_bridge(
        monkeypatch, write_process_agent(tmp_path), ALK_SUBPROCESS_END_MARKER=END_MARKER
    )
    _server.server_close()
    namespace["MAX_QUEUED_LINES"] = 2
    lines = namespace["_Lines"]()
    lines.put("one", 3)
    lines.put("two", 3)
    third = threading.Thread(target=lines.put, args=("three", 5), daemon=True)
    third.start()
    third.join(timeout=0.3)
    assert third.is_alive()  # waiting for room, not growing
    assert lines.get(timeout=1) == "one"
    third.join(timeout=2)
    assert not third.is_alive()
    assert lines.drain() == 2
    lines.close()
    assert lines.get(timeout=1) is namespace["_EOF"]


def test_a_turn_after_a_timeout_starts_a_fresh_process_and_says_so(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path) + ["slow"],
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
    )
    try:
        status, body = _post(server, "/invoke", _invoke("a", "too slow"), timeout_header="1")
        assert status == 500
        assert "TimeoutError" in body["error"]
        assert namespace["_SESSIONS"] == {}
        status, body = _post(server, "/invoke", _invoke("a", "hello"))
        assert status == 200
        assert body["content"].splitlines()[0] == "echo: hello"
        assert _turn_trace(body)["process_started"] is True
        assert _turn_trace(body)["restarted_after"] == "timeout"
        status, body = _post(server, "/invoke", _invoke("a", "again"))
        assert "restarted_after" not in _turn_trace(body)
    finally:
        _stop(server, namespace)


def test_eviction_skips_a_session_mid_turn_and_stops_outside_the_lock(tmp_path, monkeypatch):
    server, namespace = _start_bridge(
        monkeypatch,
        write_process_agent(tmp_path),
        ALK_SUBPROCESS_END_MARKER=END_MARKER,
        ALK_SUBPROCESS_MAX_SESSIONS="1",
    )
    closed_while_locked = []
    session_type = namespace["_Session"]
    original_close = session_type.close

    def close(self):
        closed_while_locked.append(namespace["_SESSIONS_LOCK"].locked())
        original_close(self)

    monkeypatch.setattr(session_type, "close", close)
    try:
        busy = namespace["_session"]("a")  # mid-turn
        other = namespace["_session"]("b")
        assert set(namespace["_SESSIONS"]) == {"a", "b"}  # "a" was not evicted
        namespace["_release"](busy)
        namespace["_release"](other)
        namespace["_release"](namespace["_session"]("c"))
        assert set(namespace["_SESSIONS"]) == {"c"}
        assert closed_while_locked == [False, False]
    finally:
        _stop(server, namespace)


FRAME_CASES = [
    # Deltas of two messages, grouped by message id.
    (
        {
            "completion": {"path": "data.type", "values": ["done"]},
            "text": [
                {
                    "mode": "delta",
                    "path": "data.text",
                    "message_id_path": "data.id",
                    "when": {"path": "data.type", "values": ["delta"]},
                }
            ],
        },
        [
            {"type": "delta", "id": "m1", "text": "Hello"},
            {"type": "delta", "id": "m1", "text": " there."},
            {"type": "delta", "id": "m2", "text": "Second message."},
            {"type": "done"},
        ],
    ),
    # A frame that matches two text rules.
    (
        {
            "completion": {"path": "data.type", "values": ["done"]},
            "text": [
                {"mode": "delta", "path": "data.text"},
                {"mode": "final", "path": "data.text"},
            ],
        },
        [{"type": "delta", "text": "x"}],
    ),
    # Text that is not a string.
    (FRAME_SPEC, [{"type": "delta", "text": 7}]),
    # A declared failure.
    (FRAME_SPEC, [{"type": "delta", "text": "a"}, {"type": "error", "message": "boom"}]),
    # Cumulative text, replaced on each frame.
    (
        {
            "completion": {"path": "data.done", "values": [True]},
            "text": [{"mode": "cumulative", "path": "data.so_far"}],
        },
        [{"so_far": "He"}, {"so_far": "Hello"}, {"done": True, "so_far": None}],
    ),
]


@pytest.mark.parametrize(("spec", "frames"), FRAME_CASES)
def test_bridge_frames_read_like_the_shared_sse_reducer(tmp_path, monkeypatch, spec, frames):
    _server, namespace = _start_bridge(
        monkeypatch, write_process_agent(tmp_path), ALK_SUBPROCESS_END_MARKER=END_MARKER
    )
    _server.server_close()

    def shared():
        reducer = SSEReducer(HTTPStreamSpec.model_validate(spec))
        try:
            for frame in frames:
                done = reducer.accept(
                    SSEFrame(event="message", data=frame, event_id=None), bytes_received=0
                )
                if done is not None:
                    return ("done", done.text)
        except SSEProtocolError as exc:
            return ("error", str(exc).removeprefix("SSE ").lower())
        return ("open", reducer.text)

    def bridge():
        reducer = namespace["_FrameReducer"](spec)
        try:
            for frame in frames:
                done = reducer.accept(frame)
                if done is not None:
                    return ("done", done)
        except namespace["FrameError"] as exc:
            return ("error", str(exc).removeprefix("frame ").lower())
        return ("open", reducer.text)

    expected = shared()
    actual = bridge()
    assert actual[0] == expected[0]
    if expected[0] == "error":
        # Same failure; only the noun naming the transport's unit ("SSE event") differs.
        assert expected[1].endswith(actual[1])
    else:
        assert actual == expected
