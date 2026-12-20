"""Measures the model calls of an agent that traces nothing itself.

The platform asks for this (``FI_SIMULATION_INSTRUMENT``) only for an agent whose source names no
tracing, so that every run has the models, tokens and timing a fix is judged on. The build
installed traceAI's instrumentor beside each SDK below that the agent's own install holds, with
every installed version pinned, and skipped one that would not fit; that skip is the preflight. A
missing instrumentor here therefore means its calls go unmeasured, never a failed start.

When the agent first imports one of the SDKs, its instrumentor is turned on into a provider of our
own, never the global one, so any tracing the agent sets up itself is left as it is. Only those
instrumentors' spans leave the process, with the model, tokens and timing kept. The instrumentors
hide prompts and replies; our exporter also drops tool definitions, span events and error text,
and the resource holds the simulation's own attributes only. They go to the address the sandbox
names under the agent's ingest key, and the mark hook stamps each with the call it belongs to.

A model call this cannot see makes the process ``partial``: one through an SDK with no instrumentor
here, through an SDK the agent instruments itself, or a raw HTTP request (httpx, http.client or
aiohttp) to a model API: a public one, or a host the platform names (``FI_SIMULATION_MODEL_HOSTS``,
such as its model gateway). A span stamped ``fi.simulation.instrumentation=partial`` goes out with
that call, and every span after it carries the stamp, so the platform reads the call's cost as
unknown, never as too low.

Like the mark hook beside it, it runs in the customer's interpreter: standard library only until
the agent imports an SDK, and Python 3.9 syntax.
"""

from __future__ import annotations

import atexit
import functools
import importlib
import os
import signal
import sys
import threading
import time
import urllib.parse

INSTRUMENT = "FI_SIMULATION_INSTRUMENT"
_ENDPOINT = "FI_SIMULATION_TRACES_ENDPOINT"
_INGEST_API_KEY = "FI_SIMULATION_INGEST_API_KEY"
_INGEST_SECRET_KEY = "FI_SIMULATION_INGEST_SECRET_KEY"
_CALL_FILE = "FI_SIMULATION_CALL_FILE"
# The hosts the platform names as the agent's model endpoints: its model gateway, which every
# hosted model call goes to, and any model base URL the agent declares.
_MODEL_HOSTS_ENV = "FI_SIMULATION_MODEL_HOSTS"
STATE_KEY = "fi.simulation.instrumentation"
PARTIAL = "partial"
# Each SDK's top module, and the traceAI instrumentor the build installs beside it.
SDK_INSTRUMENTORS = {
    "openai": ("traceai_openai", "OpenAIInstrumentor"),
    "anthropic": ("traceai_anthropic", "AnthropicInstrumentor"),
}
# Our own scope, for the span that says a call went unmeasured.
SCOPE = "alk_simulation_measure"
# The SDK instrumentors' scopes: a model API request inside one of their spans is the SDK's own.
_SDK_SCOPES = frozenset(name for name, _attribute in SDK_INSTRUMENTORS.values())
# Model SDKs this cannot measure whose calls the wire check may not see: some reach no HTTP
# client it watches, and google-genai pointed at the model gateway sends to a host it does not
# know.
_UNSEEN_SDKS = (
    "google.generativeai",
    "google.genai",
    "vertexai",
    "google.cloud.aiplatform",
)
# Model API hosts: a request to one outside an SDK span is a model call nothing here measured.
_MODEL_HOSTS = frozenset(
    {
        "api.openai.com",
        "api.anthropic.com",
        "generativelanguage.googleapis.com",
        "api.mistral.ai",
        "api.cohere.ai",
        "api.cohere.com",
        "api.groq.com",
        "api.together.xyz",
        "api.fireworks.ai",
        "openrouter.ai",
        "api.deepseek.com",
        "api.x.ai",
        "api.perplexity.ai",
        "api.cerebras.ai",
        "api.replicate.com",
    }
)
_MODEL_HOST_SUFFIXES = (".openai.azure.com", "aiplatform.googleapis.com")
# Spans leave within this of ending, so the world reset's SIGTERM after a reply finds few waiting.
_BATCH_DELAY_MS = 200
# How long a flush may hold the process at SIGTERM or exit; the sandbox kills it after 5 s.
_FLUSH_MS = 2000


def _ingest_credentials() -> tuple[str, str] | None:
    api_key = os.environ.get(_INGEST_API_KEY)
    secret_key = os.environ.get(_INGEST_SECRET_KEY)
    if api_key and secret_key:
        return api_key, secret_key
    try:
        import simulation_mark_bootstrap

        return simulation_mark_bootstrap.get_ingest_credentials()
    except Exception:
        return None
# How often a process that reads partial looks for a new call to mark. A call nothing here sees
# (an SDK over gRPC, say, or one imported before the first call) would otherwise send no span.
_WATCH_S = 0.25
_PATCHED = "_alk_simulation_measure"

_lock = threading.Lock()
_state = {
    "partial": False,
    "provider": None,
    "resource": {},
    "model_hosts": frozenset(),
    # Our own export's host and path, which is never a model call even on a shared host.
    "export": ("", ""),
    # The process whose watcher runs: a forked child has none, though it copies this.
    "watching": None,
}
_flagged_calls: set = set()
_write = None


def _after_fork() -> None:
    # The thread holding the old lock and the parent's watcher may not exist here.
    global _lock
    _lock = threading.Lock()
    _state["watching"] = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def register(patches: dict, write, mark) -> bool:
    """Add this module's patches to the mark hook's, when the sandbox asks for measuring, names
    where its spans go, and gives the simulation's mark: the resource pairs (the mark and the
    hidden project) that are the only ones a measured span carries. Returns whether it did."""
    global _write
    if os.environ.get(INSTRUMENT) != "traceai":
        return False
    creds = _ingest_credentials()
    if not (mark and os.environ.get(_ENDPOINT) and creds is not None):
        # Without the mark its spans would read as production traces, so nothing is measured.
        write("failed")
        return False
    _write = write
    _state["resource"] = dict(mark)
    _state["model_hosts"] = frozenset(
        host
        for host in (
            _normal_host(one) for one in os.environ.get(_MODEL_HOSTS_ENV, "").split(",")
        )
        if host
    )
    export = urllib.parse.urlsplit(os.environ[_ENDPOINT])
    _state["export"] = (_normal_host(export.hostname), export.path or "/")
    for name, target in SDK_INSTRUMENTORS.items():
        patches.setdefault(name, functools.partial(_instrument_sdk, target=target))
    for name in _UNSEEN_SDKS:
        patches.setdefault(name, _unseen_sdk)
    patches.setdefault("httpx", _patch_httpx)
    # openai 3, and the OpenAI Agents SDK from 0.24, send through httpx2, whose clients have the
    # same send.
    patches.setdefault("httpx2", _patch_httpx)
    patches.setdefault("http.client", _patch_http_client)
    # aiohttp has an HTTP stack of its own, which sends through none of the above.
    patches.setdefault("aiohttp", _patch_aiohttp)
    atexit.register(_flush)
    _flush_on_sigterm()
    return True


def _say(line: str) -> None:
    if _write is not None:
        _write(line)


def _provider():
    """Our provider, made once. Only the SDK instrumentors and the unmeasured-call span use it,
    so only their spans leave: a framework's own model span (LangChain's, say) goes to the
    provider the process or the mark hook serves, and a call made through a framework and its
    SDK is billed once."""
    with _lock:
        provider = _state["provider"]
        if provider is not None:
            return provider
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import (
            ReadableSpan,
            SpanLimits,
            SpanProcessor,
            TracerProvider,
        )
        from opentelemetry.sdk.trace.export import (
            BatchSpanProcessor,
            SpanExporter,
            SpanExportResult,
        )
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON
        from opentelemetry.trace import Status

        class _Stamp(SpanProcessor):
            """Stamps a span started after an unmeasured call was seen."""

            def on_start(self, span, parent_context=None):
                if _state["partial"]:
                    span.set_attribute(STATE_KEY, PARTIAL)

            # It holds nothing to flush. The base returns None up to opentelemetry-sdk 1.41,
            # and the provider's flush stops at the first processor that does not return
            # True, so the batch after it would never be sent.
            def force_flush(self, timeout_millis=30000):
                return True

        def _measured_only(span):
            kept = _kept_attributes(span.attributes)
            if kept is None and not span.events and not span.status.description:
                return span
            return ReadableSpan(
                name=span.name,
                context=span.context,
                parent=span.parent,
                resource=span.resource,
                attributes=span.attributes if kept is None else kept,
                # An exception event holds the error's message and stack trace.
                events=(),
                links=span.links,
                kind=span.kind,
                # The call still reads as failed, without the error's text.
                status=Status(span.status.status_code),
                start_time=span.start_time,
                end_time=span.end_time,
                instrumentation_scope=span.instrumentation_scope,
            )

        class _MeasuredOnly(SpanExporter):
            """Sends each span with the model, the tokens and the timing only (_KEPT_KEYS). It
            drops whatever else the instrumentors keep, which no TraceConfig flag hides: the
            agent's tool definitions, error text an older fi-instrumentation keeps, and
            context the agent or a library set around the call. Only our exporter is wrapped;
            the agent's own are not."""

            def __init__(self, exporter):
                self._exporter = exporter

            def export(self, spans):
                try:
                    result = self._exporter.export(
                        [_measured_only(span) for span in spans]
                    )
                except Exception:
                    _note_export_gap("export raised an error")
                    raise
                if result is not SpanExportResult.SUCCESS:
                    _note_export_gap("export failed")
                return result

            def shutdown(self):
                self._exporter.shutdown()

            def force_flush(self, timeout_millis=30000):
                return self._exporter.force_flush(timeout_millis)

        api_key, secret_key = _ingest_credentials() or ("", "")
        exporter = OTLPSpanExporter(
            endpoint=os.environ[_ENDPOINT],
            headers={
                "x-api-key": api_key,
                "x-secret-key": secret_key,
            },
        )
        # This exporter's session follows no redirects. Keep it that way; see the
        # redirect tests. Without a session to configure, nothing is measured.
        session = getattr(exporter, "_session", None)
        if session is None or not hasattr(session, "max_redirects"):
            raise RuntimeError("span exporter has no session to bound")
        session.max_redirects = 0
        # The simulation's pairs only. Resource.create would also read the agent's own
        # OTEL_RESOURCE_ATTRIBUTES and OTEL_SERVICE_NAME, and the collector stores every
        # resource attribute with the span.
        # The agent's OTEL_TRACES_SAMPLER and OTEL_SDK_DISABLED are for its own tracing. Read
        # here, they would turn measuring off, and its calls would read as costing nothing.
        # So are its OTEL_*_LIMIT settings: a low attribute limit would drop the tokens. The
        # SDK's own defaults, set here, are not read from the environment.
        limits = SpanLimits(
            max_attributes=128,
            max_events=128,
            max_links=128,
            max_span_attributes=128,
            max_event_attributes=128,
            max_link_attributes=128,
            max_attribute_length=SpanLimits.UNSET,
            max_span_attribute_length=SpanLimits.UNSET,
        )
        provider = TracerProvider(
            resource=Resource(_state["resource"]),
            sampler=ALWAYS_ON,
            span_limits=limits,
        )
        provider._disabled = False
        provider.add_span_processor(_Stamp())
        class _TrackedBatchSpanProcessor(BatchSpanProcessor):
            """Marks the measurement partial if the queue is full and drops a span."""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                inner = getattr(self, "_batch_processor", None)
                self._tracked_max_queue_size = kwargs.get(
                    "max_queue_size",
                    getattr(
                        self,
                        "max_queue_size",
                        getattr(inner, "_max_queue_size", 2048),
                    ),
                )

            def _span_queue(self):
                queue = getattr(self, "queue", None)
                if queue is not None:
                    return queue
                inner = getattr(self, "_batch_processor", None)
                return getattr(inner, "_queue", None) if inner is not None else None

            def on_end(self, span):
                queue = self._span_queue()
                max_size = self._tracked_max_queue_size
                if (
                    queue is not None
                    and max_size is not None
                    and len(queue) >= max_size
                ):
                    _note_export_gap("measurement span queue overflowed")
                super().on_end(span)

        provider.add_span_processor(
            _TrackedBatchSpanProcessor(
                _MeasuredOnly(exporter), schedule_delay_millis=_BATCH_DELAY_MS
            )
        )
        _state["provider"] = provider
        return provider


# The only attributes a measured span carries: what fi-collector reads for its model, provider,
# kind, tokens and cost, and the call id and partial mark. Everything else stays in the process:
# the request's tool definitions, error text, and whatever the instrumentors copy from the
# context (traceAI's session, user, metadata, tags and prompt template).
_KEPT_KEYS = frozenset(
    {
        "llm.model_name",
        "llm.request.model",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.provider.name",
        "gen_ai.system",
        "llm.system",
        "llm.vendor",
        "llm.provider",
        "fi.span.kind",
        "gen_ai.span.kind",
        "llm.request.type",
        "openinference.span.kind",
        "gen_ai.operation.name",
        "fi.normalization.profile",
        "fi.simulator.call_execution_id",
        STATE_KEY,
    }
)
# Counts and prices only.
_KEPT_PREFIXES = (
    "gen_ai.usage.",
    "llm.token_count.",
    "llm.usage.",
    "gen_ai.cost.",
    "llm.cost.",
)


def _kept_attributes(attributes):
    """The span's measured attributes, or None when it carries no other."""
    if not attributes:
        return None
    kept = {
        name: value
        for name, value in attributes.items()
        if name in _KEPT_KEYS or name.startswith(_KEPT_PREFIXES)
    }
    return None if len(kept) == len(attributes) else kept


def _hidden_content():
    """The instrumentor settings that keep prompts, replies and error text out of every span."""
    from fi_instrumentation import TraceConfig

    flags = dict(
        hide_llm_invocation_parameters=True,
        hide_inputs=True,
        hide_outputs=True,
        hide_input_messages=True,
        hide_output_messages=True,
        hide_input_images=True,
        hide_input_text=True,
        hide_output_text=True,
        hide_embedding_vectors=True,
    )
    try:
        return TraceConfig(hide_error_details=True, **flags)
    except TypeError:
        # An older fi-instrumentation has no such setting and keeps error text; our exporter
        # drops it.
        return TraceConfig(**flags)


def _instrument_sdk(module, target) -> None:
    """Turn the SDK's instrumentor on into our provider, unless the process instruments it itself."""
    name, attribute = target
    if name in sys.modules:
        _say("unmeasured " + module.__name__ + ", its instrumentor was already imported")
        _mark_partial()
        return
    try:
        instrumentor = getattr(importlib.import_module(name), attribute)()
        config = _hidden_content()
    except ImportError:
        # The build could not install it: this SDK's calls go unmeasured, so none reads as free.
        _say("unmeasured " + module.__name__ + ", its instrumentor is not installed")
        _mark_partial()
        return
    if getattr(instrumentor, "is_instrumented_by_opentelemetry", False):
        _say("unmeasured " + module.__name__ + ", it is already instrumented")
        _mark_partial()
        return
    try:
        instrumentor.instrument(tracer_provider=_provider(), config=config)
    except Exception:
        instrumentor = None
    # An instrumentor that finds the SDK's version outside its range declines without raising.
    if not getattr(instrumentor, "is_instrumented_by_opentelemetry", False):
        _say("unmeasured " + module.__name__ + ", its instrumentor did not turn on")
        _mark_partial()
        return
    _yield_to_process(type(instrumentor), module.__name__)


def _yield_to_process(cls, sdk: str) -> None:
    """Let the process instrument the SDK itself in place of ours. Its first instrument() call
    takes ours off, with or without arguments: with none, the instrumentor would stay on our
    provider and the process's own tracing would get nothing. The SDK's calls are then the
    process's to trace, not ours to measure, so the process reads partial."""
    original = cls.instrument
    if getattr(original, _PATCHED, False):
        return
    ours = [True]

    def instrument(self, *args, __original=original, **kwargs):
        if ours[0]:
            ours[0] = False
            if getattr(self, "is_instrumented_by_opentelemetry", False):
                self.uninstrument()
            _say("unmeasured " + sdk + ", the agent instruments it itself")
            _mark_partial()
        return __original(self, *args, **kwargs)

    functools.update_wrapper(instrument, original)
    setattr(instrument, _PATCHED, True)
    cls.instrument = instrument


def _unseen_sdk(module) -> None:
    _say("unmeasured " + module.__name__ + ", no instrumentor covers it")
    _mark_partial()


def _current_call():
    path = os.environ.get(_CALL_FILE)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().split("\n", 1)[0].strip() or None
    except OSError:
        return None


def _note_export_gap(reason: str) -> None:
    with _lock:
        if _state["partial"]:
            return
        _state["partial"] = True
    _say("unmeasured spans, " + reason)
    _mark_partial()


def _mark_partial() -> None:
    """Every span from now on is stamped, and every call from now on gets a span that says so:
    the one running now, and each later one as it starts."""
    _state["partial"] = True
    _mark_current_call()
    _watch_calls()


def _watch_calls() -> None:
    with _lock:
        if _state["watching"] == os.getpid():
            return
        _state["watching"] = os.getpid()

    def watch():
        while True:
            time.sleep(_WATCH_S)
            _mark_current_call()

    threading.Thread(target=watch, name="alk-simulation-measure", daemon=True).start()


def _mark_current_call() -> None:
    call = _current_call()
    if call is None:
        return
    with _lock:
        if call in _flagged_calls:
            return
        _flagged_calls.add(call)
    try:
        # The mark hook stamps the call on the span as it starts.
        span = (
            _provider()
            .get_tracer(SCOPE)
            .start_span("unmeasured model call", attributes={STATE_KEY: PARTIAL})
        )
        span.end()
    except Exception:
        # Without the SDK the build installs, nothing can go out: the call sends no span at all,
        # which the platform reads as unknown too.
        _say("unmeasured model call, no exporter")


def _normal_host(host) -> str:
    return (host or "").strip().lower().rstrip(".")


def _is_model_host(host) -> bool:
    host = _normal_host(host)
    if host in _MODEL_HOSTS or host in _state["model_hosts"]:
        return True
    if host.endswith(_MODEL_HOST_SUFFIXES):
        return True
    return host.startswith("bedrock-runtime.") and host.endswith(".amazonaws.com")


def _inside_sdk_span() -> bool:
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        scope = getattr(span, "instrumentation_scope", None)
        return bool(
            span.is_recording() and scope is not None and scope.name in _SDK_SCOPES
        )
    except Exception:
        return False


def _seen_request(target_of, client, args, kwargs) -> None:
    try:
        host, path = target_of(client, args, kwargs)
        if (
            _is_model_host(host)
            and (_normal_host(host), path) != _state["export"]
            and not _inside_sdk_span()
        ):
            _mark_partial()
    except Exception:
        _say("failed")


def _wrap(cls, method: str, target_of) -> None:
    original = getattr(cls, method)
    if getattr(original, _PATCHED, False):
        return

    @functools.wraps(original)
    def wrapper(self, *args, **kwargs):
        _seen_request(target_of, self, args, kwargs)
        return original(self, *args, **kwargs)

    setattr(wrapper, _PATCHED, True)
    setattr(cls, method, wrapper)


def _request_target(_client, args, kwargs):
    """The host and path an httpx or httpx2 request goes to."""
    request = args[0] if args else kwargs.get("request")
    url = getattr(request, "url", None)
    return getattr(url, "host", None), getattr(url, "path", "")


def _patch_httpx(module) -> None:
    _wrap(module.Client, "send", _request_target)
    _wrap(module.AsyncClient, "send", _request_target)


def _connection_target(connection, args, kwargs):
    """The host and path an http.client request goes to. The host is the URL's when it is sent
    whole, as through an HTTP proxy, else the tunnel's, as through an HTTPS proxy, else the
    connection's."""
    url = args[1] if len(args) > 1 else kwargs.get("url")
    url = url if isinstance(url, str) else ""
    if "://" in url:
        parts = urllib.parse.urlsplit(url)
        return parts.hostname, parts.path
    host = getattr(connection, "_tunnel_host", None) or connection.host
    return host, url.split("?", 1)[0]


def _patch_http_client(module) -> None:
    # Every standard-library request starts here: urllib.request's, and urllib3's under
    # requests and botocore.
    _wrap(module.HTTPConnection, "putrequest", _connection_target)


def _session_target(session, args, kwargs):
    """The host and path an aiohttp request goes to. A relative URL goes to the session's base
    URL's host."""
    url = args[1] if len(args) > 1 else kwargs.get("str_or_url")
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.hostname:
        return parts.hostname, parts.path
    base = urllib.parse.urlsplit(str(getattr(session, "_base_url", None) or ""))
    return base.hostname, parts.path


def _patch_aiohttp(module) -> None:
    # Every aiohttp request starts here, its WebSocket connections' too.
    _wrap(module.ClientSession, "_request", _session_target)


def _flush() -> None:
    provider = _state["provider"]
    if provider is None:
        return
    try:
        provider.force_flush(_FLUSH_MS)
    except Exception:
        pass


def _flush_on_sigterm() -> None:
    """Flush before the default SIGTERM ends the process: the sandbox sends one at each reset,
    often within a second of the agent's reply. A process that sets its own handler later keeps
    it, and the flush at exit covers its orderly shutdown."""
    if threading.current_thread() is not threading.main_thread():
        return
    try:
        previous = signal.getsignal(signal.SIGTERM)
    except (ValueError, OSError):
        return
    if previous is signal.SIG_IGN:
        return

    def on_term(signum, frame):
        _flush()
        if callable(previous):
            previous(signum, frame)
            return
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        signal.signal(signal.SIGTERM, on_term)
    except (ValueError, OSError):
        pass
