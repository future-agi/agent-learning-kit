"""The evals OpenAI instrumentor against the installed openai, through a local stub of the API.

It patches `openai.resources` classes by name, so this runs on whatever openai CI installs: the
clean-install job gets openai 3, and the minimum-LiveKit step openai 2.
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

openai = pytest.importorskip("openai")
pytest.importorskip("opentelemetry.sdk.trace")

from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from fi.evals.otel.instrumentors.openai import OpenAIInstrumentor  # noqa: E402

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "stub-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hello"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}


class _Stub(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps(COMPLETION).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        return


@pytest.fixture
def stub_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()


def test_chat_calls_are_traced_and_uninstrument_restores_the_client(stub_url) -> None:
    from openai.resources.chat import completions

    original_sync = completions.Completions.create
    original_async = completions.AsyncCompletions.create
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor = OpenAIInstrumentor()
    instrumentor._tracer = provider.get_tracer("test")
    instrumentor.instrument()
    try:
        assert instrumentor.is_instrumented
        assert completions.Completions.create is not original_sync
        messages = [{"role": "user", "content": "hi"}]
        client = openai.OpenAI(api_key="placeholder-not-a-key", base_url=stub_url)
        reply = client.chat.completions.create(model="stub-model", messages=messages)
        assert reply.choices[0].message.content == "hello"

        async def ask_async():
            async with openai.AsyncOpenAI(
                api_key="placeholder-not-a-key", base_url=stub_url
            ) as async_client:
                return await async_client.chat.completions.create(
                    model="stub-model", messages=messages
                )

        assert asyncio.run(ask_async()).choices[0].message.content == "hello"
    finally:
        instrumentor.uninstrument()

    assert completions.Completions.create is original_sync
    assert completions.AsyncCompletions.create is original_async
    spans = exporter.get_finished_spans()
    assert len(spans) == 2, [span.name for span in spans]
    assert all(
        span.attributes.get("gen_ai.request.model") == "stub-model" for span in spans
    )


# Content policy: TraceConfig.content governs the prompt and completion attributes on
# exported spans. Provider calls are replaced by in-process fakes; nothing leaves the process.

from types import SimpleNamespace  # noqa: E402

from fi.evals.otel.config import ContentConfig, TraceConfig  # noqa: E402
from fi.evals.otel.content_policy import (  # noqa: E402
    get_content_policy,
    reset_content_policy,
    set_content_policy,
)
from fi.evals.otel.instrumentors.anthropic import AnthropicInstrumentor  # noqa: E402
from fi.evals.otel.instrumentors.base import BaseInstrumentor  # noqa: E402

PROMPT = "gen_ai.prompt.0.content"
COMPLETION_ATTR = "gen_ai.completion.0.content"
EMAIL = "jane.doe@example.com"
PHONE = "555-867-5309"
SSN = "123-45-6789"
ACCOUNT = "acct-123456"
ACCOUNT_PATTERN = r"acct-\d{6}"


@pytest.fixture
def publish_policy():
    reset_content_policy()
    yield set_content_policy
    reset_content_policy()


def _export_to_memory(instrumentor):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor._tracer = provider.get_tracer("test")
    return exporter


def _chat_response(text):
    message = SimpleNamespace(role="assistant", content=text)
    choice = SimpleNamespace(finish_reason="stop", message=message)
    return SimpleNamespace(model="stub-model", id="chatcmpl-1", usage=None, choices=[choice])


def _run_chat(instrumentor, messages, reply, is_async=False):
    def create(_self, **kwargs):
        return _chat_response(reply)

    async def create_async(_self, **kwargs):
        return _chat_response(reply)

    wrapped = instrumentor._wrap_chat_create(
        create_async if is_async else create, is_async=is_async
    )
    result = wrapped(None, model="stub-model", messages=messages)
    if is_async:
        asyncio.run(result)


def _only_span(exporter):
    (span,) = exporter.get_finished_spans()
    return span.attributes


async def _agen(items):
    for item in items:
        yield item


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_policy_redacts_pii_and_patterns_in_exported_chat_spans(publish_policy, is_async):
    publish_policy(ContentConfig(redact_pii=True, redact_patterns=[ACCOUNT_PATTERN]))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    messages = [
        {"role": "user", "content": f"call me on {PHONE} about {ACCOUNT}"},
        {"role": "tool", "content": f"lookup returned {EMAIL}"},
    ]
    _run_chat(instrumentor, messages, f"sent to {EMAIL}, ssn {SSN}, {PHONE}", is_async)

    attrs = _only_span(exporter)
    assert attrs[PROMPT] == (
        "[user]: call me on [REDACTED] about [REDACTED]\n[tool]: lookup returned [REDACTED]"
    )
    assert attrs[COMPLETION_ATTR] == "sent to [REDACTED], ssn [REDACTED], [REDACTED]"
    assert attrs["gen_ai.completion.0.role"] == "assistant"


def test_capture_flags_follow_the_policy_unless_set_explicitly(publish_policy):
    from fi.evals.otel.instrumentors import get_manager

    publish_policy(ContentConfig(capture_prompts=False, capture_completions=False))
    managed = get_manager().get("openai")
    assert managed._capture_prompts is None and managed._capture_completions is None

    inheriting = OpenAIInstrumentor()
    exporter = _export_to_memory(inheriting)
    _run_chat(inheriting, [{"role": "user", "content": "hi"}], "hello")
    attrs = _only_span(exporter)
    assert PROMPT not in attrs and COMPLETION_ATTR not in attrs
    assert attrs["gen_ai.request.model"] == "stub-model"

    explicit = OpenAIInstrumentor(capture_prompts=True, capture_completions=True)
    exporter = _export_to_memory(explicit)
    _run_chat(explicit, [{"role": "user", "content": "hi"}], "hello")
    attrs = _only_span(exporter)
    assert attrs[PROMPT] == "[user]: hi" and attrs[COMPLETION_ATTR] == "hello"


def test_max_content_length_truncates_after_redaction(publish_policy):
    publish_policy(ContentConfig(redact_pii=True, max_content_length=20))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    # The raw email straddles the 20-character limit of the formatted prompt.
    _run_chat(
        instrumentor,
        [{"role": "user", "content": f"xxxxxx {EMAIL}"}],
        f"ok {EMAIL} {'y' * 30}",
    )

    attrs = _only_span(exporter)
    assert attrs[PROMPT] == "[user]: xxxxxx [REDA"
    assert attrs[COMPLETION_ATTR] == "ok [REDACTED] yyyyyy"


def test_setup_tracing_publishes_the_production_policy(publish_policy, monkeypatch):
    from opentelemetry import trace

    from fi.evals.otel.tracer import setup_tracing, shutdown_tracing

    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)
    config = TraceConfig.production(service_name="svc", otlp_endpoint="localhost:4317")
    config.exporters = []
    config.processors = []
    config.evaluation.enabled = False
    config.cost.enabled = False
    setup_tracing(config)
    try:
        assert get_content_policy() is config.content
        instrumentor = OpenAIInstrumentor()
        exporter = _export_to_memory(instrumentor)
        _run_chat(
            instrumentor,
            [{"role": "user", "content": f"{EMAIL} {PHONE} {SSN}"}],
            f"{SSN} {EMAIL}",
        )
        attrs = _only_span(exporter)
        assert attrs[PROMPT] == "[user]: [REDACTED] [REDACTED] [REDACTED]"
        assert attrs[COMPLETION_ATTR] == "[REDACTED] [REDACTED]"
    finally:
        shutdown_tracing()
    assert get_content_policy() is None


@pytest.mark.parametrize("policy", ["unset", "development"])
def test_raw_content_is_kept_without_a_redacting_policy(publish_policy, policy):
    if policy == "development":
        publish_policy(TraceConfig.development().content)
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    _run_chat(instrumentor, [{"role": "user", "content": EMAIL}], EMAIL)

    attrs = _only_span(exporter)
    assert attrs[PROMPT] == f"[user]: {EMAIL}"
    assert attrs[COMPLETION_ATTR] == EMAIL


def test_embeddings_and_legacy_completions_are_redacted(publish_policy):
    publish_policy(ContentConfig(redact_pii=True))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)

    def embed(_self, **kwargs):
        return SimpleNamespace(usage=None)

    async def embed_async(_self, **kwargs):
        return SimpleNamespace(usage=None)

    def complete(_self, **kwargs):
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(text=f"reply {SSN}")])

    instrumentor._wrap_embeddings_create(embed, is_async=False)(
        None, model="m", input=[f"a {EMAIL}", "b"]
    )
    asyncio.run(
        instrumentor._wrap_embeddings_create(embed_async, is_async=True)(
            None, model="m", input=f"c {PHONE}"
        )
    )
    instrumentor._wrap_completions_create(complete, is_async=False)(
        None, model="m", prompt=f"d {EMAIL}"
    )

    spans = exporter.get_finished_spans()
    assert [span.attributes[PROMPT] for span in spans] == [
        "a [REDACTED] b",
        "c [REDACTED]",
        "d [REDACTED]",
    ]
    assert spans[2].attributes[COMPLETION_ATTR] == "reply [REDACTED]"


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_anthropic_prompt_system_and_completion_are_redacted(publish_policy, is_async):
    publish_policy(ContentConfig(redact_pii=True))
    instrumentor = AnthropicInstrumentor()
    exporter = _export_to_memory(instrumentor)
    block = SimpleNamespace(type="text", text=f"mail {EMAIL}")
    response = SimpleNamespace(
        model="m", id="msg_1", usage=None, stop_reason="end_turn", content=[block]
    )

    def create(_self, **kwargs):
        return response

    async def create_async(_self, **kwargs):
        return response

    wrapped = instrumentor._wrap_messages_create(
        create_async if is_async else create, is_async=is_async
    )
    result = wrapped(
        None,
        model="m",
        system=f"ssn {SSN}",
        messages=[{"role": "user", "content": [{"type": "text", "text": f"call {PHONE}"}]}],
    )
    if is_async:
        asyncio.run(result)

    attrs = _only_span(exporter)
    assert attrs[PROMPT] == "[system]: ssn [REDACTED]\n[user]: call [REDACTED]"
    assert attrs[COMPLETION_ATTR] == "mail [REDACTED]"


class _CustomInstrumentor(BaseInstrumentor):
    def instrument(self, **kwargs) -> None:
        return None

    def uninstrument(self, **kwargs) -> None:
        return None


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_base_wrappers_redact_input_and_output(publish_policy, is_async):
    publish_policy(ContentConfig(redact_patterns=[ACCOUNT_PATTERN]))
    instrumentor = _CustomInstrumentor()
    exporter = _export_to_memory(instrumentor)

    def generate(prompt):
        return f"done for {ACCOUNT}"

    async def generate_async(prompt):
        return f"done for {ACCOUNT}"

    wrap = instrumentor.wrap_async_method if is_async else instrumentor.wrap_method
    wrapped = wrap(
        generate_async if is_async else generate,
        "custom.generate",
        extract_input=lambda args, kwargs: kwargs["prompt"],
        extract_output=lambda result: result,
    )
    result = wrapped(prompt=f"look up {ACCOUNT}")
    if is_async:
        result = asyncio.run(result)

    assert result == f"done for {ACCOUNT}"
    attrs = _only_span(exporter)
    assert attrs[PROMPT] == "look up [REDACTED]"
    assert attrs[COMPLETION_ATTR] == "done for [REDACTED]"


@pytest.mark.parametrize(
    "provider,is_async",
    [("openai", False), ("openai", True), ("anthropic", False), ("anthropic", True)],
    ids=["openai-sync", "openai-async", "anthropic-sync", "anthropic-async"],
)
def test_stream_finalize_redacts_the_completion(publish_policy, provider, is_async):
    from fi.evals.otel.instrumentors import anthropic as anthropic_module
    from fi.evals.otel.instrumentors import openai as openai_module

    publish_policy(ContentConfig(redact_pii=True))
    # The email is split across chunks, so only the joined text matches.
    parts = ["write to ", "jane.doe@", "example.com", " or ", PHONE]
    if provider == "openai":
        instrumentor = OpenAIInstrumentor()
        wrapper_cls = openai_module._AsyncStreamWrapper if is_async else openai_module._StreamWrapper
        items = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=p))], usage=None)
            for p in parts
        ]
    else:
        instrumentor = AnthropicInstrumentor()
        wrapper_cls = (
            anthropic_module._AnthropicAsyncStreamWrapper
            if is_async
            else anthropic_module._AnthropicStreamWrapper
        )
        items = [
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(text=p))
            for p in parts
        ]
    exporter = _export_to_memory(instrumentor)
    span = instrumentor.get_tracer().start_span("stream")
    if is_async:

        async def drain():
            return [item async for item in wrapper_cls(_agen(items), span, instrumentor)]

        received = asyncio.run(drain())
    else:
        received = list(wrapper_cls(iter(items), span, instrumentor))
    span.end()

    assert received == items
    assert _only_span(exporter)[COMPLETION_ATTR] == "write to [REDACTED] or [REDACTED]"
