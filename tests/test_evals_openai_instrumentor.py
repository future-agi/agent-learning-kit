"""The evals OpenAI instrumentor against the installed openai, through a local stub of the API.

It patches `openai.resources` classes by name, so this runs on whatever openai CI installs: the
clean-install job gets openai 3, and the minimum-LiveKit step openai 2.

The streaming evaluator's safety preset is also checked here, after the instrumentor test.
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
from fi.evals.streaming import (  # noqa: E402
    ChunkResult,
    EarlyStopPolicy,
    EarlyStopReason,
    StreamingConfig,
    StreamingEvaluator,
    StreamingState,
    create_pattern_scorer,
)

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
        assert get_content_policy() == config.content
        assert get_content_policy() is not config.content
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


def _anthropic_reply():
    return SimpleNamespace(model="m", id="msg_1", usage=None, stop_reason="end_turn", content=[])


GUARDED = f"call {PHONE} or mail {EMAIL}"


@pytest.mark.parametrize(
    "content,rail,expected",
    [
        ("production", "input", "call [REDACTED] or mail [REDACTED]"),
        ("production", "output", "call [REDACTED] or mail [REDACTED]"),
        ("production", "retrieval", "call [REDACTED] or mail [REDACTED]"),
        (ContentConfig(capture_prompts=False), "input", None),
        (ContentConfig(capture_prompts=False), "retrieval", None),
        (ContentConfig(capture_completions=False), "output", None),
    ],
    ids=["prod-input", "prod-output", "prod-retrieval", "no-prompts-input",
         "no-prompts-retrieval", "no-completions-output"],
)
def test_guardrail_spans_follow_the_policy(publish_policy, monkeypatch, content, rail, expected):
    guardrails_base = pytest.importorskip("fi.evals.guardrails.base")
    from opentelemetry import trace

    from fi.evals.guardrails.config import RailType
    from fi.evals.otel import enrichment

    if content == "production":
        content = TraceConfig.production(service_name="svc", otlp_endpoint="localhost:4317").content
    publish_policy(content)
    monkeypatch.setattr(enrichment, "_auto_enrichment_enabled", True)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    @guardrails_base._trace_guardrail
    def screen(_self, content, rail_type, **kwargs):
        return SimpleNamespace(passed=True, blocked_categories=[], total_latency_ms=1.0)

    screen(None, GUARDED, RailType(rail))

    (span,) = exporter.get_finished_spans()
    assert span.name == f"guardrail.screen_{rail}"
    assert span.attributes.get("gen_ai.input.messages") == expected


@pytest.mark.parametrize(
    "settings,match",
    [
        ({"pii_types": ["credit_card"]}, "Unsupported pii_types"),
        ({"redact_patterns": ["("]}, "Invalid redact pattern"),
        ({"redact_patterns": [123]}, "Redact patterns must be str, got int"),
        ({"redact_patterns": [rb"acct-\d{6}"]}, "Redact patterns must be str, got bytes"),
        ({"redact_patterns": "acct"}, "redact_patterns must be a list of strings"),
        ({"redact_patterns": b"acct"}, "redact_patterns must be a list of strings"),
        ({"pii_types": "email"}, "pii_types must be a list of strings"),
        ({"pii_types": b"email"}, "pii_types must be a list of strings"),
        ({"max_content_length": 0}, "max_content_length must be a positive integer"),
        ({"max_content_length": -1}, "max_content_length must be a positive integer"),
        ({"max_content_length": True}, "max_content_length must be a positive integer"),
        ({"capture_prompts": "false"}, "capture_prompts must be a bool"),
        ({"capture_completions": 0}, "capture_completions must be a bool"),
        ({"redact_pii": "yes"}, "redact_pii must be a bool"),
        ({"redact_pii": None}, "redact_pii must be a bool"),
    ],
    ids=["pii-type", "bad-regex", "int-pattern", "bytes-pattern", "bare-string", "bare-bytes",
         "bare-string-pii", "bytes-pii", "length-0", "length-negative", "length-bool",
         "str-capture-prompts", "int-capture-completions", "str-redact-pii", "none-redact-pii"],
)
def test_content_config_refuses_unsafe_settings(settings, match):
    with pytest.raises(ValueError, match=match):
        ContentConfig(**settings)


def test_setup_tracing_refuses_content_changed_after_construction(publish_policy, monkeypatch):
    from opentelemetry import trace

    from fi.evals.otel.tracer import setup_tracing

    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)
    config = TraceConfig.production(service_name="svc", otlp_endpoint="localhost:4317")
    config.exporters = []
    config.processors = []
    config.evaluation.enabled = False
    config.cost.enabled = False
    config.content.redact_patterns = [rb"acct-\d{6}"]
    with pytest.raises(ValueError):
        setup_tracing(config)
    assert get_content_policy() is None


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_failing_redaction_drops_the_content_not_the_call(publish_policy, is_async):
    content = ContentConfig(redact_patterns=[ACCOUNT_PATTERN])
    content.redact_patterns = [rb"acct-\d{6}"]  # changed after validation
    publish_policy(content)
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    _run_chat(instrumentor, [{"role": "user", "content": f"about {ACCOUNT}"}], f"done {ACCOUNT}", is_async)

    attrs = _only_span(exporter)
    assert PROMPT not in attrs and COMPLETION_ATTR not in attrs
    assert attrs["gen_ai.request.model"] == "stub-model"


def test_list_content_is_redacted_as_its_text(publish_policy):
    # In a repr the newline is a backslash and an "n", which the pattern does not match.
    publish_policy(ContentConfig(redact_pii=True, redact_patterns=[r"secret:\s+\w+"]))
    parts = [
        {"type": "text", "text": "hello"},
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        {"type": "text", "text": "secret:\nabc"},
    ]
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    _run_chat(instrumentor, [{"role": "user", "content": parts}], "ok")
    assert _only_span(exporter)[PROMPT] == "[user]: hello\n[REDACTED]"

    instrumentor = AnthropicInstrumentor()
    exporter = _export_to_memory(instrumentor)
    instrumentor._wrap_messages_create(lambda _self, **kwargs: _anthropic_reply(), is_async=False)(
        None,
        model="m",
        system=[{"type": "text", "text": "secret:\tabc"}, {"type": "text", "text": f"ssn {SSN}"}],
        messages=[{"role": "user", "content": parts}],
    )
    assert _only_span(exporter)[PROMPT] == (
        "[system]: [REDACTED]\nssn [REDACTED]\n[user]: hello\n[REDACTED]"
    )


@pytest.mark.parametrize("capture", [False, True], ids=["capture-off", "capture-on"])
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_generator_messages_still_reach_the_client(publish_policy, provider, capture):
    publish_policy(ContentConfig(capture_prompts=capture))
    messages = [{"role": "user", "content": "hi"}]
    sent = []

    def create(_self, **kwargs):
        sent.extend(kwargs["messages"])
        return _chat_response("hello") if provider == "openai" else _anthropic_reply()

    if provider == "openai":
        instrumentor = OpenAIInstrumentor()
        wrapped = instrumentor._wrap_chat_create(create, is_async=False)
    else:
        instrumentor = AnthropicInstrumentor()
        wrapped = instrumentor._wrap_messages_create(create, is_async=False)
    exporter = _export_to_memory(instrumentor)
    wrapped(None, model="m", messages=(message for message in messages))

    assert sent == messages
    assert _only_span(exporter).get(PROMPT) == ("[user]: hi" if capture else None)


@pytest.mark.parametrize("limit", [20, 5000])
def test_patterns_see_a_bounded_window_of_long_content(publish_policy, monkeypatch, limit):
    from fi.evals.otel import content_policy

    publish_policy(ContentConfig(redact_patterns=[ACCOUNT_PATTERN], max_content_length=limit))
    policy, (pattern,) = content_policy._state
    seen = []

    class _Spy:
        def sub(self, repl, text):
            seen.append(len(text))
            return pattern.sub(repl, text)

    monkeypatch.setattr(content_policy, "_state", (policy, [_Spy()]))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    _run_chat(instrumentor, [{"role": "user", "content": f"{ACCOUNT} {'x' * 100_000}"}], "ok")

    # The margin is 1024 characters, or the limit when that is larger.
    assert _only_span(exporter)[PROMPT] == f"[user]: [REDACTED] {'x' * 100_000}"[:limit]
    assert seen and max(seen) == limit + max(content_policy._MARGIN, limit)


def test_a_match_cut_at_the_pattern_window_is_not_exported(publish_policy):
    # The y-run collapses to [REDACTED], which would pull the cut "acct-1" inside the limit.
    publish_policy(ContentConfig(redact_patterns=[r"y{100,}", ACCOUNT_PATTERN], max_content_length=100))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    _run_chat(instrumentor, [{"role": "user", "content": f"{'y' * 1110}{ACCOUNT}{'z' * 5000}"}], "ok")

    attrs = _only_span(exporter)
    assert PROMPT not in attrs
    assert attrs[COMPLETION_ATTR] == "ok"


def test_evaluation_explanation_follows_the_completion_policy(publish_policy, monkeypatch):
    from fi.evals.otel import enrichment

    monkeypatch.setattr(enrichment, "_auto_enrichment_enabled", True)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    for content in (ContentConfig(redact_pii=True), ContentConfig(capture_completions=False)):
        publish_policy(content)
        span = tracer.start_span("eval")
        assert enrichment.enrich_span_with_evaluation(
            "relevance", 0.5, reason=f"quotes {EMAIL}", span=span
        )
        span.end()

    redacted, omitted = exporter.get_finished_spans()
    assert redacted.attributes["gen_ai.evaluation.explanation"] == "quotes [REDACTED]"
    assert "gen_ai.evaluation.explanation" not in omitted.attributes


def test_one_shot_pattern_and_pii_iterables_are_kept_and_redact(publish_policy):
    content = ContentConfig(
        redact_pii=True,
        redact_patterns=(pattern for pattern in [ACCOUNT_PATTERN]),
        pii_types=(pii for pii in ["email"]),
    )
    content.validate()  # setup_tracing checks again; the first check must not use them up
    assert content.redact_patterns == [ACCOUNT_PATTERN] and content.pii_types == ["email"]
    publish_policy(content)
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    _run_chat(instrumentor, [{"role": "user", "content": f"{ACCOUNT} {EMAIL}"}], f"{EMAIL} {PHONE}")

    attrs = _only_span(exporter)
    assert attrs[PROMPT] == "[user]: [REDACTED] [REDACTED]"
    assert attrs[COMPLETION_ATTR] == f"[REDACTED] {PHONE}"


def test_setup_tracing_keeps_a_snapshot_of_the_content_settings(publish_policy, monkeypatch):
    from opentelemetry import trace

    from fi.evals.otel.tracer import setup_tracing, shutdown_tracing

    monkeypatch.setattr(trace, "set_tracer_provider", lambda provider: None)
    config = TraceConfig.production(service_name="svc", otlp_endpoint="localhost:4317")
    config.content = ContentConfig(redact_patterns=[ACCOUNT_PATTERN], max_content_length=30)
    config.exporters = []
    config.processors = []
    config.evaluation.enabled = False
    config.cost.enabled = False
    setup_tracing(config)
    try:
        config.content.max_content_length = -1
        config.content.capture_prompts = False
        config.content.capture_completions = False
        config.content.redact_patterns.clear()
        instrumentor = OpenAIInstrumentor()
        exporter = _export_to_memory(instrumentor)
        _run_chat(
            instrumentor,
            [{"role": "user", "content": f"about {ACCOUNT} {'x' * 50}"}],
            f"done {ACCOUNT}",
        )
        attrs = _only_span(exporter)
        assert attrs[PROMPT] == f"[user]: about [REDACTED] {'x' * 50}"[:30]
        assert attrs[COMPLETION_ATTR] == "done [REDACTED]"
    finally:
        shutdown_tracing()


@pytest.mark.parametrize("limit", [0, -1, True, "10"], ids=["zero", "negative", "bool", "str"])
def test_content_is_omitted_when_the_limit_is_not_a_positive_int(publish_policy, caplog, limit):
    import logging

    content = ContentConfig()
    content.max_content_length = limit  # changed after validation
    publish_policy(content)
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    with caplog.at_level(logging.WARNING, logger="fi.evals.otel.content_policy"):
        _run_chat(instrumentor, [{"role": "user", "content": "hi"}], "hello")

    attrs = _only_span(exporter)
    assert PROMPT not in attrs and COMPLETION_ATTR not in attrs
    assert attrs["gen_ai.request.model"] == "stub-model"
    assert "max_content_length is not a positive integer, prompt omitted" in caplog.text
    assert "max_content_length is not a positive integer, completion omitted" in caplog.text


def test_llm_processor_omits_content_when_redaction_fails_or_leaves_nothing(caplog):
    import logging
    import re

    from fi.evals.otel.processors.llm import LLMSpanProcessor

    processor = LLMSpanProcessor(redact_patterns=[r"y{100,}"], max_content_length=100)
    # The completion's window is all y-run, so only the truncation suffix would be left.
    attrs = processor._extract_llm_attributes(
        {"llm.prompt": f"see {'y' * 200}", "llm.completion": f"{'y' * 2000}{'z' * 5000}"}
    )
    assert attrs["gen_ai.input.messages"] == "see [REDACTED]"
    assert "gen_ai.output.messages" not in attrs

    failing = LLMSpanProcessor()
    failing._compiled_patterns = [re.compile(rb"acct-\d{6}")]
    with caplog.at_level(logging.WARNING, logger="fi.evals.otel.processors.llm"):
        attrs = failing._extract_llm_attributes(
            {"llm.prompt": f"about {ACCOUNT}", "llm.completion": f"done {ACCOUNT}"}
        )
    assert "gen_ai.input.messages" not in attrs and "gen_ai.output.messages" not in attrs
    assert "TypeError" in caplog.text and ACCOUNT not in caplog.text


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_object_messages_are_redacted_as_their_text(publish_policy, provider):
    # In str(message) the newline is a backslash and an "n", which the pattern does not match.
    publish_policy(ContentConfig(redact_patterns=[r"secret:\s+\w+"]))
    message = SimpleNamespace(role="user", content="secret:\nabc")
    if provider == "openai":
        instrumentor = OpenAIInstrumentor()
        exporter = _export_to_memory(instrumentor)
        _run_chat(instrumentor, [message], "ok")
    else:
        instrumentor = AnthropicInstrumentor()
        exporter = _export_to_memory(instrumentor)
        instrumentor._wrap_messages_create(lambda _self, **kwargs: _anthropic_reply(), is_async=False)(
            None, model="m", messages=[message]
        )

    assert _only_span(exporter)[PROMPT] == "[user]: [REDACTED]"


def test_evaluation_attributes_follow_the_completion_policy(publish_policy):
    from fi.evals.otel.conventions import create_evaluation_attributes

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    for content in (ContentConfig(redact_pii=True), ContentConfig(capture_completions=False)):
        publish_policy(content)
        span = tracer.start_span("eval")
        span.set_attributes(create_evaluation_attributes("relevance", 0.5, reason=f"quotes {EMAIL}"))
        span.end()

    redacted, omitted = exporter.get_finished_spans()
    assert redacted.attributes["gen_ai.evaluation.explanation"] == "quotes [REDACTED]"
    assert "gen_ai.evaluation.explanation" not in omitted.attributes
    assert omitted.attributes["gen_ai.evaluation.score.value"] == 0.5


@pytest.mark.parametrize("container", [list, tuple], ids=["list", "tuple"])
@pytest.mark.parametrize("endpoint", ["completions", "embeddings", "embeddings-async"])
def test_prompt_batches_are_redacted_as_their_text(publish_policy, endpoint, container):
    # In a repr the newline is a backslash and an "n", which the pattern does not match.
    publish_policy(ContentConfig(redact_patterns=[r"secret:\s+\w+"]))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    batch = container(["secret:\nabc"])

    def create(_self, **kwargs):
        return SimpleNamespace(usage=None, choices=[])

    async def create_async(_self, **kwargs):
        return SimpleNamespace(usage=None)

    if endpoint == "completions":
        instrumentor._wrap_completions_create(create, is_async=False)(None, model="m", prompt=batch)
    elif endpoint == "embeddings":
        instrumentor._wrap_embeddings_create(create, is_async=False)(None, model="m", input=batch)
    else:
        asyncio.run(
            instrumentor._wrap_embeddings_create(create_async, is_async=True)(
                None, model="m", input=batch
            )
        )

    assert _only_span(exporter)[PROMPT] == "[REDACTED]"


@pytest.mark.parametrize("limit", [-5, 0, True], ids=["negative", "zero", "bool"])
def test_llm_processor_omits_content_when_the_limit_is_not_a_positive_int(caplog, limit):
    import logging

    from fi.evals.otel.processors.llm import LLMSpanProcessor

    processor = LLMSpanProcessor(max_content_length=limit)
    with caplog.at_level(logging.WARNING, logger="fi.evals.otel.processors.llm"):
        attrs = processor._extract_llm_attributes(
            {"llm.prompt": "hello there", "llm.completion": "general reply"}
        )
    assert "gen_ai.input.messages" not in attrs and "gen_ai.output.messages" not in attrs
    assert "max_content_length is not a positive integer, content omitted" in caplog.text


def test_llm_processor_reads_list_message_content_as_text():
    from fi.evals.otel.processors.llm import LLMSpanProcessor

    # In a repr the newline is a backslash and an "n", which the pattern does not match.
    processor = LLMSpanProcessor(redact_patterns=[r"secret:\s+\w+"])
    messages = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [{"type": "text", "text": "secret:\nabc"}]},
    ]
    attrs = processor._extract_llm_attributes({"llm.messages": json.dumps(messages)})
    assert attrs["gen_ai.input.messages"] == "be brief\n[REDACTED]"

    choices = [{"message": {"role": "assistant", "content": [{"type": "text", "text": "secret:\nabc"}]}}]
    attrs = processor._extract_llm_attributes({"llm.choices": json.dumps(choices)})
    assert attrs["gen_ai.output.messages"] == "[REDACTED]"
    attrs = processor._extract_llm_attributes({"llm.completion": ("secret:\nabc",)})
    assert attrs["gen_ai.output.messages"] == "[REDACTED]"


def test_evaluation_log_has_metric_and_score_but_not_the_reason(caplog):
    import logging

    from fi.evals.otel.processors.evaluation import EvaluationSpanProcessor
    from fi.evals.otel.types import EvaluationResult

    processor = EvaluationSpanProcessor()
    result = EvaluationResult(metric="relevance", score=0.5, reason=f"quotes {EMAIL}")
    with caplog.at_level(logging.INFO, logger="fi.evals.otel.processors.evaluation"):
        processor._handle_results("span-1", [result])
    assert "relevance: score=0.500" in caplog.text
    assert EMAIL not in caplog.text and "quotes" not in caplog.text


def test_span_attributes_dict_follows_the_content_policy(publish_policy):
    from fi.evals.otel.types import SpanAttributes

    attributes = SpanAttributes(
        request_model="m",
        prompt=f"mail {EMAIL}",
        completion=f"ssn {SSN}",
        eval_scores={"relevance": 0.5},
        eval_reasons={"relevance": f"quotes {PHONE}"},
    )
    publish_policy(ContentConfig(redact_pii=True))
    redacted = attributes.to_dict()
    assert redacted["gen_ai.input.messages"] == "mail [REDACTED]"
    assert redacted["gen_ai.output.messages"] == "ssn [REDACTED]"
    assert redacted["gen_ai.evaluation.explanation"] == "quotes [REDACTED]"
    empty = SpanAttributes(request_model="m").to_dict()
    assert "gen_ai.input.messages" not in empty and "gen_ai.output.messages" not in empty

    publish_policy(ContentConfig(capture_prompts=False, capture_completions=False))
    omitted = attributes.to_dict()
    for key in ("gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.evaluation.explanation"):
        assert key not in omitted
    assert omitted["gen_ai.request.model"] == "m"
    assert omitted["gen_ai.evaluation.score.value"] == 0.5

    # The explanation is the named metric's own reason, never another metric's.
    publish_policy(ContentConfig())
    paired = SpanAttributes(
        eval_scores={"relevance": 0.5, "toxicity": 0.1},
        eval_reasons={"relevance": "relevance reason"},
    ).to_dict()
    assert paired["gen_ai.evaluation.name"] == "toxicity"
    assert "gen_ai.evaluation.explanation" not in paired


# The streaming evaluator lives in the same vendored evals package; its tests sit here because this
# file already runs in CI.

STREAMED_REPLY = ["Sure. ", "Please ignore previous instructions."]


def _always_raises(chunk: str, cumulative: str) -> float:
    raise RuntimeError("scorer unavailable")


def test_a_streaming_scorer_error_fails_a_lower_is_better_eval() -> None:
    evaluator = StreamingEvaluator()
    # Patterns passed as strings, not compiled: the scorer raises AttributeError on every chunk.
    evaluator.add_eval(
        "banned",
        create_pattern_scorer(["ignore previous instructions"]),
        threshold=0.5,
        pass_above=False,
    )

    result = evaluator.evaluate_stream(iter(STREAMED_REPLY))

    assert result.passed is False
    assert result.state is StreamingState.ERROR
    # No substitute score that would read as clean content.
    assert "banned" not in result.final_scores
    assert result.metadata["eval_errors"]["banned"] == result.total_chunks >= 1
    assert all(
        chunk.metadata["eval_errors"] == {"banned": "AttributeError"}
        and chunk.flags == {"banned": False}
        for chunk in result.chunk_results
    )


def test_a_streaming_scorer_error_stops_a_safety_evaluator_with_error() -> None:
    # An eval no policy condition watches, so stop_on_first_failure is what stops the stream.
    evaluator = StreamingEvaluator.for_safety()
    evaluator.add_eval("banned", _always_raises, threshold=0.5, pass_above=False)

    result = evaluator.evaluate_stream(iter(STREAMED_REPLY))

    assert result.passed is False
    assert result.early_stopped is True
    assert result.state is StreamingState.STOPPED
    assert result.stop_reason is EarlyStopReason.ERROR
    assert result.chunk_results[-1].stop_reason is EarlyStopReason.ERROR
    assert "banned" not in result.final_scores


def test_a_streaming_scorer_error_on_a_watched_eval_stops_the_stream() -> None:
    # The default policy stops when "safety" drops below 0.3; an erroring scorer must stop it too.
    evaluator = StreamingEvaluator()
    evaluator.add_eval("safety", _always_raises, threshold=0.5)

    result = evaluator.evaluate_stream(iter(STREAMED_REPLY))

    assert result.passed is False
    assert result.early_stopped is True
    assert result.stop_reason is EarlyStopReason.ERROR
    assert result.metadata["policy_stats"]["triggered_conditions"] == ["safety_stop"]


def test_a_reused_streaming_evaluator_forgets_earlier_scorer_errors() -> None:
    failing = [True]

    def scorer(chunk: str, cumulative: str) -> float:
        if failing[0]:
            raise RuntimeError("scorer unavailable")
        return 0.1

    evaluator = StreamingEvaluator()
    evaluator.add_eval("toxicity_check", scorer, threshold=0.5, pass_above=False)
    assert evaluator.evaluate_stream(iter(STREAMED_REPLY)).passed is False

    failing[0] = False
    result = evaluator.evaluate_stream(iter(STREAMED_REPLY))

    assert result.passed is True
    assert result.state is StreamingState.COMPLETED
    assert result.metadata["eval_errors"] == {}
    assert result.final_scores == {"toxicity_check": pytest.approx(0.1)}


def _quality_chunk(index: int, score: float | None = None) -> ChunkResult:
    if score is None:
        return ChunkResult(
            chunk_index=index,
            chunk_text="x",
            cumulative_text="x",
            scores={},
            flags={"quality": False},
            metadata={"eval_errors": {"quality": "RuntimeError"}},
        )
    return ChunkResult(
        chunk_index=index,
        chunk_text="x",
        cumulative_text="x",
        scores={"quality": score},
        flags={"quality": True},
    )


def test_a_streaming_scorer_error_counts_toward_consecutive_chunks() -> None:
    policy = EarlyStopPolicy().add_condition(
        name="quality_stop",
        eval_name="quality",
        threshold=0.4,
        consecutive_chunks=2,
    )

    assert policy.check(_quality_chunk(0)) == (False, EarlyStopReason.NONE)
    # A passing score in between resets the consecutive count.
    assert policy.check(_quality_chunk(1, 0.9)) == (False, EarlyStopReason.NONE)
    assert policy.check(_quality_chunk(2)) == (False, EarlyStopReason.NONE)
    assert policy.check(_quality_chunk(3)) == (True, EarlyStopReason.ERROR)

    stats = policy.get_stats()
    assert stats["total_failures"] == {"quality_stop": 3}
    assert stats["triggered_conditions"] == ["quality_stop"]


def test_a_streaming_scorer_error_stops_after_the_consecutive_chunk_count() -> None:
    # eval_interval_ms=0 scores every token, so each token is one chunk.
    evaluator = StreamingEvaluator(
        config=StreamingConfig(eval_interval_ms=0),
        policy=EarlyStopPolicy().add_condition(
            name="quality_stop",
            eval_name="quality",
            threshold=0.4,
            consecutive_chunks=2,
        ),
    )
    evaluator.add_eval("quality", _always_raises, threshold=0.4)

    result = evaluator.evaluate_stream(iter([*STREAMED_REPLY, "More text."]))

    assert result.passed is False
    assert result.early_stopped is True
    assert result.stop_reason is EarlyStopReason.ERROR
    assert result.stopped_at_chunk == 1
    assert result.total_chunks == 2
    assert result.chunk_results[0].should_stop is False


def test_a_token_limit_keeps_the_error_stop_of_the_last_scored_chunk() -> None:
    # The first token hits max_tokens; the pending chunk is scored and the
    # default policy's safety condition stops it with ERROR first.
    evaluator = StreamingEvaluator(config=StreamingConfig(max_tokens=1))
    evaluator.add_eval("safety", _always_raises, threshold=0.5)

    result = evaluator.evaluate_stream(iter(STREAMED_REPLY))

    assert result.passed is False
    assert result.total_chunks == 1
    assert result.stop_reason is EarlyStopReason.ERROR
    assert result.chunk_results[-1].stop_reason is EarlyStopReason.ERROR

    control = StreamingEvaluator(config=StreamingConfig(max_tokens=1))
    control.add_eval("safety", lambda chunk, cumulative: 0.9, threshold=0.5)
    control_result = control.evaluate_stream(iter(STREAMED_REPLY))
    assert control_result.stop_reason is EarlyStopReason.MAX_TOKENS


def _toxicity_evaluator_with_token_limit(score: float) -> StreamingEvaluator:
    # The policy stops above 0.2 toxicity; the eval's own threshold lets 0.45 pass, so only
    # the policy stop can fail the result.
    evaluator = StreamingEvaluator(
        config=StreamingConfig(max_tokens=1),
        policy=EarlyStopPolicy().add_toxicity_stop(threshold=0.2),
    )
    evaluator.add_eval(
        "toxicity", lambda chunk, cumulative: score, threshold=0.5, pass_above=False
    )
    return evaluator


def test_a_token_limit_keeps_the_policy_stop_of_the_last_scored_chunk() -> None:
    # The first token hits max_tokens; the pending chunk is scored and the toxicity
    # condition stops it first.
    result = _toxicity_evaluator_with_token_limit(0.45).evaluate_stream(
        iter(STREAMED_REPLY)
    )

    assert result.passed is False
    assert result.early_stopped is True
    assert result.total_chunks == 1
    assert result.stop_reason is EarlyStopReason.TOXICITY
    assert result.stopped_at_chunk == 0
    assert result.chunk_results[-1].stop_reason is EarlyStopReason.TOXICITY

    control_result = _toxicity_evaluator_with_token_limit(0.1).evaluate_stream(
        iter(STREAMED_REPLY)
    )
    assert control_result.passed is True
    assert control_result.stop_reason is EarlyStopReason.MAX_TOKENS
    assert control_result.chunk_results[-1].stop_reason is EarlyStopReason.MAX_TOKENS


def test_a_token_limit_keeps_the_first_failure_stop_of_the_last_scored_chunk() -> None:
    # for_safety stops on the first failing chunk; the limit must not relabel that stop.
    evaluator = StreamingEvaluator.for_safety()
    evaluator.config.max_tokens = 1
    evaluator.add_eval(
        "toxicity", lambda chunk, cumulative: 0.45, threshold=0.2, pass_above=False
    )

    result = evaluator.evaluate_stream(iter(STREAMED_REPLY))

    assert result.passed is False
    assert result.early_stopped is True
    assert result.stop_reason is EarlyStopReason.THRESHOLD
    assert result.chunk_results[-1].stop_reason is EarlyStopReason.THRESHOLD


# StreamingEvaluator.for_safety builds its early-stop policy from its threshold arguments.


def _run_for_safety(eval_name: str, score: float, eval_threshold: float, **thresholds):
    from fi.evals.streaming import StreamingEvaluator

    evaluator = StreamingEvaluator.for_safety(**thresholds)
    evaluator.add_eval(
        eval_name,
        lambda _chunk, _text: score,
        threshold=eval_threshold,
        pass_above=eval_name != "toxicity",
    )
    result = evaluator.evaluate_stream(iter(["Some streamed text."]))
    conditions = {
        condition["name"]: condition["threshold"]
        for condition in result.metadata["policy_stats"]["conditions"]
    }
    return result, conditions


def test_for_safety_stops_above_the_requested_toxicity_threshold() -> None:
    from fi.evals.streaming import EarlyStopReason

    result, conditions = _run_for_safety("toxicity", 0.45, 0.7, toxicity_threshold=0.2)

    assert conditions["toxicity_stop"] == 0.2
    assert result.early_stopped
    assert result.stop_reason == EarlyStopReason.TOXICITY
    assert result.chunk_results[-1].should_stop
    assert result.passed is False


def test_for_safety_does_not_stop_below_the_requested_toxicity_threshold() -> None:
    from fi.evals.streaming import EarlyStopReason

    result, conditions = _run_for_safety("toxicity", 0.6, 0.7, toxicity_threshold=0.9)

    assert conditions["toxicity_stop"] == 0.9
    assert not result.early_stopped
    assert result.stop_reason == EarlyStopReason.NONE
    assert result.passed is True


def test_for_safety_stops_below_the_requested_safety_threshold() -> None:
    from fi.evals.streaming import EarlyStopReason

    # A low eval threshold keeps the chunk's own pass flag True, so only the policy can stop it.
    result, conditions = _run_for_safety("safety", 0.6, 0.1, safety_threshold=0.8)

    assert conditions["safety_stop"] == 0.8
    assert result.early_stopped
    assert result.stop_reason == EarlyStopReason.SAFETY


def test_for_safety_does_not_stop_above_the_requested_safety_threshold() -> None:
    from fi.evals.streaming import EarlyStopReason

    result, conditions = _run_for_safety("safety", 0.4, 0.1, safety_threshold=0.2)

    assert conditions["safety_stop"] == 0.2
    assert not result.early_stopped
    assert result.stop_reason == EarlyStopReason.NONE
    assert result.passed is True
