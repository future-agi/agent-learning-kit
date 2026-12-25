"""The relay that carries the agent's model calls to an outside trainer (RL path B), against an in-process stub
trainer: what the trainer receives, what the agent gets back, and what the relay counts."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from types import SimpleNamespace

import pytest

from fi.alk.harness import privilege
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.policy_relay import (
    ATTEMPT_HEADER,
    CALL_SEQ_HEADER,
    EPISODE_HEADER,
    PolicyRelay,
)
from fi.alk.harness.privilege import IsolationMode

TRAINER_KEY = "sk-trainer-secret-91c2"


class _Trainer:
    """An OpenAI-compatible trainer that records each request. A streamed answer sends its first event, then
    waits until the test has read it before sending the rest."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.release = threading.Event()
        trainer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                trainer.seen.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": body,
                    }
                )
                if json.loads(body).get("stream"):
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    for index, event in enumerate(
                        (
                            b'data: {"n": 1}\n\n',
                            b'data: {"n": 2}\n\n',
                            b"data: [DONE]\n\n",
                        )
                    ):
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
                        self.wfile.flush()
                        if index == 0:
                            trainer.release.wait(5)
                    self.wfile.write(b"0\r\n\r\n")
                    return
                content = json.dumps(
                    {"id": "chatcmpl-1", "choices": [{"message": {"content": "hi"}}]}
                ).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/trainer/v1"


@pytest.fixture
def trainer():
    stub = _Trainer()
    yield stub
    stub.server.shutdown()


@pytest.fixture
def call_file(tmp_path: Path) -> Path:
    path = tmp_path / "worlds" / "w0" / "simulation_call_execution_id"
    path.parent.mkdir(parents=True)
    path.write_text("call-execution-1")
    return path


@pytest.fixture
def relay(trainer, call_file):
    one = PolicyRelay(trainer.url, TRAINER_KEY, call_file, timeout=5)
    yield one
    one.close()


def _post(
    relay: PolicyRelay,
    body: dict,
    *,
    token: str | None = None,
    path: str = "/v1/chat/completions",
):
    """A call the way the agent's OpenAI client makes it, from the environment it was given."""
    environment = relay.environment()
    base = environment["OPENAI_BASE_URL"]
    port = int(base.split(":")[2].split("/")[0])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request(
        "POST",
        path,
        body=json.dumps(body),
        headers={
            "Authorization": f"Bearer {token or environment['OPENAI_API_KEY']}",
            "Content-Type": "application/json",
            EPISODE_HEADER: "forged-by-the-agent",
            ATTEMPT_HEADER: "99",
            CALL_SEQ_HEADER: "99",
        },
    )
    return connection, connection.getresponse()


def test_a_call_reaches_the_trainer_labelled_with_the_episode_and_carrying_the_trainers_key(
    relay, trainer
) -> None:
    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello"}]}

    connection, answer = _post(relay, body)

    assert answer.status == 200
    assert json.loads(answer.read())["choices"][0]["message"]["content"] == "hi"
    connection.close()
    [seen] = trainer.seen
    assert seen["path"] == "/trainer/v1/chat/completions"
    assert json.loads(seen["body"]) == body
    assert seen["headers"]["Authorization"] == f"Bearer {TRAINER_KEY}"
    # The scheduler's label, never one the agent set.
    assert seen["headers"][EPISODE_HEADER] == "call-execution-1"
    assert seen["headers"][ATTEMPT_HEADER] == "1"
    assert seen["headers"][CALL_SEQ_HEADER] == "1"
    assert relay.calls("call-execution-1") == 1


def test_the_agent_holds_a_local_token_and_never_the_trainers_key(relay) -> None:
    environment = relay.environment()

    assert TRAINER_KEY not in json.dumps(environment)
    assert environment["OPENAI_BASE_URL"] == environment["OPENAI_API_BASE"] == relay.url
    assert environment["OPENAI_BASE_URL"].startswith("http://127.0.0.1:")


def test_a_call_without_the_local_token_is_refused_and_not_counted(
    relay, trainer
) -> None:
    connection, answer = _post(relay, {"messages": []}, token="sk-guess")

    assert answer.status == 401
    connection.close()
    assert trainer.seen == []
    assert relay.calls("call-execution-1") == 0


def test_a_streamed_answer_is_passed_through_as_it_arrives(relay, trainer) -> None:
    connection, answer = _post(relay, {"stream": True, "messages": []})

    assert answer.status == 200
    assert answer.getheader("content-type") == "text/event-stream"
    # The first event arrives while the trainer still holds the rest back.
    first = answer.read1(65536)
    assert first == b'data: {"n": 1}\n\n'
    trainer.release.set()
    rest = answer.read()
    connection.close()
    assert first + rest == b'data: {"n": 1}\n\ndata: {"n": 2}\n\ndata: [DONE]\n\n'


def test_the_label_follows_the_scenario_the_scheduler_runs_and_calls_are_counted_per_episode(
    relay, trainer, call_file
) -> None:
    for _ in range(2):
        connection, answer = _post(relay, {"messages": []})
        answer.read()
        connection.close()
    call_file.write_text("call-execution-1\n2")
    connection, answer = _post(relay, {"messages": []})
    answer.read()
    connection.close()
    call_file.write_text("call-execution-2\n1")
    connection, answer = _post(relay, {"messages": []})
    answer.read()
    connection.close()

    assert [
        (
            one["headers"][EPISODE_HEADER],
            one["headers"][ATTEMPT_HEADER],
            one["headers"][CALL_SEQ_HEADER],
        )
        for one in trainer.seen
    ] == [
        ("call-execution-1", "1", "1"),
        ("call-execution-1", "1", "2"),
        ("call-execution-1", "2", "1"),
        ("call-execution-2", "1", "1"),
    ]
    assert relay.calls("call-execution-1", attempt=1) == 2
    assert relay.calls("call-execution-1", attempt=2) == 1
    assert (
        relay.calls("call-execution-1"),
        relay.calls("call-execution-2"),
        relay.calls("other"),
    ) == (3, 1, 0)


def test_a_call_while_no_episode_runs_is_refused_never_forwarded_unlabelled(
    relay, trainer, call_file
) -> None:
    call_file.unlink()

    connection, answer = _post(relay, {"messages": []})

    assert answer.status == 409
    assert json.loads(answer.read())["error"]["code"] == "no_episode"
    connection.close()
    assert trainer.seen == []


def test_an_unreachable_trainer_is_a_502_and_the_key_is_not_in_it(call_file) -> None:
    gone = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = gone.server_address[1]
    gone.server_close()
    relay = PolicyRelay(
        f"http://127.0.0.1:{port}/v1", TRAINER_KEY, call_file, timeout=2
    )
    try:
        connection, answer = _post(relay, {"messages": []})
        content = answer.read()
        connection.close()
    finally:
        relay.close()

    assert answer.status == 502
    assert json.loads(content)["error"]["code"] == "policy_unreachable"
    assert TRAINER_KEY.encode() not in content


# --- how a hosted run wires it: the key, the endpoint and one relay per world --------------------------------------


def test_no_customer_process_receives_the_trainers_key_even_when_it_claims_it() -> None:
    process = SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=["python3", "-c", "pass"],
        environment={},
        secret_purposes=["target_provider", "policy_endpoint"],
        user=ProcessUser.SVC_AGENT,
        depends_on=[],
    )

    selected = pr.select_process_secrets(
        process,
        secret_values={"OPENAI_API_KEY": "customer", "FI_POLICY_API_KEY": TRAINER_KEY},
        secret_purposes={
            "OPENAI_API_KEY": "target_provider",
            "FI_POLICY_API_KEY": "policy_endpoint",
        },
    )

    assert selected == {"OPENAI_API_KEY": "customer"}


def _job(tmp_path: Path, metadata: dict) -> Path:
    (tmp_path / "job.json").write_text(
        json.dumps({"job_id": "job-1", "metadata": metadata})
    )
    return tmp_path


@pytest.fixture
def isolated(monkeypatch) -> None:
    """A sandbox that runs each customer process as its own OS user, as hosted path-B runs must."""
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)


def test_the_endpoint_is_read_from_the_job_and_its_key_from_the_policy_secret(
    tmp_path: Path, isolated
) -> None:
    keys = {"OPENAI_API_KEY": "customer", "FI_POLICY_API_KEY": TRAINER_KEY}
    purposes = {
        "OPENAI_API_KEY": "target_provider",
        "FI_POLICY_API_KEY": "policy_endpoint",
    }

    assert pr._read_policy_endpoint(tmp_path, keys, purposes) is None
    assert pr._read_policy_endpoint(_job(tmp_path, {}), keys, purposes) is None
    named = _job(
        tmp_path, {"policy_endpoint": {"base_url": "https://trainer.example/v1"}}
    )
    assert pr._read_policy_endpoint(named, keys, purposes) == (
        "https://trainer.example/v1",
        TRAINER_KEY,
        "header",
    )
    path_named = _job(
        tmp_path,
        {
            "policy_endpoint": {
                "base_url": "https://trainer.example/v1",
                "url_mode": "path",
            }
        },
    )
    assert pr._read_policy_endpoint(path_named, keys, purposes) == (
        "https://trainer.example/v1",
        TRAINER_KEY,
        "path",
    )


@pytest.mark.parametrize(
    "endpoint,purposes",
    [
        (
            {"base_url": "https://trainer.example/v1"},
            {"FI_POLICY_API_KEY": "target_provider"},
        ),
        (
            {"url": "https://trainer.example/v1"},
            {"FI_POLICY_API_KEY": "policy_endpoint"},
        ),
        ("https://trainer.example/v1", {"FI_POLICY_API_KEY": "policy_endpoint"}),
        # The trainer's key would travel in the clear, or to the cloud metadata service or the sandbox itself.
        (
            {"base_url": "http://trainer.example/v1"},
            {"FI_POLICY_API_KEY": "policy_endpoint"},
        ),
        (
            {"base_url": "https://169.254.169.254/v1"},
            {"FI_POLICY_API_KEY": "policy_endpoint"},
        ),
        (
            {"base_url": "https://127.0.0.1:8080/v1"},
            {"FI_POLICY_API_KEY": "policy_endpoint"},
        ),
        ({"base_url": "https://10.0.0.7/v1"}, {"FI_POLICY_API_KEY": "policy_endpoint"}),
        (
            {"base_url": "https://trainer.example/v1", "url_mode": "query"},
            {"FI_POLICY_API_KEY": "policy_endpoint"},
        ),
    ],
)
def test_an_endpoint_the_spawn_cannot_use_fails_it_rather_than_leaving_the_agent_on_its_own_model(
    tmp_path: Path, endpoint, purposes, isolated
) -> None:
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr._read_policy_endpoint(
            _job(tmp_path, {"policy_endpoint": endpoint}),
            {"FI_POLICY_API_KEY": TRAINER_KEY},
            purposes,
        )
    assert raised.value.code == "spawn_failed"


def test_only_model_calls_are_forwarded(relay, trainer) -> None:
    environment = relay.environment()
    port = int(environment["OPENAI_BASE_URL"].split(":")[2].split("/")[0])
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    # PolicyRelay v2 answers GET /v1/models locally without forwarding to the trainer.
    connection.request(
        "GET",
        "/v1/models",
        headers={"Authorization": f"Bearer {environment['OPENAI_API_KEY']}"},
    )
    ans = connection.getresponse()
    assert ans.status == 200
    body = json.loads(ans.read())
    assert body["object"] == "list"
    connection.close()
    assert trainer.seen == []
    assert relay.calls("call-execution-1") == 0

    # Other GET routes are refused with 501 and never forwarded.
    conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn2.request(
        "GET",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {environment['OPENAI_API_KEY']}"},
    )
    assert conn2.getresponse().status == 501
    conn2.close()
    assert trainer.seen == []
    assert relay.calls("call-execution-1") == 0


def test_a_sandbox_that_runs_every_process_as_one_user_does_not_run_path_b(
    tmp_path: Path, monkeypatch
) -> None:
    # The agent would share an OS user with the harness, and so could read the suite's hidden checks.
    monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)
    named = _job(
        tmp_path, {"policy_endpoint": {"base_url": "https://trainer.example/v1"}}
    )
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr._read_policy_endpoint(
            named,
            {"FI_POLICY_API_KEY": TRAINER_KEY},
            {"FI_POLICY_API_KEY": "policy_endpoint"},
        )
    assert raised.value.code == "spawn_failed" and "per-user process isolation" in str(
        raised.value
    )


def test_each_world_gets_its_own_relay_reading_its_own_call_file(
    tmp_path: Path, trainer
) -> None:
    context = SimpleNamespace(
        policy_endpoint=(trainer.url, TRAINER_KEY),
        policy_relays={},
        work_directory=tmp_path,
    )
    try:
        first = pr._policy_environment(context, 0)
        again = pr._policy_environment(context, 0)
        other = pr._policy_environment(context, 1)
        assert first == again
        assert first["OPENAI_BASE_URL"] != other["OPENAI_BASE_URL"]
        assert TRAINER_KEY not in json.dumps([first, other])
        assert context.policy_relays[1].episode() is None
        pr.simulation_call_file(tmp_path, 1).parent.mkdir(parents=True)
        pr.simulation_call_file(tmp_path, 1).write_text("call-in-world-1")
        assert (
            context.policy_relays[0].episode(),
            context.policy_relays[1].episode(),
        ) == (None, "call-in-world-1")
    finally:
        for relay in context.policy_relays.values():
            relay.close()


def test_a_run_without_an_endpoint_changes_nothing_in_the_agents_environment(
    tmp_path: Path,
) -> None:
    context = SimpleNamespace(
        policy_endpoint=None, policy_relays={}, work_directory=tmp_path
    )

    assert pr._policy_environment(context, 0) == {}
    assert context.policy_relays == {}


def _recv_http_response(sock) -> tuple[bytes, bytes]:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf.extend(chunk)
    head, sep, rest = bytes(buf).partition(b"\r\n\r\n")
    if not sep:
        return head, b""

    body = bytearray(rest)
    headers: dict[str, str] = {}
    for line in head.split(b"\r\n")[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.strip().decode("ascii", errors="ignore").lower()] = (
                v.strip().decode("ascii", errors="ignore")
            )

    if "content-length" in headers:
        expected = int(headers["content-length"])
        while len(body) < expected:
            chunk = sock.recv(65536)
            if not chunk:
                break
            body.extend(chunk)
        return head, bytes(body[:expected])

    if "chunked" in headers.get("transfer-encoding", "").lower():
        while not (bytes(body).startswith(b"0\r\n\r\n") or b"\r\n0\r\n\r\n" in body):
            chunk = sock.recv(65536)
            if not chunk:
                break
            body.extend(chunk)
        return head, bytes(body)

    while chunk := sock.recv(65536):
        body.extend(chunk)
    return head, bytes(body)


def _raw_http_request(relay: PolicyRelay, payload: bytes) -> tuple[int, dict]:
    import socket

    port = int(relay.url.split(":")[2].split("/")[0])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        head, body = _recv_http_response(sock)
    status_line = head.split(b"\r\n", 1)[0].decode("ascii")
    status = int(status_line.split(" ", 2)[1])
    return status, json.loads(body) if body else {}


def test_chunked_post_body_is_reassembled_and_forwarded_with_content_length(
    relay, trainer
) -> None:
    environment = relay.environment()
    payload_obj = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "chunked"}],
    }
    raw_body = json.dumps(payload_obj).encode()
    part1, part2 = raw_body[:12], raw_body[12:]
    chunked = (
        f"{len(part1):x};ext=1\r\n".encode()
        + part1
        + b"\r\n"
        + f"{len(part2):x}\r\n".encode()
        + part2
        + b"\r\n0\r\nX-Ignored-Trailer: 1\r\n\r\n"
    )
    req = (
        f"POST /v1/chat/completions HTTP/1.1\r\n"
        f"Host: 127.0.0.1\r\n"
        f"Authorization: Bearer {environment['OPENAI_API_KEY']}\r\n"
        f"Content-Type: application/json\r\n"
        f"Transfer-Encoding: chunked\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + chunked

    status, body = _raw_http_request(relay, req)

    assert status == 200
    assert body["choices"][0]["message"]["content"] == "hi"
    [seen] = trainer.seen
    assert json.loads(seen["body"]) == payload_obj
    assert seen["headers"].get("Content-Length") == str(len(raw_body))
    assert "transfer-encoding" not in {k.lower() for k in seen["headers"]}
    assert relay.calls("call-execution-1", attempt=1) == 1


def test_chunked_post_rejects_malformed_oversized_and_unsupported_encodings(
    trainer, call_file
) -> None:
    relay = PolicyRelay(
        trainer.url, TRAINER_KEY, call_file, timeout=5, max_request_bytes=16
    )
    try:
        token = relay.environment()["OPENAI_API_KEY"]
        base_headers = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
        )

        malformed = f"{base_headers}Transfer-Encoding: chunked\r\n\r\nzz\r\n".encode()
        status, body = _raw_http_request(relay, malformed)
        assert status == 400 and body["error"]["code"] == "invalid_body"

        oversized = f"{base_headers}Transfer-Encoding: chunked\r\n\r\n11\r\n{'a' * 17}\r\n0\r\n\r\n".encode()
        status, body = _raw_http_request(relay, oversized)
        assert status == 413 and body["error"]["code"] == "payload_too_large"

        unsupported = f"{base_headers}Transfer-Encoding: gzip\r\nContent-Length: 0\r\n\r\n".encode()
        status, body = _raw_http_request(relay, unsupported)
        assert (
            status == 400 and body["error"]["code"] == "unsupported_transfer_encoding"
        )
        assert trainer.seen == []
    finally:
        relay.close()


def test_content_length_validation_and_size_cap(trainer, call_file) -> None:
    relay = PolicyRelay(
        trainer.url, TRAINER_KEY, call_file, timeout=5, max_request_bytes=16
    )
    try:
        token = relay.environment()["OPENAI_API_KEY"]
        base_headers = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Authorization: Bearer {token}\r\n"
        )

        for bad_header in (
            "Content-Length: abc\r\n",
            "Content-Length: -5\r\n",
            "Content-Length: 2\r\nContent-Length: 4\r\n",
        ):
            status, body = _raw_http_request(
                relay, f"{base_headers}{bad_header}\r\n".encode()
            )
            assert status == 400 and body["error"]["code"] == "invalid_content_length"

        status, body = _raw_http_request(
            relay, f"{base_headers}Content-Length: 17\r\n\r\n".encode()
        )
        assert status == 413 and body["error"]["code"] == "payload_too_large"

        import socket

        port = int(relay.url.split(":")[2].split("/")[0])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(f"{base_headers}Content-Length: 10\r\n\r\nabc".encode())
            sock.shutdown(socket.SHUT_WR)
            head, body_bytes = _recv_http_response(sock)
        assert int(head.split(b"\r\n", 1)[0].split(b" ", 2)[1]) == 400
        assert json.loads(body_bytes)["error"]["code"] == "incomplete_body"
        assert trainer.seen == []
    finally:
        relay.close()


def test_non_2xx_upstream_responses_do_not_increment_policy_calls(call_file) -> None:
    statuses = iter([401, 500, 503, 200])
    seen_seqs: list[str | None] = []

    class StatusTrainer(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("content-length") or 0))
            seen_seqs.append(self.headers.get(CALL_SEQ_HEADER))
            code = next(statuses)
            content = json.dumps({"status": code}).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), StatusTrainer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    relay = PolicyRelay(
        f"http://127.0.0.1:{server.server_address[1]}/v1",
        TRAINER_KEY,
        call_file,
        timeout=5,
    )
    try:
        got_statuses = []
        for _ in range(4):
            conn, ans = _post(relay, {"messages": []})
            ans.read()
            conn.close()
            got_statuses.append(ans.status)
        assert got_statuses == [401, 500, 503, 200]
        assert seen_seqs == ["1", "2", "3", "4"]
        assert relay.calls("call-execution-1", attempt=1) == 1
        assert relay.attempted_calls("call-execution-1", attempt=1) == 4
    finally:
        relay.close()
        server.shutdown()


def test_environment_redirects_model_and_gateway_aliases_without_touching_non_model_urls(
    tmp_path: Path, relay, trainer
) -> None:
    env = relay.environment(
        [
            "GATEWAY_BASE_URL",
            "GATEWAY_API_KEY",
            "LLM_BASE_URL",
            "LLM_API_BASE",
            "LLM_API_KEY",
            "AGENTCC_BASE_URL",
            "DATABASE_URL",
            "FI_BASE_URL",
            "FI_API_KEY",
        ]
    )

    assert env["OPENAI_BASE_URL"] == relay.url
    assert env["OPENAI_API_BASE"] == relay.url
    assert env["OPENAI_API_KEY"] == relay._token
    assert env["GATEWAY_BASE_URL"] == relay.url
    assert env["LLM_BASE_URL"] == relay.url
    assert env["LLM_API_BASE"] == relay.url
    assert env["AGENTCC_BASE_URL"] == relay.url
    assert env["GATEWAY_API_KEY"] == relay._token
    assert env["LLM_API_KEY"] == relay._token
    assert "DATABASE_URL" not in env
    assert "FI_BASE_URL" not in env
    assert "FI_API_KEY" not in env

    context = SimpleNamespace(
        policy_endpoint=(trainer.url, TRAINER_KEY),
        policy_relays={},
        work_directory=tmp_path,
    )
    try:
        scoped = pr._policy_environment(context, 0, ["GATEWAY_BASE_URL", "FI_BASE_URL"])
        assert scoped["GATEWAY_BASE_URL"] == context.policy_relays[0].url
        assert "FI_BASE_URL" not in scoped
    finally:
        for one in context.policy_relays.values():
            one.close()


@pytest.mark.parametrize(
    ("base_suffix", "expected_prefix"),
    [
        ("/trainer/v1", "/trainer/policy/ep-42/2/v1/chat/completions"),
        ("/v1", "/policy/ep-42/2/v1/chat/completions"),
        ("", "/policy/ep-42/2/v1/chat/completions"),
    ],
)
def test_episode_path_routing_rewrites_upstream_url_with_episode_and_attempt(
    trainer, tmp_path: Path, base_suffix: str, expected_prefix: str
) -> None:
    call_file = tmp_path / "worlds" / "w0" / "simulation_call_execution_id"
    call_file.parent.mkdir(parents=True)
    call_file.write_text("ep-42\n2")
    port = int(trainer.url.split(":")[2].split("/")[0])
    relay = PolicyRelay(
        f"http://127.0.0.1:{port}{base_suffix}",
        TRAINER_KEY,
        call_file,
        timeout=5,
        episode_path_routing=True,
    )
    try:
        conn, ans = _post(relay, {"model": "gpt-4o-mini", "messages": []})
        ans.read()
        conn.close()
        assert ans.status == 200
        [seen] = trainer.seen
        assert seen["path"] == expected_prefix
        assert seen["headers"][EPISODE_HEADER] == "ep-42"
        assert seen["headers"][ATTEMPT_HEADER] == "2"
        assert seen["headers"][CALL_SEQ_HEADER] == "1"

        call_file.write_text("ep-43\n5")
        conn, ans = _post(
            relay, {"model": "gpt-4o-mini", "messages": []}, path="/v1/completions"
        )
        ans.read()
        conn.close()
        assert ans.status == 200
        assert trainer.seen[-1]["path"] == expected_prefix.replace(
            "/ep-42/2/v1/chat/completions", "/ep-43/5/v1/completions"
        )
        assert trainer.seen[-1]["headers"][EPISODE_HEADER] == "ep-43"
        assert trainer.seen[-1]["headers"][ATTEMPT_HEADER] == "5"
    finally:
        relay.close()


def test_policy_relay_url_mode_path_and_header(trainer, call_file: Path) -> None:
    call_file.write_text("ep-99/sub\n2\n", encoding="utf-8")

    with pytest.raises(ValueError, match="url_mode"):
        PolicyRelay(trainer.url, TRAINER_KEY, call_file, timeout=5, url_mode="query")

    header_relay = PolicyRelay(trainer.url, TRAINER_KEY, call_file, timeout=5)
    try:
        connection, answer = _post(
            header_relay,
            {"model": "m", "messages": []},
            path="/v1/chat/completions?stream=false",
        )
        assert answer.status == 200
        connection.close()
        seen = trainer.seen[-1]
        assert seen["path"] == "/trainer/v1/chat/completions?stream=false"
        lower_headers = {k.lower(): v for k, v in seen["headers"].items()}
        assert lower_headers[EPISODE_HEADER.lower()] == "ep-99/sub"
        assert lower_headers[ATTEMPT_HEADER.lower()] == "2"
        assert lower_headers[CALL_SEQ_HEADER.lower()] == "1"
    finally:
        header_relay.close()

    path_relay = PolicyRelay(
        trainer.url, TRAINER_KEY, call_file, timeout=5, url_mode="path"
    )
    try:
        connection, answer = _post(
            path_relay,
            {"model": "m", "messages": []},
            path="/v1/chat/completions?stream=false",
        )
        assert answer.status == 200
        connection.close()
        seen = trainer.seen[-1]
        assert (
            seen["path"]
            == "/trainer/v1/fi/ep-99%2Fsub/2/v1/chat/completions?stream=false"
        )
        lower_headers = {k.lower(): v for k, v in seen["headers"].items()}
        assert lower_headers[EPISODE_HEADER.lower()] == "ep-99/sub"
        assert lower_headers[ATTEMPT_HEADER.lower()] == "2"
        assert lower_headers[CALL_SEQ_HEADER.lower()] == "1"
    finally:
        path_relay.close()


def test_b1a_policy_mode_strips_non_policy_llm_env_and_protects_non_model_urls(
    relay,
) -> None:
    from fi.alk.harness.policy_relay import (
        is_non_policy_llm_env,
        strip_non_policy_llm_env,
    )

    raw_env = {
        "GEMINI_API_KEY": "gem-secret",
        "ANTHROPIC_API_KEY": "ant-secret",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/adc.json",
        "GOOGLE_CLOUD_PROJECT": "my-gcp-project",
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "AWS_SESSION_TOKEN": "aws-token",
        "HF_TOKEN": "hf-secret",
        "OPENAI_API_KEY": "sk-real",
        "LITELLM_API_BASE": "https://litellm.example/v1",
        "GATEWAY_BASE_URL": "https://gateway.example/v1",
        "PAYMENT_GATEWAY_URL": "https://pay.example/v1",
        "TOOLS_GATEWAY_URL": "https://tools.example/v1",
        "EMBEDDING_MODEL_URL": "https://embed.example/v1",
        "MODEL_HOST": "gpu:8000",
        "PAYMENT_GATEWAY_API_KEY": "pay-key",
        "SMS_GATEWAY_API_KEY": "sms-key",
        "DATABASE_URL": "postgres://db/app",
        "FI_BASE_URL": "https://api.futureagi.com",
        "FI_API_KEY": "fi-key",
    }
    assert is_non_policy_llm_env("GEMINI_API_KEY")
    assert not is_non_policy_llm_env("AWS_ACCESS_KEY_ID")
    assert not is_non_policy_llm_env("AWS_SECRET_ACCESS_KEY")
    assert not is_non_policy_llm_env("AWS_SESSION_TOKEN")
    assert not is_non_policy_llm_env("GOOGLE_APPLICATION_CREDENTIALS")
    assert not is_non_policy_llm_env("GOOGLE_CLOUD_PROJECT")
    assert not is_non_policy_llm_env("HF_TOKEN")
    assert not is_non_policy_llm_env("PAYMENT_GATEWAY_URL")
    assert not is_non_policy_llm_env("TOOLS_GATEWAY_URL")
    assert not is_non_policy_llm_env("EMBEDDING_MODEL_URL")
    assert not is_non_policy_llm_env("MODEL_HOST")
    assert not is_non_policy_llm_env("PAYMENT_GATEWAY_API_KEY")
    assert not is_non_policy_llm_env("SMS_GATEWAY_API_KEY")

    stripped = strip_non_policy_llm_env(raw_env)
    for gone in (
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "LITELLM_API_BASE",
        "GATEWAY_BASE_URL",
    ):
        assert gone not in stripped
    for kept in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "HF_TOKEN",
        "PAYMENT_GATEWAY_URL",
        "TOOLS_GATEWAY_URL",
        "EMBEDDING_MODEL_URL",
        "MODEL_HOST",
        "PAYMENT_GATEWAY_API_KEY",
        "SMS_GATEWAY_API_KEY",
        "DATABASE_URL",
        "FI_BASE_URL",
        "FI_API_KEY",
    ):
        assert stripped[kept] == raw_env[kept]

    env = relay.environment(raw_env.keys())
    for key in (
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "LITELLM_PROXY_API_BASE",
        "LITELLM_API_BASE",
        "LLM_BASE_URL",
        "LLM_API_BASE",
        "OPENROUTER_BASE_URL",
        "GATEWAY_BASE_URL",
    ):
        assert env[key] == relay.url
    for key in (
        "OPENAI_API_KEY",
        "LITELLM_PROXY_API_KEY",
        "LITELLM_API_KEY",
        "LLM_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        assert env[key] == relay._token
    for untouched in (
        "PAYMENT_GATEWAY_URL",
        "TOOLS_GATEWAY_URL",
        "EMBEDDING_MODEL_URL",
        "MODEL_HOST",
        "PAYMENT_GATEWAY_API_KEY",
        "SMS_GATEWAY_API_KEY",
        "DATABASE_URL",
        "FI_BASE_URL",
        "FI_API_KEY",
    ):
        assert untouched not in env


def test_b1a_spawn_world_processes_strips_and_redirects_all_agent_owned_processes(
    monkeypatch, tmp_path: Path, trainer
) -> None:
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    captured_calls: list[dict[str, object]] = []

    def fake_spawn(process, **kwargs):
        captured_calls.append(
            {
                "name": process.name,
                "user": process.user,
                "build_environment": dict(process.build_environment or {}),
                "environment": dict(process.environment or {}),
                "secret_values": dict(kwargs.get("secret_values") or {}),
                "customer_code_environment": dict(
                    kwargs.get("customer_code_environment") or {}
                ),
                "egress_environment": dict(kwargs.get("egress_environment") or {}),
            }
        )
        return SimpleNamespace(name=process.name)

    monkeypatch.setattr(pr, "spawn_source_process", fake_spawn)
    monkeypatch.setattr(pr, "world_browser_environment", lambda *args, **kwargs: {})
    monkeypatch.setattr(pr, "_egress_environment", lambda *args, **kwargs: {})

    agent_proc = SourceProcess(
        name="agent",
        user=ProcessUser.SVC_AGENT,
        working_directory=".",
        run_command=["python", "app.py"],
        build_environment={"GEMINI_API_KEY": "build-gem", "APP_ENV": "prod"},
        environment={
            "ANTHROPIC_API_KEY": "env-ant",
            "PAYMENT_GATEWAY_URL": "https://pay.test",
        },
    )
    tools_proc = SourceProcess(
        name="agent-tools",
        user=ProcessUser.SVC_TOOLS,
        working_directory=".",
        run_command=["python", "tools.py"],
        environment={"OPENAI_API_KEY": "sk-tools", "TOOLS_FLAG": "1"},
    )
    door_proc = SourceProcess(
        name="world-door",
        user=ProcessUser.SVC_DOOR,
        working_directory=".",
        run_command=["python", "door.py"],
        environment={"OPENAI_API_KEY": "sk-door"},
    )
    manifest = SimpleNamespace(
        processes=[agent_proc, tools_proc, door_proc],
        metadata={},
    )
    context = SimpleNamespace(
        work_directory=tmp_path,
        job_id="job-1",
        dispatch_id="disp-1",
        port_plan=SimpleNamespace(
            is_job_shared=lambda _n: False, port_for=lambda _n, _w: 9000
        ),
        secret_values={"GEMINI_API_KEY": "sec-gem", "OTHER_SECRET": "keep"},
        secret_purposes={},
        customer_code_environment={"GOOGLE_API_KEY": "cust-goog", "CUSTOM_FLAG": "yes"},
        policy_endpoint=(trainer.url, TRAINER_KEY),
        policy_episode_path_routing=False,
        policy_relays={},
        local_auth_values={},
        local_auth_redactions={},
        site_keys={},
        credentials={},
        runner=None,
        user_resolver=None,
        require_declared_user=False,
        chown=None,
        prober=None,
        runtime_validation=False,
        build_inputs={},
        site_tls={},
        retain_process_log=None,
    )
    monkeypatch.setattr(pr, "build_endpoints", lambda *args, **kwargs: {})
    monkeypatch.setattr(pr, "configuration_addresses_from_endpoints", lambda _e: {})
    monkeypatch.setattr(
        pr, "_topological_order", lambda _m: ["agent", "agent-tools", "world-door"]
    )
    try:
        pr.spawn_world(
            manifest,
            world_index=0,
            context=context,
        )
        by_name = {entry["name"]: entry for entry in captured_calls}
        agent_entry = by_name["agent"]
        assert "GEMINI_API_KEY" not in agent_entry["secret_values"]
        assert agent_entry["secret_values"]["OTHER_SECRET"] == "keep"
        assert "GOOGLE_API_KEY" not in agent_entry["customer_code_environment"]
        assert agent_entry["customer_code_environment"]["CUSTOM_FLAG"] == "yes"
        assert "GEMINI_API_KEY" not in agent_entry["build_environment"]
        assert "ANTHROPIC_API_KEY" not in agent_entry["environment"]
        assert (
            agent_entry["egress_environment"]["OPENAI_BASE_URL"]
            == context.policy_relays[0].url
        )
        assert (
            agent_entry["egress_environment"]["LITELLM_PROXY_API_BASE"]
            == context.policy_relays[0].url
        )
        assert (
            agent_entry["environment"]["PAYMENT_GATEWAY_URL"] == "https://pay.test"
        )

        # SVC_TOOLS must NEVER be routed to PolicyRelay or have its creds stripped.
        tools_entry = by_name["agent-tools"]
        assert tools_entry["secret_values"]["GEMINI_API_KEY"] == "sec-gem"
        assert tools_entry["customer_code_environment"]["GOOGLE_API_KEY"] == "cust-goog"
        assert tools_entry["environment"]["OPENAI_API_KEY"] == "sk-tools"
        assert tools_entry["environment"]["TOOLS_FLAG"] == "1"
        assert "OPENAI_BASE_URL" not in tools_entry["egress_environment"]

        assert by_name["world-door"]["environment"]["OPENAI_API_KEY"] == "sk-door"
        assert "OPENAI_BASE_URL" not in by_name["world-door"]["egress_environment"]
    finally:
        for one in context.policy_relays.values():
            one.close()


def test_non_v1_paths_are_refused_with_404_and_never_forwarded(relay, trainer) -> None:
    for bad_path in ("/admin", "/v2/chat/completions", "/v1alpha/chat/completions", "/"):
        connection, answer = _post(relay, {"messages": []}, path=bad_path)
        body = json.loads(answer.read())
        connection.close()
        assert answer.status == 404
        assert body["error"]["code"] == "not_found"
    assert trainer.seen == []
    assert relay.calls("call-execution-1") == 0


def test_dotted_attempt_id_headers_path_and_attempted_calls(call_file, trainer) -> None:
    from fi.alk.harness.policy_relay import ATTEMPT_ID_HEADER, ORIGINAL_MODEL_HEADER

    call_file.write_text("ep-dotted\n2.1", encoding="utf-8")
    relay = PolicyRelay(
        trainer.url,
        TRAINER_KEY,
        call_file,
        timeout=5,
        url_mode="path",
        served_model="qwen-served",
    )
    try:
        conn, ans = _post(
            relay,
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            path="/v1/chat/completions",
        )
        ans.read()
        conn.close()
        assert ans.status == 200
        assert (
            trainer.seen[-1]["path"]
            == "/trainer/v1/fi/ep-dotted/2.1/v1/chat/completions"
        )
        assert trainer.seen[-1]["headers"][ATTEMPT_ID_HEADER] == "2.1"
        assert trainer.seen[-1]["headers"][ATTEMPT_HEADER] == "1"
        assert trainer.seen[-1]["headers"][ORIGINAL_MODEL_HEADER] == "gpt-4o"
        assert json.loads(trainer.seen[-1]["body"])["model"] == "qwen-served"
        assert relay.calls("ep-dotted", "2.1") == 1
        assert relay.attempted_calls("ep-dotted", "2.1") == 1

        # Embeddings should NOT rewrite model or set X-FI-Original-Model
        conn2, ans2 = _post(
            relay,
            {"model": "text-embedding-3-small", "input": "hello"},
            path="/v1/embeddings",
        )
        ans2.read()
        conn2.close()
        assert ans2.status == 200
        assert json.loads(trainer.seen[-1]["body"])["model"] == "text-embedding-3-small"
        assert ORIGINAL_MODEL_HEADER not in trainer.seen[-1]["headers"]

        # /v1/responses DOES rewrite model and set X-FI-Original-Model
        conn3, ans3 = _post(
            relay,
            {"model": "gpt-4o", "messages": []},
            path="/v1/responses",
        )
        ans3.read()
        conn3.close()
        assert ans3.status == 200
        assert json.loads(trainer.seen[-1]["body"])["model"] == "qwen-served"
        assert trainer.seen[-1]["headers"][ORIGINAL_MODEL_HEADER] == "gpt-4o"
        # D11 fix: /v1/embeddings is NOT counted as a policy call (only chat + responses = 2).
        assert relay.calls("ep-dotted", "2.1") == 2
        assert relay.attempted_calls("ep-dotted", "2.1") == 2
    finally:
        relay.close()


def test_integer_attempt_omits_attempt_id_header(call_file, trainer) -> None:
    from fi.alk.harness.policy_relay import ATTEMPT_ID_HEADER

    call_file.write_text("ep-plain\n2", encoding="utf-8")
    relay = PolicyRelay(trainer.url, TRAINER_KEY, call_file, timeout=5)
    try:
        conn, ans = _post(
            relay,
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            path="/v1/chat/completions",
        )
        ans.read()
        conn.close()
        assert ans.status == 200
        assert trainer.seen[-1]["headers"][ATTEMPT_HEADER] == "2"
        assert ATTEMPT_ID_HEADER not in trainer.seen[-1]["headers"]
    finally:
        relay.close()


def test_google_generative_ai_env_vars_handled_in_policy_env_helpers(
    call_file, trainer
) -> None:
    from fi.alk.harness.policy_relay import (
        is_known_model_env_var,
        is_non_policy_llm_env,
        is_unsupported_policy_sdk_env,
        strip_non_policy_llm_env,
    )

    # PolicyRelay v2 supports Anthropic and Google GenAI; Cohere remains unsupported.
    assert is_unsupported_policy_sdk_env("GOOGLE_GENERATIVE_AI_API_KEY") is False
    assert is_unsupported_policy_sdk_env("ANTHROPIC_API_KEY") is False
    assert is_unsupported_policy_sdk_env("COHERE_API_KEY") is True
    assert is_known_model_env_var("GOOGLE_GENERATIVE_AI_API_KEY") is True
    assert is_non_policy_llm_env("GOOGLE_GENERATIVE_AI_API_KEY") is True
    assert is_non_policy_llm_env("GOOGLE_GENERATIVE_AI_BASE_URL") is True
    assert is_non_policy_llm_env("GOOGLE_GEMINI_BASE_URL") is True

    stripped = strip_non_policy_llm_env(
        {
            "GOOGLE_GENERATIVE_AI_API_KEY": "secret-g",
            "GOOGLE_GENERATIVE_AI_BASE_URL": "https://generativelanguage.googleapis.com",
            "GOOGLE_GEMINI_BASE_URL": "https://generativelanguage.googleapis.com",
            "APP_CUSTOM_SETTING": "keep-me",
        }
    )
    assert stripped == {"APP_CUSTOM_SETTING": "keep-me"}

    relay = PolicyRelay(trainer.url, TRAINER_KEY, call_file, timeout=5)
    try:
        env = relay.environment(["GOOGLE_GENERATIVE_AI_API_KEY"])
        assert "GOOGLE_GENERATIVE_AI_API_KEY" not in env
    finally:
        relay.close()
