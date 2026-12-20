"""Measuring an untraced agent's model calls, in the agent's own interpreter.

Each case runs a real agent process whose world directory holds the hook as the sandbox writes it.
The agent's model SDK talks to a mock transport, so nothing leaves the machine, and the spans go
to a stand-in collector in this process. What is checked is what leaves the agent: the SDK
instrumentors' spans and nothing else, with the call id, the model and tokens, and no prompt,
reply or error text; a model call nothing measured marks its call partial.

The cases need the instrumentors the build installs beside an agent's SDKs, which ALK itself does
not depend on. Run them with::

    uv run --with traceai-openai==0.1.15 --with traceai-anthropic==0.1.14 --with anthropic \
        --with langchain-openai --with traceai-langchain==0.2.1 --with langfuse \
        pytest tests/harness/test_simulation_measure.py
"""

from __future__ import annotations

import asyncio
import gzip
import importlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from fi.alk.harness import process_runtime, simulation_measure

pytest.importorskip("opentelemetry.proto.collector.trace.v1.trace_service_pb2")

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (  # noqa: E402
    ExportTraceServiceRequest,
)
from opentelemetry.proto.trace.v1.trace_pb2 import Status as ProtoStatus  # noqa: E402

CALL = "call-7f3a"
PROMPT = "PROMPT-TEXT-1c9e"
SYSTEM = "SYSTEM-TEXT-5b2d"
REPLY = "REPLY-TEXT-8e41"
TOOL_NAME = "lookup_tool_4d7a"
TOOL_TEXT = "TOOL-DESCRIPTION-9b31"
TOOL_FIELD = "tool_field_2e6c"
ERROR_TEXT = "GUEST-ERROR-TEXT-6f0d"
CUSTOMER_VALUE = "RESOURCE-LEAK-991"
CUSTOMER_SERVICE = "guest-service-3a7e"
INGEST = ("ingest-api-key", "ingest-secret-key")
STATE = simulation_measure.STATE_KEY
HOOK_MODULES = (
    "simulation_mark_bootstrap.py",
    "simulation_worker_events.py",
    "simulation_measure.py",
)

OPENAI_CALL = f"""
import os, openai

client = openai.OpenAI(api_key="sk-test", base_url=os.environ["MODEL_URL"] + "/v1")

def ask():
    out = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{{"role": "system", "content": "{SYSTEM}"}}, {{"role": "user", "content": "{PROMPT}"}}],
    )
    return out.choices[0].message.content
"""

ANTHROPIC_CALL = f"""
import os, anthropic

client = anthropic.Anthropic(api_key="sk-test", base_url=os.environ["MODEL_URL"])

def ask():
    out = client.messages.create(
        model="claude-3-5-haiku-latest", max_tokens=50, system="{SYSTEM}",
        messages=[{{"role": "user", "content": "{PROMPT}"}}],
    )
    return out.content[0].text
"""

OPENAI_TOOLS_CALL = f"""
import os, openai

client = openai.OpenAI(api_key="sk-test", base_url=os.environ["MODEL_URL"] + "/v1")

def ask():
    out = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{{"role": "user", "content": "{PROMPT}"}}],
        tools=[{{"type": "function", "function": {{
            "name": "{TOOL_NAME}", "description": "{TOOL_TEXT}",
            "parameters": {{"type": "object", "properties": {{"{TOOL_FIELD}": {{"type": "string"}}}}}},
        }}}}],
    )
    return out.choices[0].message.content
"""

ANTHROPIC_TOOLS_CALL = f"""
import os, anthropic

client = anthropic.Anthropic(api_key="sk-test", base_url=os.environ["MODEL_URL"])

def ask():
    out = client.messages.create(
        model="claude-3-5-haiku-latest", max_tokens=50,
        messages=[{{"role": "user", "content": "{PROMPT}"}}],
        tools=[{{
            "name": "{TOOL_NAME}", "description": "{TOOL_TEXT}",
            "input_schema": {{"type": "object", "properties": {{"{TOOL_FIELD}": {{"type": "string"}}}}}},
        }}],
    )
    return out.content[0].text
"""

FAILING_OPENAI_CALL = f"""
import os, openai

client = openai.OpenAI(api_key="sk-test", base_url=os.environ["MODEL_URL"] + "/fail/v1", max_retries=0)
try:
    client.chat.completions.create(
        model="gpt-4o-mini", messages=[{{"role": "user", "content": "{PROMPT}"}}],
    )
except openai.BadRequestError:
    print("refused")
"""

# fi-instrumentation 1.0, which the build keeps when the agent already has a traceAI
# instrumentor: its TraceConfig has no error setting, so the instrumentors keep error text.
OLDER_TRACE_CONFIG = """
import fi_instrumentation

class _Older(fi_instrumentation.TraceConfig):
    def __init__(self, **flags):
        if "hide_error_details" in flags:
            raise TypeError("hide_error_details")
        super().__init__(**flags)

    hide_error_details = property(lambda self: False)

fi_instrumentation.TraceConfig = _Older
"""

RAW_MODEL_REQUEST = """
import httpx

def raw_answer(request):
    return httpx.Response(200, json={"ok": True})

httpx.Client(transport=httpx.MockTransport(raw_answer)).post(
    "https://api.anthropic.com/v1/messages", json={"messages": []}
)
"""

# openai 3 and the OpenAI Agents SDK from 0.24 send through httpx2.
RAW_HTTPX2_REQUEST = RAW_MODEL_REQUEST.replace("httpx", "httpx2")

# A model API's name resolves to the stand-in on this machine, so a standard-library client
# really sends to it and nothing leaves the machine.
_STAND_IN_MODEL_HOST = """
import socket
_resolve = socket.getaddrinfo

def _stand_in(host, *args, **kwargs):
    return _resolve("127.0.0.1" if host == "api.openai.com" else host, *args, **kwargs)

socket.getaddrinfo = _stand_in
RAW_URL = "http://api.openai.com:%s/v1/chat/completions" % os.environ["MODEL_URL"].rsplit(":", 1)[1]
"""

# The model gateway a hosted agent's calls go to: a host only the platform names, resolved to the
# stand-in model API on this machine.
_STAND_IN_GATEWAY = """
import os, socket
_resolve = socket.getaddrinfo

def _stand_in(host, *args, **kwargs):
    return _resolve("127.0.0.1" if host == "gateway.internal" else host, *args, **kwargs)

socket.getaddrinfo = _stand_in
GATEWAY = "http://gateway.internal:%s" % os.environ["MODEL_URL"].rsplit(":", 1)[1]
"""

GATEWAY_OPENAI_CALL = (
    _STAND_IN_GATEWAY
    + f"""
import openai

client = openai.OpenAI(api_key="sk-test", base_url=GATEWAY + "/v1")

def ask():
    out = client.chat.completions.create(
        model="gpt-4o-mini", messages=[{{"role": "user", "content": "{PROMPT}"}}],
    )
    return out.choices[0].message.content
"""
)

RAW_GATEWAY_REQUEST = """
import httpx
httpx.post(GATEWAY + "/v1/chat/completions", json={}).raise_for_status()
"""

RAW_URLLIB_REQUEST = (
    _STAND_IN_MODEL_HOST
    + """
import urllib.request
urllib.request.urlopen(
    urllib.request.Request(RAW_URL, data=b"{}", headers={"Content-Type": "application/json"})
).read()
"""
)

RAW_REQUESTS_REQUEST = (
    _STAND_IN_MODEL_HOST
    + """
import requests
requests.post(RAW_URL, json={}).raise_for_status()
"""
)


# What the stand-in model API answers, by the path the SDK posts to.
_ANSWERS = {
    "/v1/chat/completions": {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-4o-mini-2024-07-18",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": REPLY},
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    },
    "/v1/messages": {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-3-5-haiku-20241022",
        "content": [{"type": "text", "text": REPLY}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 7},
    },
}


class _ModelHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - the http.server hook
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path = self.path.split("?", 1)[0]
        if path.startswith("/fail/"):
            # A model API that refuses the request, with the guest's text in its error.
            body = json.dumps(
                {"error": {"message": ERROR_TEXT, "type": "invalid_request_error"}}
            ).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        answer = _ANSWERS.get(path)
        body = json.dumps(answer or {}).encode()
        self.send_response(200 if answer else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


_MODEL_SERVER: list = []


def _model_url() -> str:
    """A stand-in model API on this machine, so an SDK's own transport is what it uses."""
    if not _MODEL_SERVER:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        _MODEL_SERVER.append(server)
    return f"http://127.0.0.1:{_MODEL_SERVER[0].server_port}"


class Collector:
    """An OTLP/HTTP endpoint that keeps every export it is sent."""

    def __init__(self) -> None:
        self.received: list[tuple[str, dict[str, str], bytes]] = []
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the http.server hook
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                collector.received.append(
                    (self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1/traces"

    def spans(self) -> list[dict]:
        found = []
        for _path, _headers, body in self.received:
            request = ExportTraceServiceRequest.FromString(body)
            for resource_spans in request.resource_spans:
                resource = _attributes(resource_spans.resource.attributes)
                for scope_spans in resource_spans.scope_spans:
                    for span in scope_spans.spans:
                        found.append(
                            {
                                "name": span.name,
                                "scope": scope_spans.scope.name,
                                "attributes": _attributes(span.attributes),
                                "resource": resource,
                                "status": (span.status.code, span.status.message),
                                "events": [event.name for event in span.events],
                            }
                        )
        return found

    def raw(self) -> bytes:
        return b"".join(body for _path, _headers, body in self.received)

    def close(self) -> None:
        self.server.shutdown()


def _attributes(pairs) -> dict:
    out = {}
    for pair in pairs:
        kind = pair.value.WhichOneof("value")
        out[pair.key] = getattr(pair.value, kind) if kind else None
    return out


@pytest.fixture
def collector():
    serving = Collector()
    yield serving
    serving.close()


def _world(root: Path) -> Path:
    """The world directory the sandbox writes for an exporting process."""
    world = root / "world"
    world.mkdir()
    (world / "sitecustomize.py").write_text(
        process_runtime._SIMULATION_MARK_SITECUSTOMIZE, encoding="utf-8"
    )
    source = Path(process_runtime.__file__).parent
    for name in HOOK_MODULES:
        (world / name).write_bytes((source / name).read_bytes())
    return world


def _environment(
    root: Path,
    collector: Collector,
    *,
    measure: bool = True,
    extra_path: tuple[Path, ...] = (),
    **overrides: str,
) -> dict[str, str]:
    """The environment the sandbox gives the agent when the platform asks for measuring."""
    call_file = root / "call"
    call_file.write_text(CALL, encoding="utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OTEL_", "FI_", "LANGFUSE_", "ALK_", "HARNESS_"))
    }
    env.update(
        PYTHONPATH=os.pathsep.join(
            [str(_world(root)), *(str(path) for path in extra_path)]
        ),
        OTEL_RESOURCE_ATTRIBUTES=(
            "project_name=hidden-simulation,fi.simulation.origin=simulation,"
            "fi.simulation.job_id=job-1"
        ),
        FI_SIMULATION_EXPORT="our_keys",
        FI_SIMULATION_CALL_FILE=str(call_file),
        FI_SIMULATION_INGEST_API_KEY=INGEST[0],
        FI_SIMULATION_INGEST_SECRET_KEY=INGEST[1],
        MODEL_URL=_model_url(),
    )
    if measure:
        env.update(
            FI_SIMULATION_INSTRUMENT="traceai",
            FI_SIMULATION_TRACES_ENDPOINT=collector.url,
        )
    env.update(overrides)
    return env


def _run(script: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _settled(collector: Collector, count: int, seconds: float = 5.0) -> list[dict]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and len(collector.spans()) < count:
        time.sleep(0.05)
    return collector.spans()


def _measured_scope(sdk: str) -> str:
    return simulation_measure.SDK_INSTRUMENTORS[sdk][0]


def _needs(*modules: str) -> None:
    for module in modules:
        pytest.importorskip(module)


@pytest.mark.parametrize(
    "sdk, call, model",
    [
        ("openai", OPENAI_CALL, "gpt-4o-mini"),
        ("anthropic", ANTHROPIC_CALL, "claude-3-5-haiku"),
    ],
    ids=["openai", "anthropic"],
)
def test_an_untraced_agents_model_call_is_measured_without_its_text(
    tmp_path: Path, collector: Collector, sdk: str, call: str, model: str
) -> None:
    _needs(sdk, _measured_scope(sdk))
    result = _run(call + "print(ask())", _environment(tmp_path, collector))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == REPLY
    [span] = _settled(collector, 1)
    assert span["scope"] == _measured_scope(sdk)
    attributes = span["attributes"]
    assert attributes["fi.simulator.call_execution_id"] == CALL
    assert model in str(
        attributes.get("gen_ai.request.model") or attributes.get("llm.model_name")
    )
    assert attributes["gen_ai.usage.input_tokens"] == 11
    assert attributes["gen_ai.usage.output_tokens"] == 7
    assert STATE not in attributes
    assert span["resource"]["project_name"] == "hidden-simulation"
    assert span["resource"]["fi.simulation.job_id"] == "job-1"
    # No prompt, system prompt or reply leaves the process, in any span or attribute.
    for text in (PROMPT, SYSTEM, REPLY):
        assert text.encode() not in collector.raw()
    # Sent under the agent's ingest key.
    _path, headers, _body = collector.received[0]
    assert (headers["x-api-key"], headers["x-secret-key"]) == INGEST


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_from_the_collector_never_carries_the_ingest_keys_elsewhere(
    tmp_path: Path, collector: Collector, status: int
) -> None:
    # The collector answers with a redirect; the exporter must not follow it.
    _needs("openai", "traceai_openai")
    asked: list[dict[str, str]] = []
    elsewhere: list[tuple[str, dict[str, str]]] = []

    class Elsewhere(BaseHTTPRequestHandler):
        # Any method: a 301, 302 or 303 turns the POST into a GET.
        def _record(self):
            elsewhere.append(
                (self.command, {k.lower(): v for k, v in self.headers.items()})
            )
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _record  # noqa: N815 - the http.server hooks

        def log_message(self, *_args):
            pass

    other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    target = f"http://127.0.0.1:{other.server_port}/v1/traces"

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - the http.server hook
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            asked.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(status)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/traces"
        result = _run(
            OPENAI_CALL + "print(ask())",
            _environment(tmp_path, collector, FI_SIMULATION_TRACES_ENDPOINT=endpoint),
        )
    finally:
        server.shutdown()
        other.shutdown()

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == REPLY
    # The export was tried, so the check below is not vacuous.
    assert asked
    assert (asked[0]["x-api-key"], asked[0]["x-secret-key"]) == INGEST
    # And the redirect was never followed, by any method.
    assert elsewhere == []


def test_a_measured_span_carries_only_the_simulations_resource_attributes(
    tmp_path: Path, collector: Collector
) -> None:
    # The collector stores every resource attribute with the span: the agent's own, from
    # OTEL_RESOURCE_ATTRIBUTES or OTEL_SERVICE_NAME, never ride along.
    _needs("openai", "traceai_openai")
    result = _run(
        OPENAI_CALL + "ask()",
        _environment(
            tmp_path,
            collector,
            OTEL_RESOURCE_ATTRIBUTES=(
                f"guest.secret={CUSTOMER_VALUE},project_name=hidden-simulation,"
                "fi.simulation.origin=simulation,fi.simulation.job_id=job-1"
            ),
            OTEL_SERVICE_NAME=CUSTOMER_SERVICE,
        ),
    )

    assert result.returncode == 0, result.stderr
    [span] = _settled(collector, 1)
    assert span["resource"] == {
        "project_name": "hidden-simulation",
        "fi.simulation.origin": "simulation",
        "fi.simulation.job_id": "job-1",
    }
    for text in (CUSTOMER_VALUE, CUSTOMER_SERVICE):
        assert text.encode() not in collector.raw()


def test_the_agents_own_span_limits_never_drop_the_tokens(
    tmp_path: Path, collector: Collector
) -> None:
    # The agent's OTEL_*_LIMIT settings are for its own tracing: at a limit of one
    # attribute, a measured span would keep its first and lose the model and the tokens.
    _needs("openai", "traceai_openai")
    result = _run(
        OPENAI_CALL + "ask()",
        _environment(
            tmp_path,
            collector,
            OTEL_ATTRIBUTE_COUNT_LIMIT="1",
            OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT="1",
        ),
    )

    assert result.returncode == 0, result.stderr
    [span] = _settled(collector, 1)
    attributes = span["attributes"]
    assert "gpt-4o-mini" in str(attributes.get("gen_ai.request.model"))
    assert attributes["gen_ai.usage.input_tokens"] == 11
    assert attributes["gen_ai.usage.output_tokens"] == 7
    assert attributes["fi.simulator.call_execution_id"] == CALL


def test_context_set_around_a_call_never_leaves_with_its_measured_span(
    tmp_path: Path, collector: Collector
) -> None:
    # The instrumentors copy traceAI's context onto each span: a library the agent imports
    # may set it. Only the measured attributes leave; the session, user, metadata, tags and
    # prompt template stay in the process.
    _needs("openai", "traceai_openai")
    result = _run(
        OPENAI_CALL
        + """
from fi_instrumentation import using_attributes

with using_attributes(
    session_id="CTX-SESSION-5a1",
    user_id="CTX-USER-5a1",
    metadata={"k": "CTX-METADATA-5a1"},
    tags=["CTX-TAG-5a1"],
    prompt_template="CTX-TEMPLATE-5a1",
    prompt_template_version="CTX-VERSION-5a1",
):
    ask()
""",
        _environment(tmp_path, collector),
    )

    assert result.returncode == 0, result.stderr
    [span] = _settled(collector, 1)
    assert "CTX-" not in collector.raw().decode("latin-1")
    attributes = span["attributes"]
    assert "gpt-4o-mini" in str(attributes.get("gen_ai.request.model"))
    assert attributes["gen_ai.usage.input_tokens"] == 11
    assert attributes["gen_ai.usage.output_tokens"] == 7
    assert attributes["fi.simulator.call_execution_id"] == CALL


@pytest.mark.parametrize(
    "older", [False, True], ids=["fi-instrumentation-now", "fi-instrumentation-1.0"]
)
def test_a_refused_model_call_is_measured_without_its_error_text(
    tmp_path: Path, collector: Collector, older: bool
) -> None:
    # The span still says the call failed, and for which call; the model API's error text,
    # which can quote the guest, never leaves, whatever the installed fi-instrumentation hides.
    _needs("openai", "traceai_openai")
    script = (OLDER_TRACE_CONFIG if older else "") + FAILING_OPENAI_CALL
    result = _run(script, _environment(tmp_path, collector))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "refused"
    [span] = _settled(collector, 1)
    assert span["scope"] == "traceai_openai"
    assert span["attributes"]["fi.simulator.call_execution_id"] == CALL
    assert span["status"] == (ProtoStatus.STATUS_CODE_ERROR, "")
    assert span["events"] == []
    assert ERROR_TEXT.encode() not in collector.raw()


@pytest.mark.parametrize(
    "sdk, call, model",
    [
        ("openai", OPENAI_TOOLS_CALL, "gpt-4o-mini"),
        ("anthropic", ANTHROPIC_TOOLS_CALL, "claude-3-5-haiku"),
    ],
    ids=["openai", "anthropic"],
)
def test_a_measured_call_never_carries_the_agents_tool_definitions(
    tmp_path: Path, collector: Collector, sdk: str, call: str, model: str
) -> None:
    # The instrumentors write the request's tools, which no TraceConfig flag hides: the
    # measured span still carries the model, the tokens and the call, and nothing of the tools.
    _needs(sdk, _measured_scope(sdk))
    result = _run(call + "print(ask())", _environment(tmp_path, collector))

    assert result.returncode == 0, result.stderr
    [span] = _settled(collector, 1)
    attributes = span["attributes"]
    assert attributes["fi.simulator.call_execution_id"] == CALL
    assert model in str(
        attributes.get("gen_ai.request.model") or attributes.get("llm.model_name")
    )
    assert attributes["gen_ai.usage.input_tokens"] == 11
    assert attributes["gen_ai.usage.output_tokens"] == 7
    assert not [
        name
        for name in attributes
        if name.startswith(("gen_ai.tool.definitions", "llm.tools"))
    ]
    for text in (TOOL_NAME, TOOL_TEXT, TOOL_FIELD):
        assert text.encode() not in collector.raw()


def test_nothing_is_measured_or_imported_without_the_switch(
    tmp_path: Path, collector: Collector
) -> None:
    _needs("openai")
    result = _run(
        OPENAI_CALL + "ask()\nimport sys\nprint('opentelemetry' in sys.modules)",
        _environment(tmp_path, collector, measure=False),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
    assert collector.received == []


def test_a_call_through_a_framework_and_its_sdk_is_counted_once(
    tmp_path: Path, collector: Collector
) -> None:
    """LangChain's own model span, from the framework instrumentor the sandbox also turns on,
    stays in the process: only the SDK's span is billed."""
    _needs("langchain_openai", "traceai_langchain", "traceai_openai")
    tool_trace = tmp_path / "agent-tool-calls.jsonl"
    script = (
        OPENAI_CALL
        + """
from langchain_openai import ChatOpenAI
chat = ChatOpenAI(model="gpt-4o-mini", api_key="sk-test", base_url=os.environ["MODEL_URL"] + "/v1")
print(chat.invoke([("system", "%s"), ("user", "%s")]).content)
"""
        % (SYSTEM, PROMPT)
    )
    result = _run(
        script,
        _environment(
            tmp_path,
            collector,
            ALK_OBSERVE_FRAMEWORKS="1",
            HARNESS_TOOL_TRACE=str(tool_trace),
        ),
    )

    assert result.returncode == 0, result.stderr
    # The process flushed at exit, so every span it sent is here.
    spans = collector.spans()
    assert [span["scope"] for span in spans] == ["traceai_openai"]
    assert spans[0]["attributes"]["fi.simulator.call_execution_id"] == CALL


@pytest.mark.parametrize(
    "instrument",
    [
        "OpenAIInstrumentor().instrument(tracer_provider=provider)",
        "trace.set_tracer_provider(provider)\nOpenAIInstrumentor().instrument()",
    ],
    ids=["with-its-provider", "with-no-arguments"],
)
def test_an_agent_that_instruments_the_sdk_itself_keeps_its_own_tracing(
    tmp_path: Path, collector: Collector, instrument: str
) -> None:
    _needs("traceai_openai")
    script = (
        OPENAI_CALL
        + """
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from traceai_openai import OpenAIInstrumentor
own = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(own))
"""
        + instrument
        + """
ask()
print(len(own.get_finished_spans()))
"""
    )
    result = _run(script, _environment(tmp_path, collector))

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "1"
    # Its calls are then the agent's to trace, not ours to measure: the process reads partial,
    # and the span that says so is all that reaches the sandbox.
    assert "unmeasured openai, the agent instruments it itself" in result.stderr
    [marker] = _settled(collector, 1)
    assert marker["scope"] == simulation_measure.SCOPE
    assert marker["attributes"][STATE] == "partial"
    time.sleep(0.5)
    assert len(collector.spans()) == 1


def test_an_agent_with_its_own_tracer_provider_keeps_it_and_ours_stays_out(
    tmp_path: Path, collector: Collector
) -> None:
    """An agent that traces through its own provider, as a gRPC or Langfuse setup does, still
    reads as untraced to authoring. Its exporter, which reads the standard OTLP variable, keeps
    sending where it did, and neither provider receives the other's spans."""
    _needs("traceai_openai")
    own = Collector()
    try:
        script = (
            OPENAI_CALL
            + """
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)
with trace.get_tracer("agent").start_as_current_span("agent turn"):
    ask()
provider.shutdown()
"""
        )
        result = _run(
            script,
            _environment(
                tmp_path,
                collector,
                OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=own.url,
            ),
        )

        assert result.returncode == 0, result.stderr
        assert [span["name"] for span in _settled(own, 1)] == ["agent turn"]
        assert [span["scope"] for span in _settled(collector, 1)] == ["traceai_openai"]
        # The agent's backend never receives the sandbox's ingest key.
        for _path, headers, _body in own.received:
            assert headers.get("x-api-key") != INGEST[0]
            assert headers.get("x-secret-key") != INGEST[1]
    finally:
        own.close()


def test_a_langfuse_agent_keeps_its_own_traces(
    tmp_path: Path, collector: Collector
) -> None:
    _needs("langfuse", "traceai_openai")
    langfuse = Collector()
    try:
        script = (
            OPENAI_CALL.replace(
                "import os, openai",
                "import os\nfrom langfuse.openai import openai",
            )
            + "ask()\nfrom langfuse import get_client\nget_client().flush()\n"
        )
        host = langfuse.url.rsplit("/v1/traces", 1)[0]
        result = _run(
            script,
            _environment(
                tmp_path,
                collector,
                LANGFUSE_HOST=host,
                LANGFUSE_PUBLIC_KEY="pk-lf-test",
                LANGFUSE_SECRET_KEY="sk-lf-test",
            ),
        )

        assert result.returncode == 0, result.stderr
        assert _settled(langfuse, 1), "the agent's own Langfuse traces stopped"
        assert all(span["scope"] != "traceai_openai" for span in langfuse.spans())
        assert [span["scope"] for span in _settled(collector, 1)] == ["traceai_openai"]
    finally:
        langfuse.close()


@pytest.mark.parametrize("delay", [0.0, 0.2])
def test_a_sigterm_right_after_a_reply_keeps_its_span(
    tmp_path: Path, collector: Collector, delay: float
) -> None:
    _needs("traceai_openai")
    agent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(OPENAI_CALL)
            + "print(ask(), flush=True)\nimport time\ntime.sleep(60)\n",
        ],
        env=_environment(tmp_path, collector),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert agent.stdout.readline().strip() == REPLY
        time.sleep(delay)
        agent.send_signal(signal.SIGTERM)
        assert agent.wait(timeout=10) == -signal.SIGTERM
    finally:
        if agent.poll() is None:
            agent.kill()
    assert [span["scope"] for span in collector.spans()] == ["traceai_openai"]


@pytest.mark.parametrize(
    "raw",
    [RAW_MODEL_REQUEST, RAW_HTTPX2_REQUEST, RAW_URLLIB_REQUEST, RAW_REQUESTS_REQUEST],
    ids=["httpx", "httpx2", "urllib.request", "requests"],
)
def test_a_raw_model_request_marks_its_call_partial(
    tmp_path: Path, collector: Collector, raw: str
) -> None:
    _needs("traceai_openai", *(["httpx2"] if raw is RAW_HTTPX2_REQUEST else []))
    result = _run(
        OPENAI_CALL + "ask()\n" + raw + "ask()\n",
        _environment(tmp_path, collector),
    )

    assert result.returncode == 0, result.stderr
    spans = _settled(collector, 3)
    measured = [span for span in spans if span["scope"] == "traceai_openai"]
    markers = [span for span in spans if span["scope"] == simulation_measure.SCOPE]
    assert len(measured) == 2 and len(markers) == 1
    [marker] = markers
    assert marker["attributes"][STATE] == "partial"
    assert marker["attributes"]["fi.simulator.call_execution_id"] == CALL
    # The SDK's own requests run inside its spans and mark nothing; the call after the raw
    # request is stamped.
    assert sorted(span["attributes"].get(STATE, "") for span in measured) == [
        "",
        "partial",
    ]


def test_a_raw_call_to_the_model_gateway_marks_its_call_partial(
    tmp_path: Path, collector: Collector
) -> None:
    # In a hosted run every model call goes to the gateway the platform names. The SDK's own
    # calls there are measured; a raw one beside them is not, so the call reads partial, never
    # as a lower cost.
    _needs("traceai_openai")
    result = _run(
        GATEWAY_OPENAI_CALL + "ask()\n" + RAW_GATEWAY_REQUEST + "ask()\n",
        _environment(tmp_path, collector, FI_SIMULATION_MODEL_HOSTS="gateway.internal"),
    )

    assert result.returncode == 0, result.stderr
    spans = _settled(collector, 3)
    measured = [span for span in spans if span["scope"] == "traceai_openai"]
    markers = [span for span in spans if span["scope"] == simulation_measure.SCOPE]
    assert len(measured) == 2 and len(markers) == 1
    assert markers[0]["attributes"][STATE] == "partial"
    assert markers[0]["attributes"]["fi.simulator.call_execution_id"] == CALL
    assert sorted(span["attributes"].get(STATE, "") for span in measured) == [
        "",
        "partial",
    ]


def test_a_call_whose_only_model_call_is_a_raw_gateway_request_reads_partial(
    tmp_path: Path, collector: Collector
) -> None:
    # Without the mark the call would export nothing, which the engine reads as lost spans.
    _needs("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    result = _run(
        _STAND_IN_GATEWAY + RAW_GATEWAY_REQUEST,
        _environment(tmp_path, collector, FI_SIMULATION_MODEL_HOSTS="gateway.internal"),
    )

    assert result.returncode == 0, result.stderr
    [marker] = _settled(collector, 1)
    assert marker["scope"] == simulation_measure.SCOPE
    assert marker["attributes"][STATE] == "partial"
    assert marker["attributes"]["fi.simulator.call_execution_id"] == CALL


@pytest.mark.parametrize("sdk", ["vertexai", "google.genai"])
def test_an_sdk_nothing_here_covers_marks_the_process_partial(
    tmp_path: Path, collector: Collector, sdk: str
) -> None:
    # google-genai pointed at the model gateway sends to a host the wire check does not know,
    # so only its import can say its calls go unmeasured.
    _needs("traceai_openai")
    stand_in = tmp_path / "packages"
    package = stand_in.joinpath(*sdk.split("."))
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    result = _run(
        f"import {sdk}\n" + OPENAI_CALL + "ask()\n",
        _environment(tmp_path, collector, extra_path=(stand_in,)),
    )

    assert result.returncode == 0, result.stderr
    spans = _settled(collector, 2)
    measured = [span for span in spans if span["scope"] == "traceai_openai"]
    assert [span["attributes"][STATE] for span in measured] == ["partial"]
    assert f"unmeasured {sdk}" in result.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_fork_during_measurement_leaves_both_processes_working(
    tmp_path: Path, collector: Collector
) -> None:
    env = _environment(tmp_path, collector)
    (tmp_path / "call").unlink()
    result = _run(
        """
        import os, signal, threading
        from pathlib import Path
        import simulation_measure as measure

        # The mark hook has already captured the scheduler's path. Only the child
        # will measure its call; the parent watcher must not emit a matching span.
        call_file = os.environ.pop("FI_SIMULATION_CALL_FILE")
        measure._mark_partial()
        def watchers():
            return [t for t in threading.enumerate() if t.name == "alk-simulation-measure"]

        parent_watcher, = watchers()
        parent_lock = measure._lock
        held, release = threading.Event(), threading.Event()
        def hold_lock():
            with parent_lock:
                held.set()
                release.wait()

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        assert held.wait(5)
        pid = os.fork()
        if not pid:
            signal.alarm(10)  # Bound a child blocked on the inherited lock.
            os.environ["FI_SIMULATION_CALL_FILE"] = call_file
            Path(call_file).write_text("fork-child")
            measure._mark_partial()
            child_watcher, = watchers()
            assert child_watcher is not parent_watcher
            measure._flush()
            os._exit(0)

        try:
            _, status = os.waitpid(pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0, status
            assert measure._lock is parent_lock and parent_lock.locked()
            assert watchers() == [parent_watcher]
        finally:
            release.set()
            holder.join(5)
        """,
        env,
    )
    assert result.returncode == 0, result.stderr
    assert any(
        span["attributes"].get("fi.simulator.call_execution_id") == "fork-child"
        and span["attributes"].get(STATE) == "partial"
        for span in _settled(collector, 1)
    )


def _unseen_sdk_stand_in(root: Path) -> Path:
    """An importable vertexai: an SDK nothing here covers, whose calls may go over gRPC."""
    packages = root / "packages"
    (packages / "vertexai").mkdir(parents=True)
    (packages / "vertexai" / "__init__.py").write_text("", encoding="utf-8")
    return packages


def test_each_call_after_an_unseen_sdk_was_imported_says_it_went_unmeasured(
    tmp_path: Path, collector: Collector
) -> None:
    """The agent imports an SDK nothing covers before its first call, and its calls go where
    the wire check does not look. Each call still gets its partial marker, never no span."""
    env = _environment(
        tmp_path, collector, extra_path=(_unseen_sdk_stand_in(tmp_path),)
    )
    (tmp_path / "call").unlink()  # The scheduler has not written a call yet.
    result = _run(
        """
        import os, time
        import vertexai
        for call in ("call-a", "call-b"):
            with open(os.environ["FI_SIMULATION_CALL_FILE"], "w") as handle:
                handle.write(call)
            time.sleep(1)
        """,
        env,
    )

    assert result.returncode == 0, result.stderr
    markers = _settled(collector, 2)
    assert sorted(
        marker["attributes"]["fi.simulator.call_execution_id"] for marker in markers
    ) == ["call-a", "call-b"]
    assert {marker["attributes"][STATE] for marker in markers} == {"partial"}


@pytest.mark.parametrize(
    "agent_setting",
    [{"OTEL_TRACES_SAMPLER": "always_off"}, {"OTEL_SDK_DISABLED": "true"}],
    ids=["sampler-off", "sdk-disabled"],
)
def test_the_agents_own_otel_settings_never_turn_measuring_off(
    tmp_path: Path, collector: Collector, agent_setting: dict[str, str]
) -> None:
    result = _run(
        "import vertexai\n",
        _environment(
            tmp_path,
            collector,
            extra_path=(_unseen_sdk_stand_in(tmp_path),),
            **agent_setting,
        ),
    )

    assert result.returncode == 0, result.stderr
    [marker] = _settled(collector, 1)
    assert marker["attributes"]["fi.simulator.call_execution_id"] == CALL
    assert marker["attributes"][STATE] == "partial"


def test_a_missing_instrumentor_never_stops_the_agent_and_marks_it_partial(
    tmp_path: Path, collector: Collector
) -> None:
    """The build skipped the instrumentor (a pinned version it does not fit, or Python 3.14):
    the agent starts as it would, and its call reads unmeasured, never free."""
    _needs("openai")
    missing = tmp_path / "missing"
    (missing / "traceai_openai").mkdir(parents=True)
    (missing / "traceai_openai" / "__init__.py").write_text(
        "raise ImportError('not installed')\n", encoding="utf-8"
    )
    result = _run(
        OPENAI_CALL + "print(ask())",
        _environment(tmp_path, collector, extra_path=(missing,)),
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == REPLY
    assert "unmeasured openai, its instrumentor is not installed" in result.stderr
    [marker] = _settled(collector, 1)
    assert marker["scope"] == simulation_measure.SCOPE
    assert marker["attributes"][STATE] == "partial"
    assert marker["attributes"]["fi.simulator.call_execution_id"] == CALL


@pytest.fixture
def measuring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The module, fresh, as the hook registers it, with a provider that is never made."""
    (tmp_path / "call").write_text(CALL, encoding="utf-8")
    for name, value in {
        "FI_SIMULATION_INSTRUMENT": "traceai",
        "FI_SIMULATION_TRACES_ENDPOINT": "http://127.0.0.1:9/v1/traces",
        "FI_SIMULATION_INGEST_API_KEY": INGEST[0],
        "FI_SIMULATION_INGEST_SECRET_KEY": INGEST[1],
        "FI_SIMULATION_CALL_FILE": str(tmp_path / "call"),
    }.items():
        monkeypatch.setenv(name, value)
    module = importlib.reload(simulation_measure)
    marked: list[str] = []
    monkeypatch.setattr(module, "_mark_partial", lambda: marked.append("partial"))
    monkeypatch.setattr(module, "_flush_on_sigterm", lambda: None)
    yield module, marked
    importlib.reload(simulation_measure)


def test_the_exit_flush_sends_the_span_a_reply_left_in_the_batch(
    measuring, monkeypatch: pytest.MonkeyPatch, collector: Collector
) -> None:
    """The SIGTERM handler and the exit hook both flush the provider. On opentelemetry-sdk
    1.41 and older a span processor whose force_flush returns None stops that flush before
    the batch is sent, so this runs on whatever version the environment locks."""
    module, _marked = measuring
    monkeypatch.setenv("FI_SIMULATION_TRACES_ENDPOINT", collector.url)
    # Nothing leaves on the batch's own timer: only the flush can send the span.
    monkeypatch.setattr(module, "_BATCH_DELAY_MS", 60_000)
    provider = module._provider()
    try:
        provider.get_tracer(module.SCOPE).start_span("model call").end()
        assert collector.spans() == []

        module._flush()

        assert [span["name"] for span in collector.spans()] == ["model call"]
    finally:
        provider.shutdown()


def test_an_http_client_request_to_a_model_api_marks_partial(measuring) -> None:
    module, marked = measuring

    class HTTPConnection:
        def __init__(self, host, tunnel=None):
            self.host = host
            self._tunnel_host = tunnel

        def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
            return "sent"

    module._patch_http_client(types.SimpleNamespace(HTTPConnection=HTTPConnection))

    assert (
        HTTPConnection("collector.internal").putrequest("POST", "/v1/traces") == "sent"
    )
    assert (
        HTTPConnection("proxy.internal").putrequest("GET", "http://example.com/")
        == "sent"
    )
    assert marked == []
    for connection, url in (
        (HTTPConnection("api.openai.com"), "/v1/chat/completions"),
        (HTTPConnection("my-resource.openai.azure.com"), "/openai/deployments"),
        (HTTPConnection("bedrock-runtime.us-east-1.amazonaws.com"), "/model/invoke"),
        # Through an HTTP proxy the URL names the host; through an HTTPS proxy, the tunnel.
        (HTTPConnection("proxy.internal"), "http://api.openai.com/v1/chat/completions"),
        (HTTPConnection("proxy.internal", tunnel="api.anthropic.com"), "/v1/messages"),
    ):
        assert connection.putrequest("POST", url) == "sent"
    assert marked == ["partial"] * 5


def test_an_httpx2_request_to_a_model_api_marks_partial(measuring) -> None:
    """openai 3 and the OpenAI Agents SDK from 0.24 send through httpx2, not httpx, so a raw
    model call there must be seen too. This proves only the registration and the wrapper, on
    stand-in classes; it would not notice httpx2 renaming or moving `send`. The real httpx2 is
    checked by the test below where httpx2 is installed, and with a real openai 3 call beside it
    by `test_a_raw_model_request_marks_its_call_partial[httpx2]` in sdk-smoke's clean-install
    (minimum-livekit) step "Run the raw-request measuring tests and the OpenAI instrumentor on
    openai 3"."""
    module, marked = measuring
    patches: dict = {}
    assert module.register(patches, lambda _line: None, _MARK) is True

    class Client:
        def send(self, request, **_options):
            return "sent"

    class AsyncClient:
        async def send(self, request, **_options):
            return "sent"

    patches["httpx2"](types.SimpleNamespace(Client=Client, AsyncClient=AsyncClient))

    def request(host: str, path: str):
        return types.SimpleNamespace(url=types.SimpleNamespace(host=host, path=path))

    # Our own export is never a model call.
    assert Client().send(request("127.0.0.1", "/v1/traces")) == "sent"
    assert marked == []
    assert Client().send(request("api.openai.com", "/v1/chat/completions")) == "sent"
    model_call = request("api.openai.com", "/v1/responses")
    assert asyncio.run(AsyncClient().send(model_call)) == "sent"
    assert marked == ["partial"] * 2


def test_a_request_through_the_real_httpx2_marks_partial(
    measuring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same on the real httpx2, offline through its MockTransport. Runs wherever httpx2 is
    installed, which openai 3 brings. sdk-smoke's clean-install (minimum-livekit) runs it by node
    id after installing openai 3, and that step fails if it skips."""
    httpx2 = pytest.importorskip("httpx2")
    module, marked = measuring
    patches: dict = {}
    assert module.register(patches, lambda _line: None, _MARK) is True
    # Put the real send back after the test.
    monkeypatch.setattr(httpx2.Client, "send", httpx2.Client.send)
    monkeypatch.setattr(httpx2.AsyncClient, "send", httpx2.AsyncClient.send)
    patches["httpx2"](httpx2)

    def answer(request):
        return httpx2.Response(200, json={"ok": True})

    with httpx2.Client(transport=httpx2.MockTransport(answer)) as client:
        assert client.post("http://127.0.0.1:9/v1/traces", json={}).status_code == 200
        assert marked == []
        client.post("https://api.openai.com/v1/chat/completions", json={})

    async def ask_async() -> int:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(answer)) as client:
            return (
                await client.post("https://api.openai.com/v1/responses", json={})
            ).status_code

    assert asyncio.run(ask_async()) == 200
    assert marked == ["partial"] * 2


_MARK = {"project_name": "hidden-simulation", "fi.simulation.origin": "simulation"}


def test_the_hosts_the_platform_names_are_model_hosts_and_our_export_is_not(
    measuring, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, marked = measuring
    monkeypatch.setenv("FI_SIMULATION_MODEL_HOSTS", "gateway.internal, Shared.Internal")
    monkeypatch.setenv(
        "FI_SIMULATION_TRACES_ENDPOINT", "https://shared.internal/v1/traces"
    )
    assert module.register({}, lambda _line: None, _MARK) is True

    class HTTPConnection:
        def __init__(self, host):
            self.host = host
            self._tunnel_host = None

        def putrequest(self, method, url, skip_host=False, skip_accept_encoding=False):
            return "sent"

    module._patch_http_client(types.SimpleNamespace(HTTPConnection=HTTPConnection))

    # Our own export, even to a host the gateway shares, is never a model call.
    assert HTTPConnection("shared.internal").putrequest("POST", "/v1/traces") == "sent"
    assert HTTPConnection("tools.internal").putrequest("POST", "/v1/chat") == "sent"
    assert marked == []
    assert HTTPConnection("gateway.internal").putrequest("POST", "/v1/messages")
    assert HTTPConnection("shared.internal").putrequest("POST", "/v1/chat/completions")
    assert marked == ["partial"] * 2


def test_register_needs_the_switch_the_destination_and_the_mark(
    measuring, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _marked = measuring
    lines: list[str] = []
    patches: dict = {}

    assert module.register(patches, lines.append, _MARK) is True
    assert {"openai", "anthropic", "httpx", "httpx2", "http.client", "vertexai"} <= set(
        patches
    )

    # Without the mark its spans would read as production traces: nothing is measured.
    patches = {}
    assert module.register(patches, lines.append, None) is False
    assert patches == {} and lines == ["failed"]

    monkeypatch.delenv("FI_SIMULATION_TRACES_ENDPOINT")
    assert module.register(patches, lines.append, _MARK) is False
    assert patches == {} and lines == ["failed", "failed"]

    monkeypatch.setenv("FI_SIMULATION_INSTRUMENT", "other")
    assert module.register({}, lines.append, _MARK) is False
    assert lines == ["failed", "failed"]


def test_current_call_extracts_only_call_execution_id_when_attempt_line_is_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    call_file = tmp_path / "call"
    call_file.write_text("call-1\n2\n", encoding="utf-8")
    monkeypatch.setenv("FI_SIMULATION_CALL_FILE", str(call_file))

    assert simulation_measure._current_call() == "call-1"



def test_already_imported_instrumentor_marks_partial(
    measuring, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    module, marked = measuring
    lines: list[str] = []
    module.register({}, lines.append, _MARK)

    fake_sdk = types.ModuleType("openai")
    fake_inst_mod = types.ModuleType("traceai_openai")
    monkeypatch.setitem(sys.modules, "traceai_openai", fake_inst_mod)

    module._instrument_sdk(fake_sdk, ("traceai_openai", "OpenAIInstrumentor"))

    assert marked == ["partial"]
    assert any("already imported" in line for line in lines)


def test_already_instrumented_sdk_marks_partial(
    measuring, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types

    module, marked = measuring
    lines: list[str] = []
    module.register({}, lines.append, _MARK)

    class _AlreadyOn:
        is_instrumented_by_opentelemetry = True

    fake_inst_mod = types.ModuleType("fake_traceai_already_on")
    fake_inst_mod.FakeInstrumentor = _AlreadyOn  # type: ignore[attr-defined]
    monkeypatch.delitem(sys.modules, "fake_traceai_already_on", raising=False)
    monkeypatch.setattr(
        module.importlib,
        "import_module",
        lambda name: fake_inst_mod if name == "fake_traceai_already_on" else importlib.import_module(name),
    )
    monkeypatch.setattr(module, "_hidden_content", lambda: object())

    fake_sdk = types.ModuleType("openai")
    module._instrument_sdk(fake_sdk, ("fake_traceai_already_on", "FakeInstrumentor"))

    assert marked == ["partial"]
    assert any("already instrumented" in line for line in lines)


def test_failed_export_and_full_span_queue_mark_partial_once(
    measuring, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opentelemetry.sdk.trace.export import SpanExportResult

    module, marked = measuring
    lines: list[str] = []
    module.register({}, lines.append, _MARK)

    provider = module._provider()
    processors = provider._active_span_processor._span_processors
    batch_proc = next(
        p for p in processors if hasattr(p, "_tracked_max_queue_size")
    )
    wrapped_exporter = getattr(batch_proc, "span_exporter", None) or getattr(
        getattr(batch_proc, "_batch_processor", None), "_exporter", None
    )
    assert wrapped_exporter is not None

    # 1. Non-SUCCESS export result marks partial once (no recursion on repeated failures).
    monkeypatch.setattr(
        wrapped_exporter._exporter,
        "export",
        lambda _spans: SpanExportResult.FAILURE,
    )
    assert wrapped_exporter.export([]) is SpanExportResult.FAILURE
    assert wrapped_exporter.export([]) is SpanExportResult.FAILURE
    assert marked == ["partial"]
    assert any("export failed" in line for line in lines)

    # 2. Full BatchSpanProcessor queue dropping a span also marks partial.
    marked.clear()
    lines.clear()
    module._state["partial"] = False
    monkeypatch.setattr(batch_proc, "_tracked_max_queue_size", 0)
    span = provider.get_tracer("test").start_span("overflow")
    span.end()
    assert marked == ["partial"]
    assert any("queue overflowed" in line for line in lines)
