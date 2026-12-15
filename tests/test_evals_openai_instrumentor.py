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
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        content_type = "application/json"
        body = json.dumps(COMPLETION).encode()
        if request.get("stream"):
            content_type = "text/event-stream"
            legacy = "prompt" in request
            chunks = []
            for text, finish in [("hel", None), ("lo", "stop")]:
                choice = {"index": 0, "finish_reason": finish}
                if legacy:
                    choice["text"] = text
                else:
                    choice["delta"] = {"content": text}
                    if finish is None:
                        choice["delta"]["role"] = "assistant"
                chunk = {
                    **COMPLETION,
                    "object": "text_completion" if legacy else "chat.completion.chunk",
                    "choices": [choice],
                }
                chunks.append(f"data: {json.dumps(chunk)}\n\n")
            body = ("".join(chunks) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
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


@pytest.mark.parametrize("library", ["openai", "anthropic"])
def test_public_instrument_options_reach_the_patched_client(library, monkeypatch, publish_policy):
    import sys

    from fi.evals.otel import instrumentors

    stream = iter(())
    if library == "openai":
        from openai.resources.chat.completions import Completions as resource

        instrumentor = OpenAIInstrumentor()
        reply = _chat_response("reply")
    else:
        resource = SimpleNamespace(create=None)
        messages = SimpleNamespace(Messages=resource, AsyncMessages=SimpleNamespace(create=None))
        monkeypatch.setitem(sys.modules, "anthropic.resources", SimpleNamespace(messages=messages))
        instrumentor = AnthropicInstrumentor()
        reply = _anthropic_reply()
        reply.content = [SimpleNamespace(type="text", text="reply")]

    def create(_self, **kwargs):
        return stream if kwargs.get("stream") else reply

    monkeypatch.setattr(resource, "create", create)
    manager = instrumentors.InstrumentorManager()
    manager.add(instrumentor)
    monkeypatch.setattr(instrumentors, "get_manager", lambda: manager)
    exporter = _export_to_memory(instrumentor)
    request = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    direct = type(instrumentor)()
    try:
        direct.instrument()
        assert direct.is_instrumented
        owned_create = resource.create
        with pytest.raises(RuntimeError, match="already patched by another instrumentor"):
            instrumentors.instrument(library, capture_prompts=False)
        with pytest.raises(RuntimeError, match="already patched by another instrumentor"):
            instrumentors.instrument_all(capture_prompts=False)
        assert not instrumentor.is_instrumented
        assert resource.create is owned_create
    finally:
        instrumentor.uninstrument()
        direct.uninstrument()
    assert resource.create is create

    try:
        assert instrumentors.instrument(library, capture_prompts=False, capture_streaming=False)
        assert resource.create(None, stream=True, **request) is stream
        assert resource.create(None, **request) is reply
        attrs = exporter.get_finished_spans()[-1].attributes
        assert PROMPT not in attrs and attrs[COMPLETION_ATTR] == "reply"

        # Reconfiguring an active patch does not wrap the provider a second time.
        patched = resource.create
        assert instrumentors.instrument_all(capture_completions=False) == []
        assert resource.create is patched
        with pytest.raises(TypeError, match="capture_streaming"):
            instrumentors.instrument(library, capture_prompts=True, capture_streaming="false")
        with pytest.raises(TypeError, match="unsupported_flag"):
            instrumentors.instrument_all(unsupported_flag=True)
        assert resource.create(None, **request) is reply
        attrs = exporter.get_finished_spans()[-1].attributes
        assert PROMPT not in attrs and COMPLETION_ATTR not in attrs

        assert instrumentors.uninstrument(library)
        assert instrumentors.instrument_all() == [library]
        assert resource.create(None, **request) is reply
        attrs = exporter.get_finished_spans()[-1].attributes
        assert attrs[PROMPT] == "[user]: hi" and attrs[COMPLETION_ATTR] == "reply"
    finally:
        instrumentor.uninstrument()


def test_cached_raw_response_method_traces_under_the_reinstalled_options(stub_url, publish_policy):
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    request = {"model": "stub-model", "messages": [{"role": "user", "content": ACCOUNT}]}
    with openai.OpenAI(api_key="placeholder-not-a-key", base_url=stub_url) as client:
        instrumentor.instrument(capture_prompts=True)
        try:
            # The SDK caches this helper with the create method it saw on first access.
            raw = client.chat.completions.with_raw_response
            assert raw.create(**request).parse().choices[0].message.content == "hello"
            instrumentor.uninstrument()
            instrumentor.instrument(capture_prompts=False)
            assert raw.create(**request).parse().choices[0].message.content == "hello"
        finally:
            instrumentor.uninstrument()
    first, second = exporter.get_finished_spans()  # one span per cached call
    assert first.attributes[PROMPT] == f"[user]: {ACCOUNT}"
    assert second.attributes["gen_ai.request.model"] == "stub-model"
    assert PROMPT not in second.attributes


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
def test_reconfiguring_capture_leaves_an_in_flight_call_on_its_original_options(publish_policy, is_async):
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)

    def reconfigure():
        # Stands in for another caller switching the options while the provider is busy.
        instrumentor.instrument(capture_prompts=False, capture_completions=True)
        assert instrumentor._capture_prompts is False and instrumentor._capture_completions is True
        return _chat_response("hello")

    def create(_self, **kwargs):
        return reconfigure()

    async def create_async(_self, **kwargs):
        await asyncio.sleep(0)
        return reconfigure()

    instrumentor.instrument(capture_prompts=True, capture_completions=False)
    try:
        wrapped = instrumentor._wrap_chat_create(
            create_async if is_async else create, is_async=is_async
        )
        result = wrapped(None, model="stub-model", messages=[{"role": "user", "content": "hi"}])
        if is_async:
            asyncio.run(result)
    finally:
        instrumentor.uninstrument()

    attrs = _only_span(exporter)
    assert attrs[PROMPT] == "[user]: hi"
    assert COMPLETION_ATTR not in attrs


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


def test_bulk_instrumentation_reports_only_confirmed_state_changes():
    from fi.evals.otel.instrumentors import InstrumentorManager

    manager = InstrumentorManager()
    inst = _CustomInstrumentor()  # both methods return without changing state
    manager.add(inst)
    assert manager.instrument_all() == []
    inst._instrumented = True
    assert manager.uninstrument_all() == []


def _assert_error_span(exporter, expected):
    from opentelemetry.trace import StatusCode

    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description == expected
    (event,) = span.events  # no second, raw SDK-generated event
    assert event.name == "exception"
    # The event names the type only; any text the policy permits is in the status.
    assert dict(event.attributes) == {"exception.type": "ValueError"}
    assert EMAIL not in span.to_json() and ACCOUNT not in span.to_json()
    return span


@pytest.mark.parametrize(
    "endpoint,is_async",
    [(endpoint, is_async) for endpoint in ("chat", "messages", "embeddings", "base")
     for is_async in (False, True)] + [("legacy", False)],
)
def test_client_errors_reach_callers_but_export_only_redacted_text(publish_policy, endpoint, is_async):
    publish_policy(ContentConfig(redact_pii=True, redact_patterns=[ACCOUNT_PATTERN], max_content_length=25))
    error = ValueError(f"{ACCOUNT} {EMAIL} additional detail")

    def fail(*args, **kwargs):
        raise error

    async def fail_async(*args, **kwargs):
        raise error

    original = fail_async if is_async else fail
    if endpoint == "base":
        inst = _CustomInstrumentor()
        wrap = inst.wrap_async_method if is_async else inst.wrap_method
        call = wrap(original, "custom.generate")
    elif endpoint == "messages":
        inst = AnthropicInstrumentor()
        call = inst._wrap_messages_create(original, is_async)
    else:
        inst = OpenAIInstrumentor()
        wrap = {"chat": inst._wrap_chat_create, "embeddings": inst._wrap_embeddings_create,
                "legacy": inst._wrap_completions_create}[endpoint]
        call = wrap(original, is_async)
    exporter = _export_to_memory(inst)
    with pytest.raises(ValueError) as caught:
        result = call(None, model="m")
        if is_async:
            asyncio.run(result)
    assert caught.value is error
    _assert_error_span(exporter, "[REDACTED] [REDACTED] additional detail"[:25])


@pytest.mark.parametrize("context", ["manual","eval", "eval-context", "guardrail"])
def test_other_tracing_contexts_do_not_record_the_raw_exception(publish_policy, monkeypatch, context):
    from opentelemetry import trace

    from fi.evals.otel import enrichment, trace_llm_call

    publish_policy(ContentConfig(redact_patterns=[ACCOUNT_PATTERN]))
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    error = ValueError(ACCOUNT)

    with pytest.raises(ValueError) as caught:
        if context == "guardrail":
            from fi.evals.guardrails.base import _trace_guardrail

            @_trace_guardrail
            def screen(_self, content):
                raise error

            screen(None, "hi")
        else:
            span_context = {
                "manual": trace_llm_call,
                "eval": enrichment.create_evaluation_span,
                "eval-context": enrichment.EvaluationSpanContext,
            }[context]
            with span_context("test"):
                raise error
    assert caught.value is error
    _assert_error_span(exporter, "[REDACTED]")


@pytest.mark.parametrize("endpoint", ["chat", "base"])
@pytest.mark.parametrize("suppress", ["none", "prompt", "completion", "invalid-policy"])
def test_unsafe_error_text_is_omitted_without_losing_the_failure(publish_policy, suppress, endpoint):
    # Every case has a redaction rule, so each differs from the "none" control only in its veto.
    content = ContentConfig(
        redact_patterns=[ACCOUNT_PATTERN], capture_completions=suppress != "completion"
    )
    if suppress == "invalid-policy":
        content.max_content_length = 0
    publish_policy(content)
    capture_prompts = False if suppress == "prompt" else None
    kind = OpenAIInstrumentor if endpoint == "chat" else _CustomInstrumentor
    inst = kind(capture_prompts=capture_prompts)
    exporter = _export_to_memory(inst)

    def fail(*args, **kwargs):
        raise ValueError(f"{ACCOUNT} provider detail")

    if endpoint == "chat":
        call = inst._wrap_chat_create(fail, False)
    else:
        call = inst.wrap_method(fail, "custom.generate")
    with pytest.raises(ValueError, match="provider detail"):
        call(None, model="m")
    if suppress == "none":
        # The filtered diagnostic is exported when nothing vetoes it.
        _assert_error_span(exporter, "[REDACTED] provider detail")
    else:
        span = _assert_error_span(exporter, "Call failed: ValueError")
        assert "provider detail" not in span.to_json()


# Span types outside the provider create calls; each follows the same error-text rule.
_FAILING_SPANS = (
    "embeddings", "embeddings-async", "base", "base-async", "manual", "guardrail", "eval",
    "eval-context",
)
_PROVIDER_ERROR = f"{ACCOUNT} provider detail"


def _fail_in_span(kind, monkeypatch, during=lambda: None):
    """Fail one call inside a span of the given type; `during` runs in the call before it raises."""
    from opentelemetry import trace

    from fi.evals.otel import enrichment, trace_llm_call

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    monkeypatch.setattr(enrichment, "_auto_enrichment_enabled", True)
    error = ValueError(_PROVIDER_ERROR)

    def fail(*args, **kwargs):
        during()
        raise error

    async def fail_async(*args, **kwargs):
        fail()

    with pytest.raises(ValueError) as caught:
        if kind.startswith(("embeddings", "base")):
            is_async = kind.endswith("-async")
            original = fail_async if is_async else fail
            if kind.startswith("embeddings"):
                inst = OpenAIInstrumentor()
                call = inst._wrap_embeddings_create(original, is_async)
            else:
                inst = _CustomInstrumentor()
                wrap = inst.wrap_async_method if is_async else inst.wrap_method
                call = wrap(original, "custom.generate")
            inst._tracer = provider.get_tracer("test")
            result = call(None, model="m", input="hi")
            if is_async:
                asyncio.run(result)
        elif kind == "guardrail":
            from fi.evals.guardrails.base import _trace_guardrail

            @_trace_guardrail
            def screen(_self, content):
                fail()

            screen(None, "hi")
        else:
            span_context = {
                "manual": trace_llm_call,
                "eval": enrichment.create_evaluation_span,
                "eval-context": enrichment.EvaluationSpanContext,
            }[kind]
            with span_context("test"):
                fail()
    assert caught.value is error
    return exporter


@pytest.mark.parametrize("kind", _FAILING_SPANS)
@pytest.mark.parametrize("allowed", [False, True], ids=["default-policy", "policy-allows"])
def test_failed_span_exports_error_text_only_when_the_policy_allows(
    publish_policy, monkeypatch, kind, allowed,
):
    if allowed:
        # Capture is on and redaction rules are set, so filtered error text is allowed.
        publish_policy(ContentConfig(redact_patterns=[ACCOUNT_PATTERN]))
    exporter = _fail_in_span(kind, monkeypatch)
    expected = "[REDACTED] provider detail" if allowed else "Call failed: ValueError"
    span = _assert_error_span(exporter, expected)
    if not allowed:
        assert "provider detail" not in span.to_json()


@pytest.mark.parametrize("kind", _FAILING_SPANS)
@pytest.mark.parametrize("allowed_at_start", [False, True], ids=["default-first", "allowing-first"])
def test_failed_span_error_text_follows_the_policy_at_call_start(
    publish_policy, monkeypatch, kind, allowed_at_start,
):
    allowing = ContentConfig(redact_patterns=[ACCOUNT_PATTERN])
    if allowed_at_start:
        publish_policy(allowing)

    def switch():
        # The policy changes inside the call; the span keeps the decision taken when it started.
        if allowed_at_start:
            reset_content_policy()
        else:
            publish_policy(allowing)

    exporter = _fail_in_span(kind, monkeypatch, during=switch)
    expected = "[REDACTED] provider detail" if allowed_at_start else "Call failed: ValueError"
    span = _assert_error_span(exporter, expected)
    if not allowed_at_start:
        assert "provider detail" not in span.to_json()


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


def _create_stream(instrumentor, raw_stream, is_async, **options):
    def create(_self, **kwargs):
        return raw_stream

    async def create_async(_self, **kwargs):
        return raw_stream

    wrap = (
        instrumentor._wrap_chat_create if isinstance(instrumentor, OpenAIInstrumentor)
        else instrumentor._wrap_messages_create
    )
    wrapped = wrap(create_async if is_async else create, is_async=is_async)
    return wrapped(None, model="m", messages=[], stream=True, **options)


def _choice(text, index=0, finish=None):
    return SimpleNamespace(index=index, delta=SimpleNamespace(content=text), finish_reason=finish)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_stream_exports_the_redacted_completion_on_exhaustion(publish_policy, provider, is_async):
    from opentelemetry import trace

    publish_policy(ContentConfig(redact_pii=True))
    # The email is split across chunks, so only the joined text matches.
    parts = ["write to ", "jane.doe@", "example.com", " or ", PHONE]
    if provider == "openai":
        instrumentor = OpenAIInstrumentor()
        items = [SimpleNamespace(choices=[_choice(p)]) for p in parts]
        items.append(SimpleNamespace(choices=[_choice(None, finish="stop")]))
        items.append(SimpleNamespace(choices=[], usage=SimpleNamespace(
            prompt_tokens=3, completion_tokens=5, total_tokens=8,
        )))
    else:
        instrumentor = AnthropicInstrumentor()
        items = [SimpleNamespace(type="message_start", message=SimpleNamespace(
            usage=SimpleNamespace(input_tokens=3),
        ))]
        items.append(SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(
            type="text", text=parts[0] + parts[1],
        )))
        items.extend(SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(text=p))
                     for p in parts[2:])
        items.append(SimpleNamespace(type="message_delta", usage=SimpleNamespace(output_tokens=5)))
        items.append(SimpleNamespace(type="message_stop"))
    exporter = _export_to_memory(instrumentor)
    parent = trace.get_current_span()
    if is_async:
        async def drain():
            async with await _create_stream(instrumentor, _agen(items), True) as stream:
                assert trace.get_current_span() is parent
                assert not exporter.get_finished_spans()
                first = await anext(stream)
                assert not exporter.get_finished_spans()
                received = [first] + [item async for item in stream]
                assert len(exporter.get_finished_spans()) == 1  # exhaustion, not context exit
                return received

        received = asyncio.run(drain())
    else:
        with _create_stream(instrumentor, iter(items), False) as stream:
            assert trace.get_current_span() is parent
            assert not exporter.get_finished_spans()
            first = next(stream)
            assert not exporter.get_finished_spans()
            received = [first, *stream]
            assert len(exporter.get_finished_spans()) == 1

    assert received == items
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == trace.StatusCode.OK
    assert span.attributes[COMPLETION_ATTR] == "write to [REDACTED] or [REDACTED]"
    assert span.attributes["gen_ai.usage.input_tokens"] == 3
    assert span.attributes["gen_ai.usage.output_tokens"] == 5
    assert span.attributes["gen_ai.usage.total_tokens"] == 8


def test_anthropic_stream_joins_text_blocks_like_the_non_streaming_reply(publish_policy):
    instrumentor = AnthropicInstrumentor()
    exporter = _export_to_memory(instrumentor)
    blocks = [
        SimpleNamespace(type="text", text="first block"),
        SimpleNamespace(type="tool_use"),
        SimpleNamespace(type="text", text="second block"),
    ]
    response = SimpleNamespace(content=blocks)
    create = instrumentor._wrap_messages_create(lambda _self, **kw: response, is_async=False)
    assert create(None, model="m", messages=[]) is response

    events = []
    for index, block in enumerate(blocks):
        start = SimpleNamespace(type="text", text="") if block.type == "text" else block
        events.append(SimpleNamespace(type="content_block_start", index=index, content_block=start))
        if block.type == "text":
            for part in block.text.partition(" "):
                delta = SimpleNamespace(type="text_delta", text=part)
                events.append(SimpleNamespace(type="content_block_delta", index=index, delta=delta))
        events.append(SimpleNamespace(type="content_block_stop", index=index))
    events.append(SimpleNamespace(type="message_stop"))
    assert list(_create_stream(instrumentor, iter(events), False)) == events

    non_streaming, streamed = exporter.get_finished_spans()
    assert non_streaming.attributes[COMPLETION_ATTR] == "first block\nsecond block"
    assert streamed.attributes[COMPLETION_ATTR] == non_streaming.attributes[COMPLETION_ATTR]


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("fail", [False, True], ids=["closed-early", "iteration-error"])
def test_interrupted_streams_do_not_export_a_success_or_partial_completion(is_async, fail):
    from opentelemetry.trace import StatusCode

    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="partial"))])
    closed = []

    def chunks():
        try:
            yield chunk
            raise RuntimeError("interrupted")
        finally:
            closed.append(True)

    async def chunks_async():
        try:
            yield chunk
            raise asyncio.CancelledError()
        finally:
            closed.append(True)

    if is_async:
        async def consume():
            async with await _create_stream(instrumentor, chunks_async(), True) as stream:
                assert await anext(stream) is chunk
                if fail:
                    with pytest.raises(asyncio.CancelledError):
                        await anext(stream)
                    assert exporter.get_finished_spans()  # before context exit

        asyncio.run(consume())
    else:
        with _create_stream(instrumentor, chunks(), False) as stream:
            assert next(stream) is chunk
            if fail:
                with pytest.raises(RuntimeError, match="interrupted"):
                    next(stream)
                assert exporter.get_finished_spans()

    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    if fail:
        error_type = "CancelledError" if is_async else "RuntimeError"
        assert span.status.description == f"Stream failed: {error_type}"
    else:
        assert span.status.description == "Stream ended before completion"
    assert COMPLETION_ATTR not in span.attributes
    assert closed == [True]


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("mode", ["redacted", "default", "no-prompts", "no-completions", "no-streaming"])
def test_failed_stream_create_exports_an_error_before_handoff(publish_policy, is_async, mode):
    from opentelemetry.trace import StatusCode

    token, fragment = "sk-test-1234567890", "private prompt fragment"
    filtered = "token=[REDACTED] prompt=[REDACTED]"
    if mode != "default":
        publish_policy(ContentConfig(
            capture_prompts=mode != "no-prompts", redact_patterns=[r"sk-test-\d+", fragment],
            max_content_length=len(filtered),
        ))
    instrumentor = OpenAIInstrumentor(
        capture_completions=False if mode == "no-completions" else None,
        capture_streaming=mode != "no-streaming",
    )
    exporter = _export_to_memory(instrumentor)
    kind = asyncio.CancelledError if is_async else RuntimeError
    error = kind(f"token={token} prompt={fragment}; trailing diagnostics")

    def create(_self, **kwargs):
        # Redaction must use the policy at request start, not the one at failure.
        publish_policy(ContentConfig())
        raise error

    async def create_async(_self, **kwargs):
        return create(_self, **kwargs)

    wrapped = instrumentor._wrap_chat_create(create_async if is_async else create, is_async=is_async)
    request = {"model": "m", "messages": [{"role": "user", "content": fragment}], "stream": True}
    if is_async:
        async def call():
            with pytest.raises(kind) as raised:
                await wrapped(None, **request)
            assert raised.value is error

        asyncio.run(call())
    else:
        with pytest.raises(kind) as raised:
            wrapped(None, **request)
        assert raised.value is error
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description == (filtered if mode == "redacted" else f"Stream failed: {kind.__name__}")
    (event,) = span.events
    assert event.name == "exception"
    assert dict(event.attributes) == {"exception.type": kind.__name__}


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("mode", ["default", "capture-off", "no-prompts", "no-completions", "redacted"])
def test_failed_non_streaming_create_exports_neither_secret_nor_prompt_text(
    publish_policy, provider, is_async, mode,
):
    from opentelemetry.trace import StatusCode

    token, fragment = "sk-test-1234567890", "private prompt fragment"
    filtered = "token=[REDACTED] prompt=[REDACTED]"
    if mode != "default":
        # Every mode but "default" configures rules, so only the capture flags decide.
        publish_policy(ContentConfig(
            capture_prompts=mode != "no-prompts", redact_patterns=[r"sk-test-\d+", fragment],
            max_content_length=len(filtered),
        ))
    options = {}
    if mode == "capture-off":
        options = {"capture_prompts": False, "capture_completions": False}
    elif mode == "no-completions":
        options = {"capture_completions": False}
    if provider == "openai":
        instrumentor = OpenAIInstrumentor(**options)
        wrap = instrumentor._wrap_chat_create
    else:
        instrumentor = AnthropicInstrumentor(**options)
        wrap = instrumentor._wrap_messages_create
    exporter = _export_to_memory(instrumentor)
    kind = asyncio.CancelledError if is_async else RuntimeError
    text = f"token={token} prompt={fragment}; trailing diagnostics"
    error = kind(text)

    def create(_self, **kwargs):
        # Filtering must use the policy at request start, not the one at failure.
        publish_policy(ContentConfig())
        raise error

    async def create_async(_self, **kwargs):
        return create(_self, **kwargs)

    wrapped = wrap(create_async if is_async else create, is_async=is_async)
    # With no rules the prompt attribute is raw by design, so there the fragment is only in the error.
    prompt = "hi" if mode == "default" else fragment
    request = {"model": "m", "messages": [{"role": "user", "content": prompt}]}
    if is_async:
        async def call():
            with pytest.raises(kind) as raised:
                await wrapped(None, **request)
            return raised.value

        caught = asyncio.run(call())
    else:
        with pytest.raises(kind) as raised:
            wrapped(None, **request)
        caught = raised.value
    assert caught is error and str(caught) == text  # the caller gets the original exception

    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.status.description == (filtered if mode == "redacted" else f"Call failed: {kind.__name__}")
    (event,) = span.events  # no second, SDK-recorded event with message and stacktrace
    assert event.name == "exception"
    assert dict(event.attributes) == {"exception.type": kind.__name__}
    exported = span.to_json()
    assert token not in exported and fragment not in exported
    assert "trailing diagnostics" not in exported


def test_disabled_stream_capture_does_not_take_ownership_of_the_response():
    from opentelemetry.trace import StatusCode

    instrumentor = OpenAIInstrumentor(capture_streaming=False)
    exporter = _export_to_memory(instrumentor)
    raw = iter(["not inspected"])
    assert _create_stream(instrumentor, raw, False) is raw
    assert list(raw) == ["not inspected"]
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.OK
    assert COMPLETION_ATTR not in span.attributes


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("outcome", ["empty", "truncated", "close-after-terminal"])
def test_stream_requires_a_provider_terminal_event(provider, outcome):
    from opentelemetry.trace import StatusCode

    if provider == "openai":
        instrumentor = OpenAIInstrumentor()
        delta = SimpleNamespace(choices=[_choice("reply")])
        stop = SimpleNamespace(choices=[_choice(None, finish="stop")])
    else:
        instrumentor = AnthropicInstrumentor()
        delta = SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(text="reply"))
        stop = SimpleNamespace(type="message_stop")
    exporter = _export_to_memory(instrumentor)
    items = [] if outcome == "empty" else [delta]
    if outcome == "close-after-terminal":
        items.append(stop)
    with _create_stream(instrumentor, iter(items), False) as stream:
        if outcome == "close-after-terminal":
            assert [next(stream), next(stream)] == items  # no extra next() to observe EOF
        else:
            assert list(stream) == items
    (span,) = exporter.get_finished_spans()
    if outcome == "close-after-terminal":
        assert span.status.status_code == StatusCode.OK
        assert span.attributes[COMPLETION_ATTR] == "reply"
    else:
        assert span.status.status_code == StatusCode.ERROR
        assert span.status.description == "Stream ended before completion"
        assert COMPLETION_ATTR not in span.attributes


@pytest.mark.parametrize("finish_both", [True, False])
def test_stream_tracks_interleaved_choices_separately(publish_policy, finish_both):
    from opentelemetry.trace import StatusCode

    publish_policy(ContentConfig(redact_pii=True))
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    items = [SimpleNamespace(choices=[_choice("jane@")]),
             SimpleNamespace(choices=[_choice("other", 1)]),
             SimpleNamespace(choices=[_choice(".answer", 1, "stop" if finish_both else None),
                                      _choice("example.com", 0, "stop")])]
    assert list(_create_stream(instrumentor, iter(items), False, n=2)) == items
    (span,) = exporter.get_finished_spans()
    if finish_both:
        assert span.status.status_code == StatusCode.OK
        assert span.attributes[COMPLETION_ATTR] == "[REDACTED]"
        assert span.attributes["gen_ai.completion.1.content"] == "other.answer"
    else:
        assert span.status.status_code == StatusCode.ERROR
        assert COMPLETION_ATTR not in span.attributes
        assert "gen_ai.completion.1.content" not in span.attributes


@pytest.mark.parametrize("capture", [True, False])
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_stream_policy_is_bound_before_prompt_preparation(publish_policy, capture, provider):
    publish_policy(ContentConfig(capture_prompts=True, capture_completions=capture, redact_pii=True))
    if provider == "openai":
        instrumentor = OpenAIInstrumentor()
        wrap = instrumentor._wrap_chat_create
        chunks = [SimpleNamespace(choices=[_choice(EMAIL, finish="stop")])]
    else:
        instrumentor = AnthropicInstrumentor()
        wrap = instrumentor._wrap_messages_create
        chunks = [SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(type="text", text=EMAIL)),
                  SimpleNamespace(type="message_stop")]
    exporter = _export_to_memory(instrumentor)

    def messages():
        publish_policy(ContentConfig(redact_pii=False, capture_completions=True))
        yield {"role": "user", "content": "hi"}

    stream = wrap(lambda _self, **kw: iter(chunks), is_async=False)(None, messages=messages(), stream=True)
    for chunk in chunks:
        assert next(stream) is chunk
    if not capture:
        assert not stream._state.parts  # disabled means don't retain the delta, not just don't export
    stream.close()
    attrs = _only_span(exporter)
    assert attrs.get(COMPLETION_ATTR) == ("[REDACTED]" if capture else None)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
def test_abandoned_stream_uses_the_observed_terminal_state(is_async, terminal):
    import gc
    from opentelemetry.trace import StatusCode

    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    chunks = [SimpleNamespace(choices=[_choice("reply", finish="stop" if terminal else None)])]
    if is_async:
        async def abandon():
            stream = await _create_stream(instrumentor, _agen(chunks), True)
            assert await anext(stream) is chunks[0]

        asyncio.run(abandon())
    else:
        stream = _create_stream(instrumentor, iter(chunks), False)
        assert next(stream) is chunks[0]
        del stream
    gc.collect()
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == (StatusCode.OK if terminal else StatusCode.ERROR)
    assert span.attributes.get(COMPLETION_ATTR) == ("reply" if terminal else None)


@pytest.fixture
def patched_streams():
    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    instrumentor.instrument()
    try:
        yield exporter
    finally:
        instrumentor.uninstrument()


def test_truncated_legacy_prompt_generator_does_not_export_a_complete_batch():
    from opentelemetry.trace import StatusCode

    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    prompts = [[1, 2], [3, 4]]
    chunk = SimpleNamespace(choices=[SimpleNamespace(index=0, text="hello", finish_reason="stop")])

    def create(_self, **kwargs):
        assert list(kwargs["prompt"]) == prompts
        return iter([chunk])  # no reply to the second prompt

    wrapped = instrumentor._wrap_completions_create(create, is_async=False)
    assert list(wrapped(None, prompt=iter(prompts), stream=True)) == [chunk]
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert COMPLETION_ATTR not in span.attributes


def test_raw_stream_response_is_returned_untouched():
    from opentelemetry.trace import StatusCode

    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    chunk = SimpleNamespace(choices=[SimpleNamespace(index=0, text="hello", finish_reason="stop")])

    class Raw:
        def parse(self):
            return iter([chunk])

        def iter_lines(self):
            return iter(["data: {}", "data: [DONE]"])

        def close(self):
            pass

    raw = Raw()
    wrapped = instrumentor._wrap_completions_create(lambda _self, **kwargs: raw, is_async=False)
    assert wrapped(None, prompt="hi", stream=True) is raw
    assert "close" not in vars(raw) and "aclose" not in vars(raw)
    (span,) = exporter.get_finished_spans()  # ended on return, as before streaming was traced
    # Closing first, then reading lines or parsed chunks, still gives the caller everything.
    raw.close()
    assert list(raw.iter_lines()) == ["data: {}", "data: [DONE]"]
    assert list(raw.parse()) == [chunk]
    assert exporter.get_finished_spans() == (span,)
    assert span.status.status_code == StatusCode.OK
    assert COMPLETION_ATTR not in span.attributes


@pytest.mark.parametrize("drained", [True, False])
def test_helper_closing_the_response_before_eof_is_not_a_completed_reply(drained):
    from opentelemetry.trace import StatusCode

    instrumentor = OpenAIInstrumentor()
    exporter = _export_to_memory(instrumentor)
    closed = []

    class SdkStream:
        def __init__(self, chunks):
            self._chunks = iter(chunks)
            self.response = SimpleNamespace(close=lambda: closed.append(True))

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._chunks)

    chunks = [SimpleNamespace(choices=[_choice("cut off", finish="length")])]
    stream = _create_stream(instrumentor, SdkStream(chunks), False)
    response = stream.response  # what OpenAI's chat helper keeps and later closes
    assert next(stream) is chunks[0]
    if drained:
        assert list(stream) == []
    # The helper may reject the terminal chunk (structured output at the length
    # limit) and then close the response without reporting that failure.
    response.close()
    assert closed == [True]
    (span,) = exporter.get_finished_spans()
    if drained:
        assert span.status.status_code == StatusCode.OK
        assert span.attributes[COMPLETION_ATTR] == "cut off"
    else:
        assert span.status.status_code == StatusCode.ERROR
        assert span.status.description == "Stream ended before completion"
        assert COMPLETION_ATTR not in span.attributes


def test_sdk_legacy_completion_stream(stub_url, patched_streams):
    with openai.OpenAI(api_key="test", base_url=stub_url) as client:
        with client.completions.create(model="stub-model", prompt="hi", stream=True) as stream:
            assert not patched_streams.get_finished_spans()
            assert "".join(chunk.choices[0].text for chunk in stream) == "hello"
    assert _only_span(patched_streams)[COMPLETION_ATTR] == "hello"


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("mode", ["helper", "helper-early-exit", "raw", "raw-lines"])
def test_sdk_stream_helpers_preserve_the_response_api(stub_url, patched_streams, is_async, mode):
    from opentelemetry.trace import StatusCode

    # Raw responses are handed back untouched: the caller reads the body itself.
    opts = {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]}
    if is_async:
        async def consume():
            async with openai.AsyncOpenAI(api_key="test", base_url=stub_url) as client:
                chat = client.chat.completions
                if mode == "raw-lines":
                    async with chat.with_streaming_response.create(**opts, stream=True) as raw:
                        assert patched_streams.get_finished_spans()
                        lines = [line async for line in raw.iter_lines() if line]
                        assert lines[-1] == "data: [DONE]"
                elif mode == "raw":
                    raw = await chat.with_raw_response.create(**opts, stream=True)
                    assert raw.status_code == 200 and patched_streams.get_finished_spans()
                    async with raw.parse() as stream:
                        assert raw.parse() is stream
                        assert [c.choices[0].delta.content async for c in stream] == ["hel", "lo"]
                else:
                    async with chat.stream(**opts) as stream:
                        assert not patched_streams.get_finished_spans()
                        if mode == "helper-early-exit":
                            await anext(stream)
                        else:
                            reply = await stream.get_final_completion()
                            assert reply.choices[0].message.content == "hello"
                    assert patched_streams.get_finished_spans()  # helper/stream still referenced

        asyncio.run(consume())
    else:
        with openai.OpenAI(api_key="test", base_url=stub_url) as client:
            chat = client.chat.completions
            if mode == "raw-lines":
                with chat.with_streaming_response.create(**opts, stream=True) as raw:
                    assert patched_streams.get_finished_spans()
                    lines = [line for line in raw.iter_lines() if line]
                    assert lines[-1] == "data: [DONE]"
            elif mode == "raw":
                raw = chat.with_raw_response.create(**opts, stream=True)
                assert raw.status_code == 200 and patched_streams.get_finished_spans()
                with raw.parse() as stream:
                    assert raw.parse() is stream
                    assert [c.choices[0].delta.content for c in stream] == ["hel", "lo"]
            else:
                with chat.stream(**opts) as stream:
                    assert not patched_streams.get_finished_spans()
                    if mode == "helper-early-exit":
                        next(stream)
                    else:
                        assert stream.get_final_completion().choices[0].message.content == "hello"
                assert patched_streams.get_finished_spans()
    (span,) = patched_streams.get_finished_spans()
    if mode == "helper-early-exit":
        assert span.status.status_code == StatusCode.ERROR
        assert COMPLETION_ATTR not in span.attributes
    elif mode in ("raw", "raw-lines"):
        assert span.status.status_code == StatusCode.OK
        assert COMPLETION_ATTR not in span.attributes
    else:
        assert span.status.status_code == StatusCode.OK
        assert span.attributes[COMPLETION_ATTR] == "hello"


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


@pytest.mark.parametrize("background", [False, True], ids=["blocking", "background"])
@pytest.mark.parametrize("capture", [True, False], ids=["redacted", "omitted"])
def test_framework_evaluator_result_and_error_text_follow_completion_policy(
    publish_policy, background, capture
):
    from fi.evals.framework import BlockingEvaluator, NonBlockingEvaluator, create_evaluation

    publish_policy(
        ContentConfig(
            capture_prompts=not capture,
            capture_completions=capture,
            # Filtering twice would also match the first pass's replacement.
            redact_patterns=[rf"{ACCOUNT_PATTERN}|REDACTED"],
            redact_pii=True,
            max_content_length=23,
        )
    )
    text = f"{ACCOUNT} {EMAIL} follows"
    # An evaluator's text is still result content if its key matches a metadata field.
    output = {"annotation": text, "version": text, "score": 0.25, "passed": False}

    def fail(_inputs):
        raise ValueError(text)

    evaluations = [
        SimpleNamespace(
            name="check", version="1.2", evaluate=lambda _: output,
            get_span_attributes=lambda result: result,
        ),
        SimpleNamespace(name="broken", version="1.2", evaluate=fail),
        create_evaluation("automatic", evaluate_fn=lambda _: {EMAIL: 1.0, "score": 0.5})(),
    ]
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("test").start_as_current_span("eval"):
        if background:
            with NonBlockingEvaluator(evaluations) as evaluator:
                results = evaluator.evaluate({}).results(timeout=5).results
        else:
            results = BlockingEvaluator(evaluations).evaluate({})

    completed, failed, automatic = results
    assert completed.value["annotation"] == text
    assert failed.failed and failed.error == text
    assert automatic.value == {EMAIL: 1.0, "score": 0.5}
    attrs = _only_span(exporter)
    assert not any(EMAIL in key for key in attrs)
    assert attrs["eval.automatic.score"] == 0.5
    if capture:
        assert attrs["eval.check.annotation"] == "[REDACTED] [REDACTED] f"
    else:
        assert "eval.check.annotation" not in attrs
    # capture_prompts is False when capture=True and capture_completions is False when capture=False,
    # so the failed-call error rule omits eval.broken.error in both cases.
    assert "eval.broken.error" not in attrs
    assert attrs["eval.check.score"] == 0.25 and attrs["eval.check.passed"] is False
    assert attrs["eval.check.status"] == "completed" and attrs["eval.check.version"] == "1.2"
    assert attrs["eval.broken.status"] == "failed" and attrs["eval.broken.latency_ms"] >= 0


@pytest.mark.parametrize("capture", [True, False], ids=["redacted", "omitted"])
def test_framework_public_enrichment_filters_attributes_and_events(publish_policy, capture):
    from fi.evals.framework import SpanEnricher, enrich_span

    publish_policy(ContentConfig(
        capture_completions=capture,
        # A second application would redact inside the first replacement.
        redact_patterns=[rf"{ACCOUNT_PATTERN}|REDACTED"],
        max_content_length=10,
    ))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    text = f"{ACCOUNT} details"
    version = "1.2.3-release"
    with provider.get_tracer("test").start_as_current_span("eval") as span:
        assert enrich_span(span, "direct", {"version": text})
        with pytest.raises(ValueError):
            with SpanEnricher("check", version) as enricher:
                assert enricher.set_result({"annotation": text, "score": 0})
                assert enricher.set_error(text) is capture
                raise ValueError(text)

    (finished,) = exporter.get_finished_spans()
    attrs = finished.attributes
    started, failed = finished.events
    assert started.name == "eval.started" and started.attributes["eval.version"] == version
    assert failed.name == "eval.failed" and failed.attributes["eval.name"] == "check"
    assert attrs["eval.check.version"] == version and attrs["eval.check.status"] == "failed"
    assert attrs["eval.check.score"] == 0
    for fields, key in ((attrs, "eval.direct.version"), (attrs, "eval.check.annotation"),
                        (attrs, "eval.check.error"), (failed.attributes, "error")):
        if capture:
            assert fields[key] == "[REDACTED]"
        else:
            assert key not in fields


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


@pytest.mark.parametrize("capture", [True, False])
def test_framework_error_attributes_follow_policy_without_changing_the_result(publish_policy, capture):
    from fi.evals.framework.enrichment import SpanEnricher
    from fi.evals.framework.evaluators.blocking import BlockingEvaluator
    from fi.evals.framework.evaluators.non_blocking import NonBlockingEvaluator
    from fi.evals.framework.types import FrameworkEvalResult

    publish_policy(ContentConfig(redact_pii=True, capture_prompts=capture))
    expected = "[REDACTED]" if capture else None
    result = FrameworkEvalResult.failure("metric", "1", EMAIL)
    assert result.to_span_attributes().get("error") == expected
    assert result.error == EMAIL and result.failed

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("test").start_as_current_span("evaluate") as span:
        BlockingEvaluator()._enrich_span(None, result)
        carrier = SimpleNamespace(enrich_span=span.set_attributes)
        NonBlockingEvaluator()._enrich_span_failure("background", result, carrier)
        with pytest.raises(ValueError):
            with SpanEnricher("explicit") as enricher:
                assert enricher.set_error(EMAIL) is capture
                raise ValueError(EMAIL)
        with SpanEnricher("handled") as enricher:
            assert enricher.set_error(EMAIL) is capture
        returned = {"error": EMAIL, "score": 0}
        with SpanEnricher("returned") as enricher:
            assert enricher.set_result(returned)
        assert returned == {"error": EMAIL, "score": 0}

    (finished,) = exporter.get_finished_spans()
    assert finished.attributes["eval.returned.score"] == 0
    for name in ("metric", "background", "explicit", "handled", "returned"):
        assert finished.attributes[f"eval.{name}.status"] == "failed"
        assert finished.attributes.get(f"eval.{name}.error") == expected
    failures = {e.attributes["eval.name"]: e for e in finished.events if e.name == "eval.failed"}
    assert set(failures) == {"explicit", "handled", "returned"}
    assert failures["explicit"].attributes.get("error") == expected
    assert all(e.name != "eval.completed" for e in finished.events)
    assert EMAIL not in finished.to_json()


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("background", [False, True])
def test_returned_evaluation_error_is_filtered_on_export(publish_policy, capture, background):
    from fi.evals.framework.evaluators.blocking import BlockingEvaluator
    from fi.evals.framework.evaluators.non_blocking import NonBlockingEvaluator
    from fi.evals.framework.protocols import create_evaluation

    publish_policy(ContentConfig(capture_prompts=capture, redact_patterns=[ACCOUNT_PATTERN]))
    evaluation = create_evaluation("metric", evaluate_fn=lambda _: {"error": ACCOUNT, "score": 0})()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("test").start_as_current_span("evaluate"):
        if background:
            with NonBlockingEvaluator() as evaluator:
                result = evaluator.evaluate_single(evaluation, {}).result(timeout=5)
        else:
            result = BlockingEvaluator().evaluate_single(evaluation, {})

    assert result.value["error"] == ACCOUNT
    attrs = _only_span(exporter)
    assert attrs["eval.metric.score"] == 0
    assert attrs["eval.metric.status"] == "failed"
    assert attrs.get("eval.metric.error") == ("[REDACTED]" if capture else None)


@pytest.mark.parametrize("api", ["local", "hybrid", "unified"])
@pytest.mark.parametrize("capture", [False, True])
def test_local_validation_error_is_not_exported_as_a_scored_explanation(
    publish_policy, monkeypatch, capture, api,
):
    from opentelemetry import trace

    from fi.evals import evaluate
    from fi.evals.local import HybridEvaluator, LocalEvaluator

    publish_policy(ContentConfig(capture_prompts=capture, redact_patterns=[ACCOUNT_PATTERN]))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)

    def run(inputs):
        if api == "unified":  # Creates its own evaluation span.
            return evaluate("equals", engine="local", **inputs)
        evaluator = HybridEvaluator() if api == "hybrid" else LocalEvaluator()
        with tracer.start_as_current_span("evaluate"):
            return evaluator.evaluate("equals", [inputs]).results.eval_results[0]

    assert ACCOUNT in run({"response": [ACCOUNT]}).reason
    run({"response": "a", "expected_response": "b"})

    invalid, measured = exporter.get_finished_spans()
    assert ACCOUNT not in invalid.to_json()
    assert "gen_ai.evaluation.explanation" not in invalid.attributes
    assert "gen_ai.evaluation.score.value" not in invalid.attributes
    (failure,) = invalid.events
    assert failure.name == "eval.failed"
    assert failure.attributes["gen_ai.evaluation.name"] == "equals"
    if capture:
        assert "[REDACTED]" in failure.attributes["error"]
    else:
        assert "error" not in failure.attributes
    assert measured.attributes["gen_ai.evaluation.score.value"] == 0
    assert measured.attributes["gen_ai.evaluation.explanation"] == "Response does not match."


@pytest.mark.parametrize("raises", [False, True])
def test_local_judge_diagnostic_is_not_a_completion(publish_policy, raises):
    from fi.evals.local import HybridEvaluator

    def judge(**kwargs):
        if raises:
            raise ValueError(kwargs["query"])
        return {"error": True, "score": 0, "reason": kwargs["query"]}

    publish_policy(ContentConfig(capture_prompts=False, capture_completions=True))
    evaluator = HybridEvaluator(local_llm=SimpleNamespace(is_available=lambda: True, judge=judge))
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("test").start_as_current_span("judge"):
        result = evaluator.evaluate("custom_llm_judge", [{"query": ACCOUNT}])
    assert ACCOUNT in result.results.eval_results[0].reason
    (span,) = exporter.get_finished_spans()
    (event,) = span.events
    assert event.name == "eval.failed" and "error" not in event.attributes
    assert ACCOUNT not in span.to_json()
    assert "gen_ai.evaluation.score.value" not in span.attributes


@pytest.mark.parametrize("policy", ["unset", "default", "patterns"])
def test_eval_failure_text_follows_the_failed_call_rule(publish_policy, monkeypatch, policy):
    from fi.evals.framework.enrichment import SpanEnricher
    from fi.evals.framework.evaluators.blocking import BlockingEvaluator
    from fi.evals.framework.protocols import create_evaluation
    from fi.evals.otel import enrichment

    if policy == "default":
        publish_policy(ContentConfig())
    elif policy == "patterns":
        publish_policy(ContentConfig(redact_patterns=[ACCOUNT_PATTERN]))
    monkeypatch.setattr(enrichment, "_auto_enrichment_enabled", True)
    diagnostic = f"{ACCOUNT} provider detail"

    def evaluate(_inputs):
        raise ValueError(diagnostic)

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("test").start_as_current_span("evaluate") as span:
        assert enrichment.enrich_span_with_evaluation(
            "judge", 0, reason=diagnostic, span=span, metadata={"output_type": "error"}
        )
        result = BlockingEvaluator().evaluate_single(
            create_evaluation("metric", evaluate_fn=evaluate)(), {}
        )
        with pytest.raises(ValueError):
            with SpanEnricher("explicit"):
                raise ValueError(diagnostic)

    assert result.error == diagnostic and result.failed
    (finished,) = exporter.get_finished_spans()
    (judge,) = [e for e in finished.events if e.attributes.get("gen_ai.evaluation.name") == "judge"]
    (explicit,) = [
        e for e in finished.events
        if e.name == "eval.failed" and e.attributes.get("eval.name") == "explicit"
    ]
    assert judge.name == "eval.failed"
    for name in ("metric", "explicit"):
        assert finished.attributes[f"eval.{name}.status"] == "failed"
    errors = [
        judge.attributes.get("error"),
        finished.attributes.get("eval.metric.error"),
        explicit.attributes.get("error"),
    ]
    if policy == "patterns":
        # With redaction rules the filtered text is still exported.
        assert errors == ["[REDACTED] provider detail"] * 3
    else:
        # Without them each path keeps the failure and exports no error text.
        assert errors == [None] * 3
        assert "provider detail" not in finished.to_json()
    assert ACCOUNT not in finished.to_json()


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
