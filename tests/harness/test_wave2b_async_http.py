from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.chat_readiness import probe_chat_ingress
from fi.alk.harness.contract import RuntimeInterface
from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper, HTTPCallFailure


def _sse_frame(payload: dict, *, event: str | None = None, event_id: str | None = None) -> bytes:
    lines: list[str] = []
    if event:
        lines.append(f"event: {event}")
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append("data: " + json.dumps(payload, separators=(",", ":")))
    return ("\n".join(lines) + "\n\n").encode("utf-8")


@contextmanager
def async_agent_server():
    state: dict = {
        "posts": [],
        "gets": [],
        "get_headers": [],
        "poll_counts": {},
        "hold_after_complete": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def _send_json(
            self,
            status: int,
            body: dict | list | str,
            *,
            headers: dict[str, str] | None = None,
        ) -> None:
            raw = (
                body.encode("utf-8")
                if isinstance(body, str)
                else json.dumps(body).encode("utf-8")
            )
            self.send_response(status)
            if not any(name.lower() == "content-type" for name in (headers or {})):
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for header_name, header_value in (headers or {}).items():
                self.send_header(header_name, header_value)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            state["posts"].append((self.path, payload, dict(self.headers)))

            if urlsplit(self.path).path == "/api/trips":
                prompt = payload.get("prompt")
                trip_launches: dict[str, tuple[dict, dict[str, str]]] = state.get(
                    "trip_launches", {}
                )
                if prompt in trip_launches:
                    resp_body, resp_headers = trip_launches[prompt]
                    self._send_json(202, resp_body, headers=resp_headers)
                    return
                self._send_json(404, {"error": "TRIP_NOT_FOUND"})
                return

            if self.path == "/api/runs":
                prompt = payload.get("prompt")
                if not isinstance(prompt, str):
                    self._send_json(
                        422,
                        {
                            "detail": [
                                {
                                    "type": "string_type",
                                    "loc": ["body", "prompt"],
                                    "msg": "Input should be a valid string",
                                    "input": prompt,
                                }
                            ]
                        },
                    )
                    return

                if prompt == "complete_sse":
                    self._send_json(
                        202,
                        {
                            "runId": "r1",
                            "status": "running",
                            "eventStreamUrl": "/api/runs/r1/events",
                            "replayUrl": "/api/runs/r1/replay",
                            "detail": {"run": {"id": "r1", "status": "running"}},
                        },
                    )
                    return

                if prompt == "complete_200_sse":
                    self._send_json(
                        200,
                        {
                            "runId": "r1_200",
                            "status": "running",
                            "eventStreamUrl": "/api/runs/r1/events",
                            "detail": {"run": {"id": "r1_200", "status": "running"}},
                        },
                    )
                    return

                if prompt == "fallback_detail":
                    self._send_json(
                        202,
                        {
                            "runId": "r_fallback",
                            "status": "running",
                            "eventStreamUrl": "/api/runs/r_fallback/events",
                        },
                    )
                    return

                if prompt == "fail_sse":
                    self._send_json(
                        202,
                        {
                            "runId": "r_fail",
                            "status": "running",
                            "eventStreamUrl": "/api/runs/r_fail/events",
                        },
                    )
                    return

                if prompt == "cancel_sse":
                    self._send_json(
                        202,
                        {
                            "runId": "r_cancel",
                            "status": "running",
                            "eventStreamUrl": "/api/runs/r_cancel/events",
                        },
                    )
                    return

                if prompt == "ssrf_host":
                    self._send_json(
                        202,
                        {
                            "runId": "r_ssrf",
                            "status": "running",
                            "eventStreamUrl": "http://evil.example/events",
                        },
                    )
                    return

                if prompt == "ssrf_port":
                    self._send_json(
                        202,
                        {
                            "runId": "r_ssrf_port",
                            "status": "running",
                            "eventStreamUrl": "http://127.0.0.1:9/events",
                        },
                    )
                    return

                if prompt == "ssrf_scheme":
                    self._send_json(
                        202,
                        {
                            "runId": "r_ssrf_scheme",
                            "status": "running",
                            "eventStreamUrl": f"https://127.0.0.1:{self.server.server_port}/api/runs/r1/events",
                        },
                    )
                    return

                if prompt == "poll_explicit":
                    self._send_json(
                        202,
                        {
                            "runId": "r_poll",
                            "status": "queued",
                            "poll_url": "/api/runs/r_poll/status",
                        },
                    )
                    return

                if prompt == "poll_derived":
                    self._send_json(
                        202,
                        {
                            "runId": "r_poll_derived",
                            "status": "running",
                        },
                    )
                    return

                if prompt == "poll_fail":
                    self._send_json(
                        202,
                        {
                            "runId": "r_poll_fail",
                            "status": "running",
                            "status_url": "/api/runs/r_poll_fail/status",
                        },
                    )
                    return

                self._send_json(200, {"output": f"echo:{prompt}"})
                return

            self._send_json(404, {"error": "not found"})

        def do_GET(self):
            state["gets"].append(self.path)
            state["get_headers"].append(
                {k.lower(): v for k, v in self.headers.items()}
            )

            if self.path == "/api/runs/r1/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                frames = [
                    _sse_frame({"sequence": 0, "type": "run_started", "runId": "r1"}),
                    _sse_frame(
                        {
                            "sequence": 1,
                            "type": "tool_call",
                            "status": "completed",
                            "message": "Clicked submit button",
                        }
                    ),
                    _sse_frame(
                        {
                            "sequence": 2,
                            "type": "run_completed",
                            "payload": {"finalOutput": "Order #42 booked successfully."},
                        }
                    ),
                ]
                try:
                    for frame in frames:
                        self.wfile.write(frame)
                        self.wfile.flush()
                    # Hold briefly until client closes upon seeing terminal event.
                    state["hold_after_complete"].wait(timeout=1.5)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            if self.path == "/api/runs/r_fallback/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for frame in (
                    _sse_frame({"sequence": 0, "type": "step"}),
                    _sse_frame({"sequence": 1, "type": "run_completed"}),
                ):
                    self.wfile.write(frame)
                    self.wfile.flush()
                return

            if self.path == "/api/runs/r_fallback":
                self._send_json(
                    200,
                    {
                        "detail": {
                            "run": {
                                "id": "r_fallback",
                                "status": "completed",
                                "finalOutput": "Summary from fallback detail endpoint.",
                            }
                        }
                    },
                )
                return

            if self.path == "/api/runs/r_fail/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for frame in (
                    _sse_frame({"sequence": 0, "type": "step", "message": "Navigating"}),
                    _sse_frame(
                        {
                            "sequence": 1,
                            "type": "run_failed",
                            "error": "Browser navigation failed: target crashed",
                        }
                    ),
                ):
                    self.wfile.write(frame)
                    self.wfile.flush()
                return

            if self.path == "/api/runs/r_cancel/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(_sse_frame({"sequence": 0, "type": "run_cancelled"}))
                self.wfile.flush()
                return

            if self.path in {"/api/runs/r_poll/status", "/api/runs/r_poll_derived"}:
                count = state["poll_counts"].get(self.path, 0) + 1
                state["poll_counts"][self.path] = count
                if count == 1:
                    self._send_json(200, {"runId": "r_poll", "status": "running"})
                else:
                    self._send_json(
                        200,
                        {
                            "runId": "r_poll",
                            "status": "completed",
                            "summary": f"Completed after {count} polls.",
                        },
                    )
                return

            if self.path == "/api/runs/r_poll_fail/status":
                self._send_json(
                    200,
                    {
                        "runId": "r_poll_fail",
                        "status": "failed",
                        "error": "Worker timed out during task",
                    },
                )
                return

            if self.path == "/api/trips/t1/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for frame in (
                    _sse_frame({"sequence": 0, "type": "step"}),
                    _sse_frame({"sequence": 1, "type": "run_completed"}),
                ):
                    self.wfile.write(frame)
                    self.wfile.flush()
                return

            trip_get_delays: dict[str, float] = state.get("trip_get_delays", {})
            if self.path in trip_get_delays:
                state["hold_after_complete"].wait(timeout=trip_get_delays[self.path])

            trip_gets: dict[str, list[tuple]] = state.get("trip_gets", {})
            if self.path in trip_gets:
                script = trip_gets[self.path]
                idx = state["poll_counts"].get(self.path, 0)
                state["poll_counts"][self.path] = idx + 1
                entry = script[min(idx, len(script) - 1)]
                status, body = entry[0], entry[1]
                entry_headers = entry[2] if len(entry) > 2 else None
                self._send_json(status, body, headers=entry_headers)
                return

            if urlsplit(self.path).path.startswith("/api/trips"):
                self._send_json(
                    404,
                    {"detail": {"code": "TRIP_NOT_FOUND", "message": "trip not found"}},
                )
                return

            self._send_json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        state["hold_after_complete"].set()
        server.shutdown()
        server.server_close()
        thread.join()


def _input(text: str, *, include_new_message: bool = True) -> AgentInput:
    message = {"role": "user", "content": text}
    return AgentInput(
        thread_id="thread-wave2b",
        execution_id="exec-wave2b",
        messages=[message],
        new_message=message if include_new_message else {},
    )


def test_async_202_sse_streams_to_run_completed_and_returns_final_output():
    with async_agent_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="detail.run.status",
            headers={"X-Custom-Auth": "custom-token-123"},
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("complete_sse")))

        assert response.content == "Order #42 booked successfully."
        trace = response.metadata["external_agent"]
        assert trace["success"] is True
        assert trace["status_code"] == 202
        assert state["gets"] == ["/api/runs/r1/events"]
        stream_headers = state["get_headers"][0]
        assert stream_headers.get("x-custom-auth") == "custom-token-123"
        assert "content-type" not in stream_headers
        assert "content-length" not in stream_headers
        assert not state["hold_after_complete"].is_set()


def test_async_200_with_stream_url_and_running_status_follows_sse():
    with async_agent_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="detail.run.status",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("complete_200_sse")))

        assert response.content == "Order #42 booked successfully."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/runs/r1/events"]


def test_async_202_sse_without_event_text_fetches_same_origin_run_detail():
    with async_agent_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("fallback_detail")))

        assert response.content == "Summary from fallback detail endpoint."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/runs/r_fallback/events", "/api/runs/r_fallback"]


def test_async_202_sse_run_failed_records_application_failure_for_http_call_failure():
    with async_agent_server() as (base_url, _state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("fail_sse")))
        trace = response.metadata["external_agent"]

        assert response.content == ""
        assert trace["success"] is False
        assert trace["failure_stage"] == "application"
        assert "Browser navigation failed: target crashed" in trace["error"]

        # Chat runner converts non-success traces to HTTPCallFailure with trace["error"].
        with pytest.raises(HTTPCallFailure, match="Browser navigation failed: target crashed"):
            if not trace["success"]:
                raise HTTPCallFailure(trace)


def test_async_202_sse_run_cancelled_fails_cleanly():
    with async_agent_server() as (base_url, _state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("cancel_sse")))
        trace = response.metadata["external_agent"]

        assert response.content == ""
        assert trace["success"] is False
        assert trace["failure_stage"] == "application"
        assert "Async run was cancelled" in trace["error"]


@pytest.mark.parametrize("prompt", ["ssrf_host", "ssrf_port", "ssrf_scheme"])
def test_async_202_cross_origin_stream_url_blocked_by_ssrf_guard(prompt):
    with async_agent_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input(prompt)))
        trace = response.metadata["external_agent"]

        assert response.content == ""
        assert trace["success"] is False
        assert trace["failure_stage"] == "transport"
        assert "Async event stream URL must match target origin" in trace["error"]
        assert state["gets"] == []


@pytest.mark.parametrize("prompt,expected_path", [
    ("poll_explicit", "/api/runs/r_poll/status"),
    ("poll_derived", "/api/runs/r_poll_derived"),
])
def test_async_202_polls_until_completed(prompt, expected_path):
    with async_agent_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input(prompt)))

        assert response.content == "Completed after 2 polls."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == [expected_path, expected_path]


def test_async_202_poll_failed_reports_application_failure():
    with async_agent_server() as (base_url, _state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("poll_fail")))
        trace = response.metadata["external_agent"]

        assert response.content == ""
        assert trace["success"] is False
        assert trace["failure_stage"] == "application"
        assert "Worker timed out during task" in trace["error"]


def test_user_message_placeholder_renders_plain_string():
    with async_agent_server() as (base_url, state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{user_message}}"},
            response_path="output",
            secret_values={},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("hello plain string")))
        assert response.content == "echo:hello plain string"
        sent_payload = state["posts"][0][1]
        assert isinstance(sent_payload["prompt"], str)
        assert sent_payload["prompt"] == "hello plain string"

        # Also works when new_message is empty and only messages history has the user turn.
        response2 = asyncio.run(
            wrapper.call(_input("from history", include_new_message=False))
        )
        assert response2.content == "echo:from history"
        assert state["posts"][1][1]["prompt"] == "from history"


def test_422_string_validation_error_surfaces_detail_and_placeholder_hint(tmp_path):
    with async_agent_server() as (base_url, _state):
        wrapper = HTTPAgentWrapper(
            endpoint=f"{base_url}/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{messages}}"},
            response_path="output",
            secret_values={"api_key": "secret-xyz"},
            timeout=5.0,
        )
        response = asyncio.run(wrapper.call(_input("Book flight")))
        trace = response.metadata["external_agent"]

        assert trace["success"] is False
        assert trace["status_code"] == 422
        assert trace["failure_stage"] == "http"
        assert "HTTP target returned status 422:" in trace["error"]
        assert "body.prompt" in trace["error"]
        assert "Input should be a valid string" in trace["error"]
        assert "{{new_message_content}}" in trace["error"]
        assert "{{user_message}}" in trace["error"]
        assert "{{messages}}" in trace["error"]

        # Verify probe_chat_ingress surfaces the 422 detail + hint cleanly under configuration_invalid.
        interface = RuntimeInterface(
            kind="http",
            port=8080,
            path="/api/runs",
            protocol="json_template",
            request_template={"prompt": "{{messages}}"},
            response_path="output",
        )
        with pytest.raises(RuntimeValidationError) as exc_info:
            asyncio.run(
                probe_chat_ingress(
                    interface=interface,
                    endpoint=base_url,
                    document={"scenario_key": "s1", "persona": {"initial_message": "Book flight"}},
                    authoring=tmp_path,
                    candidate_hash="cand",
                    bundle_digest="dig",
                    secret_values={},
                    redaction_values={},
                    timeout=5.0,
                )
            )
        diag = exc_info.value.diagnostics[0]
        assert diag.code == "chat_ingress_configuration_invalid"
        assert "HTTP target returned status 422:" in diag.redacted_message
        assert "Input should be a valid string" in diag.redacted_message
        assert "{{new_message_content}}" in diag.redacted_message


def _trips_wrapper(
    base_url: str, path: str = "/api/trips", *, timeout: float = 5.0
) -> HTTPAgentWrapper:
    return HTTPAgentWrapper(
        endpoint=f"{base_url}{path}",
        protocol="json_template",
        request_template={"prompt": "{{new_message_content}}"},
        response_path="output",
        secret_values={},
        timeout=timeout,
    )


@pytest.mark.parametrize(
    "launch_body",
    [
        {"id": "t1", "run_id": "r1", "status": "queued"},
        {"run_id": "r1", "trip_id": "t1", "status": "queued"},
    ],
)
def test_trips_202_falls_back_from_run_id_to_id_on_404(launch_body):
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {"go": (launch_body, {})}
        state["trip_gets"] = {
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "queued"}),
                (200, {"id": "t1", "status": "completed", "summary": "Trip t1 planned."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Trip t1 planned."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/r1", "/api/trips/t1", "/api/trips/t1"]


@pytest.mark.parametrize("error_status", [401, 403, 500])
def test_trips_202_no_fallback_on_non_404(error_status):
    with async_agent_server() as (base_url, state):
        run_id = f"r_{error_status}"
        state["trip_launches"] = {
            "go": ({"id": "t1", "run_id": run_id, "status": "queued"}, {})
        }
        state["trip_gets"] = {
            f"/api/trips/{run_id}": [(error_status, {"error": f"status_{error_status}"})],
            "/api/trips/t1": [(200, {"id": "t1", "status": "completed", "summary": "ok"})],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["failure_stage"] == "http"
        assert trace["status_code"] == error_status
        assert state["gets"] == [f"/api/trips/{run_id}"]


def test_trips_202_mid_poll_404_does_not_fall_back():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({"id": "t1", "run_id": "r1", "status": "queued"}, {})
        }
        state["trip_gets"] = {
            "/api/trips/r1": [
                (200, {"run_id": "r1", "status": "queued"}),
                (404, {"error": "RUN_DELETED"}),
            ],
            "/api/trips/t1": [(200, {"id": "t1", "status": "completed", "summary": "ok"})],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["failure_stage"] == "http"
        assert trace["status_code"] == 404
        assert state["gets"] == ["/api/trips/r1", "/api/trips/r1"]


def test_trips_202_explicit_status_url_has_no_fallback():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {
                    "id": "t1",
                    "run_id": "r1",
                    "status": "queued",
                    "status_url": "/api/trips/missing/status",
                },
                {},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1": [(200, {"id": "t1", "status": "completed", "summary": "ok"})],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["failure_stage"] == "http"
        assert trace["status_code"] == 404
        assert state["gets"] == ["/api/trips/missing/status"]


@pytest.mark.parametrize(
    "location",
    ["/api/trips/t1/status", "/api/trips?job_id=t1"],
)
def test_trips_202_same_origin_location_is_polled_first(location):
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"id": "missing_t", "run_id": "missing_r", "status": "queued"},
                {"Location": location},
            )
        }
        state["trip_gets"] = {
            location: [
                (200, {"id": "t1", "status": "queued"}),
                (200, {"id": "t1", "status": "completed", "summary": "Trip via Location."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Trip via Location."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == [location, location]


@pytest.mark.parametrize(
    "bad_location_factory,expected_reason",
    [
        (lambda _base: "http://127.0.0.1:9/api/trips/t1", "invalid_or_cross_origin"),
        (lambda _base: "http://evil.example/api/trips/t1", "invalid_or_cross_origin"),
        (lambda _base: "http://[", "invalid_or_cross_origin"),
        (lambda _base: "/api/trips", "self_referential"),
        (lambda _base: "/api/trips/", "self_referential"),
        (
            lambda base: base.replace("http://", "https://", 1) + "/api/trips/t1",
            "invalid_or_cross_origin",
        ),
        (
            lambda base: base.replace("http://", "http://user:pass@", 1) + "/api/trips/t1",
            "userinfo",
        ),
    ],
)
def test_trips_202_unusable_location_is_ignored(bad_location_factory, expected_reason):
    with async_agent_server() as (base_url, state):
        bad_location = bad_location_factory(base_url)
        state["trip_launches"] = {
            "go": (
                {"id": "t1", "run_id": "r1", "status": "queued"},
                {"Location": bad_location},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "queued"}),
                (200, {"id": "t1", "status": "completed", "summary": "Trip t1 planned."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Trip t1 planned."
        trace = response.metadata["external_agent"]
        assert trace["success"] is True
        assert trace["async_location_rejected"] == expected_reason
        assert state["gets"] == ["/api/trips/r1", "/api/trips/t1", "/api/trips/t1"]


def test_trips_202_location_404_falls_back_to_derived_ids():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"id": "t1", "run_id": "r1", "status": "queued"},
                {"Location": "/api/trips/missing-location"},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "queued"}),
                (200, {"id": "t1", "status": "completed", "summary": "Fallback after Location 404."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Fallback after Location 404."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == [
            "/api/trips/missing-location",
            "/api/trips/r1",
            "/api/trips/t1",
            "/api/trips/t1",
        ]


def test_trips_202_location_html_page_falls_back_to_derived_ids():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"id": "t1", "run_id": "r1", "status": "queued"},
                {"Location": "/trips/t1"},
            )
        }
        state["trip_gets"] = {
            "/trips/t1": [
                (200, "<html><body>Trip t1 UI</body></html>", {"Content-Type": "text/html"}),
            ],
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "completed", "summary": "Trip JSON answer."}),
            ],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Trip JSON answer."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/trips/t1", "/api/trips/r1", "/api/trips/t1"]


@pytest.mark.parametrize(
    "location_response",
    [
        (403, {"error": "FORBIDDEN"}),
        (500, {"error": "SERVER_ERROR"}),
        (200, {}),
    ],
)
def test_trips_202_location_error_or_empty_body_falls_back_to_derived_ids(location_response):
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"id": "t1", "run_id": "r1", "status": "queued"},
                {"Location": "/api/trips/t1/status"},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1/status": [location_response],
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "completed", "summary": "Recovered via derived id."}),
            ],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Recovered via derived id."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/t1/status", "/api/trips/r1", "/api/trips/t1"]


def test_trips_202_poll_returning_202_empty_body_continues_polling():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({}, {"Location": "/api/trips/t1/status"}),
        }
        state["trip_gets"] = {
            "/api/trips/t1/status": [
                (202, {}),
                (200, {"status": "completed", "summary": "Finished after 202 poll."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Finished after 202 poll."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/t1/status", "/api/trips/t1/status"]


def test_trips_202_poll_returning_202_with_output_completes_immediately():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({"status_url": "/api/trips/t1/status", "status": "queued"}, {}),
        }
        state["trip_gets"] = {
            "/api/trips/t1/status": [
                (202, {"output": "Completed inside 202 body."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url, timeout=1.0).call(_input("go")))
        assert response.content == "Completed inside 202 body."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/t1/status"]


def test_trips_202_heuristic_singular_id_404_preserves_launch_output():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"trip_id": "c1", "status": "accepted", "output": "ok"},
                {},
            ),
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "ok"
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/c1"]


def test_trips_202_non_async_launch_check_does_not_mutate_trace():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"output": "Immediate 202 answer."},
                {"Location": "http://evil.example/not-polled"},
            ),
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Immediate 202 answer."
        trace = response.metadata["external_agent"]
        assert trace["success"] is True
        assert "async_location_rejected" not in trace
        assert state["gets"] == []


def test_trips_202_location_mid_poll_404_does_not_fall_back():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"id": "t1", "run_id": "r1", "status": "queued"},
                {"Location": "/api/trips/t1/status"},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1/status": [
                (200, {"id": "t1", "status": "queued"}),
                (404, {"error": "JOB_EVICTED"}),
            ],
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "completed", "summary": "should not reach"}),
            ],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["failure_stage"] == "http"
        assert trace["status_code"] == 404
        assert "JOB_EVICTED" in trace["error"]
        assert state["gets"] == ["/api/trips/t1/status", "/api/trips/t1/status"]


def test_trips_202_location_only_empty_body():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({}, {"Location": "/api/trips/t1/status"}),
        }
        state["trip_gets"] = {
            "/api/trips/t1/status": [
                (200, {"status": "completed", "summary": "Trip via location-only 202."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Trip via location-only 202."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/t1/status"]


def test_trips_202_location_only_returning_html_fails_cleanly():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({}, {"Location": "/trips/signin"}),
        }
        state["trip_gets"] = {
            "/trips/signin": [
                (200, "<html>Sign in</html>", {"Content-Type": "text/html"}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert response.content == ""
        assert trace["success"] is False
        assert trace["failure_stage"] == "http"
        assert "non-JSON" in trace["error"]
        assert state["gets"] == ["/trips/signin"]


def test_trips_202_with_output_and_location_returns_launch_text_without_polling():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({"output": "hello"}, {"Location": "/api/trips/c1"}),
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "hello"
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == []


def test_trips_202_replay_url_fallback_when_derived_404():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {
                    "trip_id": "t_missing",
                    "status": "queued",
                    "replayUrl": "/api/trips/replay/t1",
                },
                {},
            ),
            "cross_replay": (
                {
                    "trip_id": "t_ok",
                    "status": "queued",
                    "replayUrl": "http://evil.example/replay/t1",
                },
                {},
            ),
        }
        state["trip_gets"] = {
            "/api/trips/replay/t1": [
                (200, {"status": "completed", "summary": "Trip via replay fallback."}),
            ],
            "/api/trips/t_ok": [
                (200, {"status": "completed", "summary": "Trip via derived id."}),
            ],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Trip via replay fallback."
        assert state["gets"] == ["/api/trips/t_missing", "/api/trips/replay/t1"]

        state["gets"].clear()
        response2 = asyncio.run(_trips_wrapper(base_url).call(_input("cross_replay")))
        assert response2.content == "Trip via derived id."
        assert state["gets"] == ["/api/trips/t_ok"]


@pytest.mark.parametrize(
    "url_key,bad_url_factory",
    [
        ("status_url", lambda _base: "http://evil.example/status"),
        ("poll_url", lambda _base: "http://evil.example/status"),
        ("status_url", lambda _base: "http://["),
        (
            "status_url",
            lambda base: base.replace("http://", "http://user:pass@", 1) + "/api/trips/t1",
        ),
    ],
)
def test_trips_202_cross_origin_explicit_poll_url_fails_hard(url_key, bad_url_factory):
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {
                    "id": "t1",
                    "run_id": "r1",
                    "status": "queued",
                    url_key: bad_url_factory(base_url),
                },
                {},
            )
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["failure_stage"] == "transport"
        assert "Async poll URL must match target origin" in trace["error"]
        assert state["gets"] == []


def test_trips_202_sse_detail_fallback_tries_each_id():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {
                    "id": "t1",
                    "run_id": "r1",
                    "status": "running",
                    "eventStreamUrl": "/api/trips/t1/events",
                },
                {},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "completed", "summary": "Detail from t1."}),
            ]
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Detail from t1."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == ["/api/trips/t1/events", "/api/trips/r1", "/api/trips/t1"]


def test_trips_202_sse_detail_skips_empty_location_and_tries_derived_ids():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {
                    "id": "t1",
                    "run_id": "r1",
                    "status": "running",
                    "eventStreamUrl": "/api/trips/t1/events",
                },
                {"Location": "/api/trips/t1/empty"},
            )
        }
        state["trip_gets"] = {
            "/api/trips/t1/empty": [(200, {})],
            "/api/trips/t1": [
                (200, {"id": "t1", "status": "completed", "summary": "Detail from t1."}),
            ],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        assert response.content == "Detail from t1."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == [
            "/api/trips/t1/events",
            "/api/trips/t1/empty",
            "/api/trips/r1",
            "/api/trips/t1",
        ]


def test_trips_202_dedupes_ids_and_ignores_non_scalar():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "dup": ({"id": "t1", "run_id": "t1", "status": "queued"}, {}),
            "nonscalar": (
                {"run_id": True, "id": {"x": 1}, "trip_id": 7, "status": "queued"},
                {},
            ),
        }
        state["trip_gets"] = {
            "/api/trips/7": [
                (200, {"trip_id": 7, "status": "completed", "summary": "Trip 7 done."}),
            ]
        }
        resp_dup = asyncio.run(_trips_wrapper(base_url).call(_input("dup")))
        assert resp_dup.metadata["external_agent"]["success"] is False
        assert resp_dup.metadata["external_agent"]["status_code"] == 404
        assert state["gets"] == ["/api/trips/t1"]

        state["gets"].clear()
        resp_scalar = asyncio.run(_trips_wrapper(base_url).call(_input("nonscalar")))
        assert resp_scalar.content == "Trip 7 done."
        assert state["gets"] == ["/api/trips/7"]


def test_trips_202_query_endpoint_preserves_query():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": ({"id": "t1", "run_id": "r1", "status": "queued"}, {})
        }
        state["trip_gets"] = {
            "/api/trips/t1?v=1": [
                (200, {"id": "t1", "status": "queued"}),
                (200, {"id": "t1", "status": "completed", "summary": "Trip t1 v1."}),
            ]
        }
        response = asyncio.run(
            _trips_wrapper(base_url, path="/api/trips?v=1").call(_input("go"))
        )
        assert response.content == "Trip t1 v1."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == [
            "/api/trips/r1?v=1",
            "/api/trips/t1?v=1",
            "/api/trips/t1?v=1",
        ]


def test_trips_202_all_derived_ids_404_exhausts_candidates_and_surfaces_last_error():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"run_id": "r1", "trip_id": "t1", "id": "i1", "status": "queued"},
                {},
            )
        }
        state["trip_gets"] = {
            "/api/trips/r1": [(404, {"error": "RUN_NOT_FOUND"})],
            "/api/trips/t1": [(404, {"error": "TRIP_ID_NOT_FOUND"})],
            "/api/trips/i1": [(404, {"error": "FINAL_ID_NOT_FOUND"})],
        }
        response = asyncio.run(_trips_wrapper(base_url).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["failure_stage"] == "http"
        assert trace["status_code"] == 404
        assert "FINAL_ID_NOT_FOUND" in trace["error"]
        assert trace["async_poll_attempted_paths"] == [
            "/api/trips/r1",
            "/api/trips/t1",
            "/api/trips/i1",
        ]
        assert state["gets"] == ["/api/trips/r1", "/api/trips/t1", "/api/trips/i1"]


def test_trips_202_fallback_respects_shared_deadline():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"run_id": "r1", "trip_id": "t1", "id": "i1", "status": "queued"},
                {},
            )
        }
        state["trip_get_delays"] = {
            "/api/trips/r1": 0.15,
            "/api/trips/t1": 0.5,
        }
        state["trip_gets"] = {
            "/api/trips/r1": [(404, {"error": "RUN_NOT_FOUND"})],
            "/api/trips/t1": [(200, {"status": "completed", "summary": "too slow"})],
            "/api/trips/i1": [(200, {"status": "completed", "summary": "unreachable"})],
        }
        response = asyncio.run(_trips_wrapper(base_url, timeout=0.3).call(_input("go")))
        trace = response.metadata["external_agent"]
        assert trace["success"] is False
        assert trace["timeout_error"] is True
        assert "/api/trips/r1" in state["gets"]
        assert "/api/trips/i1" not in state["gets"]


def test_trips_202_encodes_traversal_and_special_chars_in_resource_ids():
    with async_agent_server() as (base_url, state):
        state["trip_launches"] = {
            "go": (
                {"run_id": "../admin", "id": "a/b.c", "status": "queued"},
                {},
            )
        }
        state["trip_gets"] = {
            "/api/admin": [
                (200, {"status": "completed", "summary": "traversal should not happen"}),
            ],
            "/api/trips/a%2Fb%2Ec?x=1": [
                (200, {"status": "completed", "summary": "Encoded resource id ok."}),
            ],
        }
        response = asyncio.run(
            _trips_wrapper(base_url, path="/api/trips?x=1#frag").call(_input("go"))
        )
        assert response.content == "Encoded resource id ok."
        assert response.metadata["external_agent"]["success"] is True
        assert state["gets"] == [
            "/api/trips/%2E%2E%2Fadmin?x=1",
            "/api/trips/a%2Fb%2Ec?x=1",
        ]
