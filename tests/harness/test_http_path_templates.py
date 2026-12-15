import asyncio
import json
from urllib.parse import parse_qsl, quote, quote_plus, urlparse

import pytest

from fi.simulate.agent.wrapper import AgentInput
from fi.simulate.agent.wrappers.http import HTTPAgentWrapper, _encoded_path_segment


def test_captured_paths_render_after_setup_with_fixed_authority(monkeypatch):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid:8080/threads/{{session_key}}/turns?mode=sync",
        protocol="json_template",
        request_template={"text": "{{new_message_content}}"},
        response_path="answer",
        secret_values={},
        setup_requests=[
            {"path": "/threads", "capture": {"session_key": "id"}},
            {"path": "/threads/{{session_key}}/activate"},
        ],
    )
    calls = []
    identifier = "../other/path?x=1#frag%"

    def request(endpoint, *, method, payload, headers):
        calls.append((endpoint, method, payload))
        return 200, {"id": identifier, "answer": "done"}

    monkeypatch.setattr(wrapper, "_request_json", request)
    original = wrapper.endpoint
    for text in ("first", "second"):
        response = asyncio.run(
            wrapper.call(
                AgentInput(thread_id="t", messages=[], new_message={"content": text})
            )
        )
        assert response.content == "done"
    segment = "%2E%2E%2Fother%2Fpath%3Fx%3D1%23frag%25"
    assert calls == [
        ("http://fixture.invalid:8080/threads", "POST", {}),
        (f"http://fixture.invalid:8080/threads/{segment}/activate", "POST", {}),
        (
            f"http://fixture.invalid:8080/threads/{segment}/turns?mode=sync",
            "POST",
            {"text": "first"},
        ),
        (
            f"http://fixture.invalid:8080/threads/{segment}/turns?mode=sync",
            "POST",
            {"text": "second"},
        ),
    ]
    assert all(urlparse(url).netloc == "fixture.invalid:8080" for url, _, _ in calls)
    assert wrapper.endpoint == original
    assert identifier not in json.dumps(response.metadata)


@pytest.mark.parametrize("capture", [{}, {"key": None}, {"key": ""}])
def test_missing_path_capture_stops_before_main_request(monkeypatch, capture):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid/threads/{{key}}", secret_values={}
    )
    wrapper._setup_values = capture
    calls = []
    monkeypatch.setattr(
        wrapper, "_request_json", lambda *args, **kwargs: calls.append(args)
    )
    response = asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    assert calls == []
    assert response.metadata["external_agent"]["success"] is False
    assert "path placeholder" in response.metadata["external_agent"]["error"]


def test_static_endpoint_keeps_exact_url(monkeypatch):
    endpoint = "http://fixture.invalid/static;param?x=a%2Fb"
    wrapper = HTTPAgentWrapper(endpoint=endpoint)
    calls = []

    def request(url, **kwargs):
        calls.append(url)
        return 200, {"content": "done"}

    monkeypatch.setattr(wrapper, "_request_json", request)
    asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    assert calls == [endpoint]


def test_failed_request_redacts_raw_and_encoded_capture(monkeypatch):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid/{{key}}", secret_values={}
    )
    wrapper._setup_values = {"key": "private/key-value"}

    def request(endpoint, **kwargs):
        raise RuntimeError("failed " + endpoint + " private/key-value")

    monkeypatch.setattr(wrapper, "_request_json", request)
    response = asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    trace = json.dumps(response.metadata)
    assert "private/key-value" not in trace
    assert "private%2Fkey-value" not in trace
    assert "{{key}}" in trace


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://{{host}}/turn",
        "http://fixture.invalid/turn?{{key}}=1",
        "http://fixture.invalid/turn?{{key}}",
        "http://fixture.invalid/turn?={{key}}",
        "http://fixture.invalid/turn#{{key}}",
        "http://fixture.invalid/turn;{{key}}",
    ],
)
def test_substitution_outside_path_and_query_values_is_rejected(monkeypatch, endpoint):
    wrapper = HTTPAgentWrapper(endpoint=endpoint, secret_values={})
    wrapper._setup_values = {"key": "value", "host": "other.invalid"}
    calls = []
    monkeypatch.setattr(
        wrapper, "_request_json", lambda *args, **kwargs: calls.append(args)
    )
    response = asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    assert calls == []
    assert response.metadata["external_agent"]["success"] is False


def test_query_value_placeholder_renders_one_encoded_parameter(monkeypatch):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid:8080/api/v1/chat?agent_id={{default_agent_id}}&mode=sync",
        protocol="json_template",
        request_template={"text": "{{new_message_content}}"},
        response_path="answer",
        secret_values={},
        setup_requests=[
            {
                "method": "GET",
                "path": "/api/v1/widget/config",
                "capture": {"default_agent_id": "default_agent_id"},
            },
            {
                "method": "POST",
                "path": "/api/v1/session?agent_id={{default_agent_id}}",
            },
        ],
    )
    calls = []
    agent_id = "a.b&agent_id=evil#f?x%y+z /;k"

    def request(endpoint, *, method, payload, headers):
        calls.append((endpoint, method, payload))
        if endpoint.endswith("/widget/config"):
            return 200, {"default_agent_id": agent_id}
        return 200, {"answer": "ok"}

    monkeypatch.setattr(wrapper, "_request_json", request)
    response = asyncio.run(
        wrapper.call(
            AgentInput(thread_id="t", messages=[], new_message={"content": "hi"})
        )
    )
    assert response.content == "ok"
    encoded = _encoded_path_segment(agent_id)
    expected_setup = f"http://fixture.invalid:8080/api/v1/session?agent_id={encoded}"
    expected_chat = f"http://fixture.invalid:8080/api/v1/chat?agent_id={encoded}&mode=sync"
    assert calls == [
        ("http://fixture.invalid:8080/api/v1/widget/config", "GET", {}),
        (expected_setup, "POST", {}),
        (expected_chat, "POST", {"text": "hi"}),
    ]
    parsed_chat = urlparse(calls[2][0])
    assert parsed_chat.netloc == "fixture.invalid:8080"
    assert parsed_chat.fragment == ""
    assert parse_qsl(parsed_chat.query) == [("agent_id", agent_id), ("mode", "sync")]


def test_mixed_static_query_kept_exactly(monkeypatch):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid/t/{{k}}?x=a%2Fb&y=c+d&id=pre-{{k}}",
        secret_values={},
    )
    wrapper._setup_values = {"k": "v.1&bad=2"}
    calls = []

    def request(url, **kwargs):
        calls.append(url)
        return 200, {"content": "done"}

    monkeypatch.setattr(wrapper, "_request_json", request)
    asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    encoded = _encoded_path_segment("v.1&bad=2")
    assert calls == [
        f"http://fixture.invalid/t/{encoded}?x=a%2Fb&y=c+d&id=pre-{encoded}"
    ]


def test_failed_query_request_redacts_every_value_form(monkeypatch):
    secret_val = "private.key&x=y"
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid/chat?agent_id={{key}}",
        secret_values={},
    )
    wrapper._setup_values = {"key": secret_val}

    def request(endpoint, **kwargs):
        raise RuntimeError(
            "failed "
            + endpoint
            + " "
            + secret_val
            + " "
            + quote(secret_val, safe="")
            + " "
            + quote_plus(secret_val)
            + " "
            + _encoded_path_segment(secret_val)
        )

    monkeypatch.setattr(wrapper, "_request_json", request)
    response = asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    trace = json.dumps(response.metadata)
    for variant in (
        secret_val,
        quote(secret_val, safe=""),
        quote_plus(secret_val),
        _encoded_path_segment(secret_val),
    ):
        assert variant not in trace
    assert "<redacted>" in response.metadata["external_agent"]["endpoint"]


def test_setup_secret_not_available_to_query_placeholder(monkeypatch):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid/chat?t={{tok}}",
        secret_values={"T": "s3cret"},
        setup_secrets={"tok": "T"},
    )
    calls = []
    monkeypatch.setattr(
        wrapper, "_request_json", lambda *args, **kwargs: calls.append(args)
    )
    response = asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    assert calls == []
    assert response.metadata["external_agent"]["success"] is False
    assert "s3cret" not in json.dumps(response.metadata)


def test_setup_without_capture_value_does_not_send_main_request(monkeypatch):
    wrapper = HTTPAgentWrapper(
        endpoint="http://fixture.invalid/{{key}}",
        secret_values={},
        setup_requests=[{"path": "/setup", "capture": {"key": "missing"}}],
    )
    calls = []

    def request(endpoint, **kwargs):
        calls.append(endpoint)
        return 200, {}

    monkeypatch.setattr(wrapper, "_request_json", request)
    response = asyncio.run(wrapper.call(AgentInput(thread_id="t", messages=[])))
    assert calls == ["http://fixture.invalid/setup"]
    assert response.metadata["external_agent"]["success"] is False


@pytest.mark.parametrize("protocol", ["fi.alk", "openai_chat", "json_template"])
def test_contract_path_allows_previous_capture_but_rejects_unknown_name(protocol):
    from fi.alk.harness.contract import RuntimeInterface

    options = dict(
        kind="http",
        protocol=protocol,
        port=8080,
        path="/threads/{{key}}",
        request_template={},
        setup_requests=[{"path": "/setup", "capture": {"key": "id"}}],
    )
    assert RuntimeInterface(**options).path == "/threads/{{key}}"
    options["path"] = "/threads/{{missing}}"
    with pytest.raises(ValueError, match="runtime_http_request_unknown_placeholders"):
        RuntimeInterface(**options)


@pytest.mark.parametrize("protocol", ["fi.alk", "openai_chat", "json_template"])
def test_contract_setup_path_requires_earlier_capture(protocol):
    from fi.alk.harness.contract import RuntimeInterface

    options = dict(
        kind="http",
        protocol=protocol,
        port=8080,
        path="/turn",
        request_template={},
        setup_requests=[
            {"path": "/threads", "capture": {"key": "id"}},
            {"path": "/threads/{{key}}/activate"},
        ],
    )
    assert RuntimeInterface(**options).setup_requests[1].path == "/threads/{{key}}/activate"
    options["setup_requests"] = [
        {"path": "/threads/{{key}}", "capture": {"key": "id"}}
    ]
    with pytest.raises(ValueError, match="runtime_http_setup_unknown_placeholders"):
        RuntimeInterface(**options)


@pytest.mark.parametrize("protocol", ["fi.alk", "openai_chat", "json_template"])
def test_contract_body_template_validation_stays_protocol_scoped(protocol):
    from fi.alk.harness.contract import RuntimeInterface

    options = dict(
        kind="http",
        protocol=protocol,
        port=8080,
        path="/turn",
        request_template={"value": "{{unknown_body_value}}"},
    )
    if protocol == "json_template":
        with pytest.raises(
            ValueError, match="runtime_http_request_unknown_placeholders"
        ):
            RuntimeInterface(**options)
    else:
        assert RuntimeInterface(**options).path == "/turn"


@pytest.mark.parametrize("protocol", ["fi.alk", "openai_chat", "json_template"])
def test_contract_query_value_placeholder_accepts_capture_rejects_secret(protocol):
    from fi.alk.harness.contract import RuntimeInterface

    options = dict(
        kind="http",
        protocol=protocol,
        port=8080,
        path="/chat?agent_id={{key}}",
        request_template={},
        setup_requests=[{"path": "/setup", "capture": {"key": "id"}}],
        setup_secrets={"tok": "API_TOKEN"},
    )
    assert RuntimeInterface(**options).path == "/chat?agent_id={{key}}"
    options["path"] = "/chat?agent_id={{tok}}"
    with pytest.raises(ValueError, match="runtime_http_request_unknown_placeholders"):
        RuntimeInterface(**options)


@pytest.mark.parametrize(
    ("chat_path", "setup_path", "expect_problem"),
    [
        ("/chat?agent_id={{key}}", "/setup", False),
        ("/chat?agent_id=pre-{{key}}&mode=sync", "/setup?x={{thread_id}}", False),
        ("/chat?{{key}}=1", "/setup", True),
        ("/chat?{{key}}", "/setup", True),
        ("/chat?={{key}}", "/setup", True),
        ("/chat#{{key}}", "/setup", True),
        ("/chat", "/setup?{{thread_id}}=1", True),
        ("/chat", "/setup#{{thread_id}}", True),
    ],
)
def test_placeholder_position_problem(chat_path, setup_path, expect_problem):
    from fi.alk.harness.contract import (
        Runtime,
        RuntimeInterface,
        unfillable_placeholder_problem,
    )

    runtime = Runtime(
        interface=RuntimeInterface(
            kind="http",
            protocol="json_template",
            port=8080,
            path=chat_path,
            request_template={"text": "{{new_message_content}}"},
            setup_requests=[{"path": setup_path, "capture": {"key": "id"}}],
        )
    )
    problem = unfillable_placeholder_problem(runtime)
    if expect_problem:
        assert problem is not None
        assert problem.startswith("runtime_http_path_placeholder_position_invalid:")
    else:
        assert problem is None
