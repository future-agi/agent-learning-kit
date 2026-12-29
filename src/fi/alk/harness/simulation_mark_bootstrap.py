"""Startup hook that stamps the simulation mark on every OpenTelemetry resource a process builds.

The sandbox copies this file into a customer process's world directory beside a
``sitecustomize.py`` that calls :func:`install`, so it runs inside the CUSTOMER's interpreter,
which has no ``fi``. It therefore uses the standard library only and is written for Python 3.9
syntax. It imports OpenTelemetry only inside a process that already uses it, to give a span asked
for before any provider was set the sandbox's provider.

Why it exists: OpenTelemetry's own environment parsing reaches ``Resource.create`` only. Code
that builds ``Resource(attributes=...)`` directly, or that names its own project, never sees
``OTEL_RESOURCE_ATTRIBUTES``, so its traces would carry neither the mark that hides test traces
from production views nor the project they must land in. This hook wraps the one constructor
every resource goes through and merges those pairs over whatever the caller passed.

When the launcher also hands the process the agent's ingest key, the hook makes the two base
OTLP span exporters, and traceAI's exporters built on them, send to our collector with that key
instead of the customer's own ``FI_API_KEY``: only the Future AGI authentication headers are
replaced, only on exports to the collector, and the customer's key stays in the environment for
the rest of their code. Those exports over HTTP refuse redirects, so the key never follows one to
another host: a redirecting collector fails the export where it can be seen.

When the sandbox names a call file, every span the process starts is also stamped with the id of
the call the sandbox is running at that moment. The stamp rides on the SDK tracer rather than a
span processor, because a provider subclass such as traceAI's may drop processors it did not add.

When the sandbox names a tool trace, each tool span the process ends is written to it with the
agent that made the call, read from the agent and tool spans any framework instrumentation marks,
so a multi-agent app is observed without changes to it; ``simulation_worker_events``, beside this file, turns the
spans into trace lines. With the observe switch on, the traceAI
instrumentor the build installed for each framework is turned on when that framework is imported,
unless the process instruments it itself. When the platform asks for measuring an agent that traces
nothing itself, ``simulation_measure``, beside this file, turns on the model SDKs' instrumentors into
a provider of its own; see that module.

It never reads or writes the customer's files and never imports their modules on its own. It does
run the next ``sitecustomize`` on the path, which is theirs, so a repository's own startup hook is
not lost behind this one; a failure of that hook is reported as Python reports it, never as ours.
A failure of this patch leaves the process as it would be without the hook and writes one fixed
line to stderr.

Framework instrumentation differs per framework, so what this hook knows about one (its instrumentor, a helper to
guard) sits in data tables only: the stated exception to the rule that harness code names no framework.
"""

from __future__ import annotations

import collections.abc
import functools
import hashlib
import hmac
import importlib
import importlib.machinery
import importlib.util
import inspect
import json
import os
import re
import shlex
import sys
import urllib.parse

_RESOURCES = "opentelemetry.sdk.resources"
_TRACE = "opentelemetry.sdk.trace"
_CALL_FILE = "FI_SIMULATION_CALL_FILE"
_CALL_KEY = "fi.simulator.call_execution_id"
_EXPORTERS = {
    "opentelemetry.exporter.otlp.proto.http.trace_exporter": False,
    "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": True,
}
_INGEST_API_KEY = "FI_SIMULATION_INGEST_API_KEY"
_INGEST_SECRET_KEY = "FI_SIMULATION_INGEST_SECRET_KEY"
_HOOK_AUTH_ENV = "ALK_HOOK_AUTH_TOKEN"
_HOOK_SIG_FIELD = "_alk_sig"
_HOOK_AUTH_TOKEN = ""
_CACHED_INGEST: tuple[str, str] | None = None
_CHILD_ENV_HOOKED = False
_HOOK_DIR = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
_NODE_TOOL_HOOK = "tool_trace_node.cjs"
_TRACES_ENDPOINT = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
_GENERIC_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
_TRACES_HEADERS = "OTEL_EXPORTER_OTLP_TRACES_HEADERS"
_GENERIC_HEADERS = "OTEL_EXPORTER_OTLP_HEADERS"
_AUTH_HEADERS = ("x-api-key", "x-secret-key")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_MARK_PREFIX = "fi.simulation."
_ORIGIN_KEY = "fi.simulation.origin"
_PROJECT_KEY = "project_name"
_PATCHED = "_alk_simulation_mark"
_LOADER = "_alk_simulation_mark_loader"
_FINDER = "_alk_simulation_mark_finder"
_CHAINED_NAME = "_alk_chained_sitecustomize"
# On ``sys`` because the kit's hook file and this module are separate modules that must agree.
_CHAINED_FLAG = "_alk_sitecustomize_chained"

_installed = False
_failed_written = False
_PATCHES: dict = {}


def _write(outcome: str) -> None:
    """Write one fixed-form stderr status line. ``failed`` at most once, so a broken merge on every
    resource the process builds cannot flood its log."""
    global _failed_written
    try:
        if outcome == "failed":
            if _failed_written:
                return
            _failed_written = True
        sys.stderr.write(f"simulation mark hook: {outcome}\n")
    except Exception:
        pass


def _read_pairs() -> dict[str, str] | None:
    """The pairs of ``OTEL_RESOURCE_ATTRIBUTES`` that are ours, parsed as the SDK parses the
    variable. The customer's own pairs are left to the SDK, whose precedence is already defined."""
    raw = os.environ.get("OTEL_RESOURCE_ATTRIBUTES")
    if not raw:
        return None
    pairs: dict[str, str] = {}
    for item in raw.split(","):
        key, separator, value = item.partition("=")
        if not separator:
            continue
        key = key.strip()
        if key == _PROJECT_KEY or key.startswith(_MARK_PREFIX):
            pairs[key] = urllib.parse.unquote(value.strip())
    if _ORIGIN_KEY not in pairs:
        return None
    return pairs


def _patch(module, pairs: dict[str, str]) -> None:
    cls = module.Resource
    original = cls.__init__
    if getattr(original, _PATCHED, False):
        return

    @functools.wraps(original)
    def wrapper(self, *args, **kwargs):
        new_args, new_kwargs = args, kwargs
        try:
            # Only attributes that can be merged are touched. Any other call reaches the
            # constructor as the caller wrote it, so it behaves as it would without the hook.
            if args:
                supplied = args[0]
                if supplied is None or isinstance(supplied, collections.abc.Mapping):
                    merged = dict(supplied or {})
                    merged.update(pairs)
                    new_args = (merged,) + args[1:]
            elif "attributes" in kwargs:
                supplied = kwargs["attributes"]
                if supplied is None or isinstance(supplied, collections.abc.Mapping):
                    merged = dict(supplied or {})
                    merged.update(pairs)
                    new_kwargs = dict(kwargs, attributes=merged)
        except Exception:
            _write("failed")
        # Outside the try: a failure of the original constructor is the caller's, not ours.
        return original(self, *new_args, **new_kwargs)

    setattr(wrapper, _PATCHED, True)
    cls.__init__ = wrapper
    _write("applied")


def _wrap_loader(loader) -> None:
    if getattr(loader, _LOADER, False):
        return
    exec_module = getattr(loader, "exec_module", None)
    if exec_module is None:
        # A third-party import hook written before ``exec_module`` existed still loads modules
        # with ``load_module``; the patch cannot land there, and the log must say the SDK is
        # going to load unmarked.
        _write("failed")
        return

    def patching_exec_module(module):
        exec_module(module)
        # One zipimporter serves every module of its archive, so the name is looked up here.
        _apply(module)

    loader.exec_module = patching_exec_module
    setattr(loader, _LOADER, True)


def _apply(module) -> None:
    try:
        patch = _PATCHES.get(module.__name__)
        if patch is not None:
            patch(module)
    except Exception:
        _write("failed")


class _MarkFinder:
    """Sits first on ``sys.meta_path`` for the life of the process, so the SDK is patched when
    it is imported later and again when it is reloaded."""

    def __init__(self) -> None:
        setattr(self, _FINDER, True)

    def find_spec(self, fullname, path=None, target=None):
        # Not removed after the first import: live-reload dev servers and test runners call
        # ``importlib.reload``, which builds a new constructor that must be patched again.
        if fullname not in _PATCHES:
            return None
        spec = None
        try:
            for finder in list(sys.meta_path):
                # The module can run twice under two names (the world directory copy and a copy
                # on the customer's own path); two finders would otherwise call each other until
                # ``RecursionError``.
                if finder is self or getattr(finder, _FINDER, False):
                    continue
                find_spec = getattr(finder, "find_spec", None)
                if find_spec is None:
                    continue
                try:
                    spec = find_spec(fullname, path, target)
                except Exception:
                    # Not ours: the import system reaches the same finder next and reports it.
                    return None
                if spec is not None:
                    break
            if spec is not None:
                _wrap_loader(spec.loader)
        except Exception:
            _write("failed")
        return spec


def get_ingest_credentials() -> tuple[str, str] | None:
    """Return captured simulation ingest credentials even after env cleanup."""
    api_key = os.environ.get(_INGEST_API_KEY)
    secret_key = os.environ.get(_INGEST_SECRET_KEY)
    if api_key and secret_key:
        return api_key, secret_key
    return _CACHED_INGEST


def sign_hook_record(record: dict) -> dict:
    """Attach a per-start HMAC tag to a hook-written JSON record when configured."""
    if not _HOOK_AUTH_TOKEN:
        return record
    payload = {key: value for key, value in record.items() if key != _HOOK_SIG_FIELD}
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")
    digest = hmac.new(
        _HOOK_AUTH_TOKEN.encode("utf-8"), canonical, hashlib.sha256
    ).hexdigest()
    return {**payload, _HOOK_SIG_FIELD: digest}


def _read_ingest() -> tuple[list[tuple[str, str]], tuple[str, int | None]] | None:
    creds = get_ingest_credentials()
    collector = _host_port(os.environ.get(_TRACES_ENDPOINT))
    if creds is None or collector is None:
        return None
    api_key, secret_key = creds
    return [(_AUTH_HEADERS[0], api_key), (_AUTH_HEADERS[1], secret_key)], collector


def _host_port(endpoint) -> tuple[str, int | None] | None:
    if not endpoint:
        return None
    # urlsplit reads "http://evil.test\@collector.test/" as host collector.test, while
    # urllib3 connects to evil.test; an endpoint with a backslash is never the collector.
    if isinstance(endpoint, str) and "\\" in endpoint:
        return None
    parts = urllib.parse.urlsplit(endpoint if "://" in endpoint else f"//{endpoint}")
    host = (parts.hostname or "").lower()
    if not host:
        return None
    return host, parts.port or _DEFAULT_PORTS.get(parts.scheme)


def _header_entries(headers) -> list[tuple[str, str]]:
    if headers is None:
        return []
    if isinstance(headers, str):
        entries = []
        for item in headers.split(","):
            name, separator, value = item.partition("=")
            if separator and name.strip():
                entries.append(
                    (
                        urllib.parse.unquote(name.strip()),
                        urllib.parse.unquote(value.strip()),
                    )
                )
        return entries
    if isinstance(headers, collections.abc.Mapping):
        return list(headers.items())
    if isinstance(headers, (list, tuple)):
        return [(name, value) for name, value in headers]
    raise TypeError("unsupported headers")


def _environment_headers() -> list[tuple[str, str]]:
    merged = {
        name.lower(): value
        for name, value in _header_entries(os.environ.get(_GENERIC_HEADERS))
    }
    merged.update(
        (name.lower(), value)
        for name, value in _header_entries(os.environ.get(_TRACES_HEADERS))
    )
    return list(merged.items())


def _with_ingest(
    entries: list[tuple[str, str]], ours: list[tuple[str, str]], lower: bool
) -> dict[str, str]:
    kept = [
        (name, value) for name, value in entries if name.lower() not in _AUTH_HEADERS
    ]
    return {(name.lower() if lower else name): value for name, value in kept + ours}


def _without_auth(bound, supplied) -> None:
    """The fail-closed form of the headers: the customer's own key is replaced by blank ones, so
    our collector refuses the span instead of storing it under the customer's project."""
    try:
        entries = (
            _environment_headers() if supplied is None else _header_entries(supplied)
        )
    except (TypeError, ValueError):
        entries = []
    kept = [
        (name, value) for name, value in entries if name.lower() not in _AUTH_HEADERS
    ]
    bound.arguments["headers"] = dict(kept + [(name, "") for name in _AUTH_HEADERS])


def _refuse_redirects(exporter) -> None:
    """Stop an HTTP exporter to our collector from following a redirect. Its session follows one
    by default and drops only ``Authorization`` on the way, so our key would reach whatever host
    the redirect names; with no redirect allowed the export fails instead. A session whose
    redirects cannot be limited gets blank keys, failing closed. Never raises."""
    try:
        session = exporter._session
        if hasattr(session, "max_redirects"):
            session.max_redirects = 0
            return
    except Exception:
        pass
    _write("failed")
    for held in (lambda: exporter._headers, lambda: exporter._session.headers):
        try:
            headers = held()
            for name in list(headers):
                if str(name).lower() in _AUTH_HEADERS:
                    headers[name] = ""
        except Exception:
            pass


def _patch_exporter(module, ingest, lower: bool) -> None:
    cls = module.OTLPSpanExporter
    original = cls.__init__
    if getattr(original, _PATCHED, False):
        return
    signature = inspect.signature(original)
    ours, collector = ingest

    @functools.wraps(original)
    def wrapper(self, *args, **kwargs):
        call_args, call_kwargs = (self,) + args, kwargs
        aimed_at_us = None
        try:
            bound = signature.bind(self, *args, **kwargs)
            endpoint = (
                bound.arguments.get("endpoint")
                or os.environ.get(_TRACES_ENDPOINT)
                or os.environ.get(_GENERIC_ENDPOINT)
            )
            if _host_port(endpoint) == collector:
                aimed_at_us = bound
                supplied = bound.arguments.get("headers")
                entries = (
                    _environment_headers()
                    if supplied is None
                    else _header_entries(supplied)
                )
                bound.arguments["headers"] = _with_ingest(entries, ours, lower)
                call_args, call_kwargs = bound.args, bound.kwargs
        except Exception:
            _write("failed")
            if aimed_at_us is not None:
                try:
                    _without_auth(aimed_at_us, aimed_at_us.arguments.get("headers"))
                    call_args, call_kwargs = aimed_at_us.args, aimed_at_us.kwargs
                except Exception:
                    pass
        # Outside the try: a failure of the original constructor is the caller's, not ours.
        result = original(*call_args, **call_kwargs)
        if aimed_at_us is not None and not lower:
            _refuse_redirects(self)
        return result

    setattr(wrapper, _PATCHED, True)
    cls.__init__ = wrapper
    _write("applied")


# traceAI's exporters and whether each is the gRPC one. They work out their headers before the
# base constructor runs and, from fi-instrumentation-otel 1.5.1, pin those headers afterwards, so
# the swap ``_patch_exporter`` makes inside the base constructor is undone. They are given our key
# as their explicit headers instead: traceAI's own rule then holds, explicit credentials win and
# the environment pair (the customer's key) is not added.
_TRACEAI = "fi_instrumentation.otel"
_TRACEAI_EXPORTERS = {"HTTPSpanExporter": False, "GRPCSpanExporter": True}
# The traceAI helpers that resolve an exporter's endpoint, and the pin step that makes them needed.
_TRACEAI_HELPERS = (
    "_get_class_signature",
    "_normalized_endpoint",
    "get_env_grpc_collector_endpoint",
)
_TRACEAI_PINS = ("_pin_http_headers", "_pin_grpc_headers")


def _traceai_endpoint(module, bound, grpc: bool):
    """The endpoint a traceAI exporter sends to, resolved by traceAI's own helpers."""
    endpoint = bound.arguments.get("endpoint")
    if endpoint is None:
        if grpc:
            endpoint = module.get_env_grpc_collector_endpoint()
        else:
            _, endpoint = module._normalized_endpoint(None)
    return endpoint


def _patch_traceai(module, ingest) -> None:
    ours, collector = ingest
    if not all(hasattr(module, name) for name in _TRACEAI_HELPERS):
        # Without the pin step the base patch already sets our key; with it, the endpoint cannot
        # be resolved as traceAI does, and the log must say the key may not be ours.
        if any(hasattr(module, name) for name in _TRACEAI_PINS):
            _write("failed")
        return
    for name, grpc in _TRACEAI_EXPORTERS.items():
        cls = getattr(module, name, None)
        if cls is None:
            continue
        original = cls.__init__
        if getattr(original, _PATCHED, False):
            continue
        # traceAI binds its arguments to the signature of the OTLP exporter it extends.
        signature = module._get_class_signature(cls.__bases__[0])

        def wrapper(self, *args, _original=original, _signature=signature, _grpc=grpc, **kwargs):
            try:
                bound = _signature.bind_partial(*args, **kwargs)
                endpoint = _traceai_endpoint(module, bound, _grpc)
            except Exception:
                # The endpoint is unknown, so nothing can be said about whose key it gets.
                _write("failed")
                return _original(self, *args, **kwargs)
            if _host_port(endpoint) != collector:
                # Not our collector: the exporter is built exactly as the caller asked.
                return _original(self, *args, **kwargs)
            try:
                entries = _header_entries(bound.arguments.get("headers"))
            except Exception:
                # The caller's other headers are dropped rather than the customer's key sent.
                _write("failed")
                entries = []
            # No environment headers here: traceAI keeps them away from Future AGI endpoints.
            bound.arguments["headers"] = _with_ingest(entries, ours, True)
            result = _original(self, *bound.args, **bound.kwargs)
            if not _grpc:
                # After traceAI's own pin step, which may set the session's headers again.
                _refuse_redirects(self)
            return result

        functools.update_wrapper(wrapper, original)
        setattr(wrapper, _PATCHED, True)
        cls.__init__ = wrapper
    _write("applied")


class _CallFile:
    def __init__(self, path: str) -> None:
        self._path = path
        self._seen = None
        self._call = None

    def current(self):
        try:
            stat = os.stat(self._path)
        except FileNotFoundError:
            return None
        seen = (stat.st_ino, stat.st_mtime_ns)
        if seen != self._seen:
            with open(self._path, encoding="utf-8") as handle:
                self._call = handle.read().split("\n", 1)[0].strip() or None
            self._seen = seen
        return self._call


def _restamp_at_end(span, call: str) -> None:
    """Set the call id again just before the span ends. It is the span's first attribute, so a
    span that outgrows its attribute limit drops it first; the last one set is the last dropped."""
    original = span.end
    if getattr(original, _PATCHED, False):
        return

    @functools.wraps(original)
    def end(*args, **kwargs):
        try:
            if span.end_time is None:
                span.set_attribute(_CALL_KEY, call)
        except Exception:
            pass
        return original(*args, **kwargs)

    setattr(end, _PATCHED, True)
    span.end = end


_TOOL_TRACE = "HARNESS_TOOL_TRACE"


def _events():
    """The worker-event module beside this one: a sibling in the customer's interpreter, from the package in ours."""
    name = "simulation_worker_events"
    return importlib.import_module(f"{__package__}.{name}" if __package__ else name)


def _patch_autogen_tools(module, path) -> None:
    _events()._patch_autogen_tools(module, path)


_MEASURE = "FI_SIMULATION_INSTRUMENT"


def _measure():
    """The module beside this one that measures an untraced agent's model calls."""
    name = "simulation_measure"
    return importlib.import_module(f"{__package__}.{name}" if __package__ else name)


_OBSERVE = "ALK_OBSERVE_FRAMEWORKS"
# A framework's top module, and the traceAI instrumentor that marks its agent and tool spans.
# The build installs the instrumentors beside the frameworks it finds installed; one that is
# missing or fails leaves that framework untraced, never the process stopped.
_INSTRUMENTORS = {
    "agents": ("traceai_openai_agents", "OpenAIAgentsInstrumentor"),
    "langchain_core": ("traceai_langchain", "LangChainInstrumentor"),
    "crewai": ("traceai_crewai", "CrewAIInstrumentor"),
    "google.adk": ("traceai_google_adk", "GoogleADKInstrumentor"),
    "autogen_agentchat": ("traceai_autogen", "AutogenInstrumentor"),
    "smolagents": ("traceai_smolagents", "SmolagentsInstrumentor"),
    "claude_agent_sdk": ("traceai_claude_agent_sdk", "ClaudeAgentInstrumentor"),
    "llama_index.core": ("traceai_llamaindex", "LlamaIndexInstrumentor"),
    "pydantic_ai": ("traceai_pydantic_ai", "PydanticAIInstrumentor"),
    "strands": ("traceai_strands", "StrandsInstrumentor"),
}


@functools.lru_cache(maxsize=1)
def _sandbox_provider():
    """A provider for a process that set none, exporting where the sandbox names."""
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider()
    if os.environ.get(_TRACES_ENDPOINT) or os.environ.get(_GENERIC_ENDPOINT):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        except Exception:
            pass
    return provider


# The tracer names LiveKit's agents framework records its own session spans under.
_LIVEKIT_TRACERS = ("livekit",)


def _patch_proxy(module) -> None:
    """Serve a span asked for before any provider is set from ours, leaving the process free to set its own."""
    cls = module.ProxyTracer
    for method in ("start_span", "start_as_current_span"):
        original = getattr(cls, method)
        if getattr(original, _PATCHED, False):
            continue

        def wrapper(self, *args, __original=original, __method=method, **kwargs):
            try:
                # LiveKit's own telemetry stays its own: a voice agent's tool calls are traced by its LiveKit hook,
                # and its session spans are never served, read or exported here.
                if getattr(module, "_TRACER_PROVIDER", None) is None and not str(
                    getattr(self, "_instrumenting_module_name", "") or ""
                ).startswith(_LIVEKIT_TRACERS):
                    tracer = _sandbox_provider().get_tracer(
                        self._instrumenting_module_name
                    )
                    return getattr(tracer, __method)(*args, **kwargs)
            except Exception:
                pass
            return __original(self, *args, **kwargs)

        functools.update_wrapper(wrapper, original)
        setattr(wrapper, _PATCHED, True)
        setattr(cls, method, wrapper)


# Beside the tool trace, which the harness removes before every call: which framework's instrumentor
# this process turned on, written once when the framework is imported, so a framework that wrote no
# span can be told from one that was never observed.
_OBSERVING = ".observing"
# The frameworks whose instrumentor did not turn on in this process.
_DECLINED = set()


def _observing(framework: str, state: str) -> None:
    """Note one framework's instrumentor state beside the tool trace; a failure is ignored."""
    path = os.environ.get(_TOOL_TRACE)
    if not path:
        return
    try:
        record = sign_hook_record({"framework": framework, "state": state})
        with open(path + _OBSERVING, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        pass


def _instrument(module, target) -> None:
    """Turn on the framework's instrumentor unless the process already has; it reads the global provider per span."""
    name, attribute = target
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        # The process turned OpenTelemetry's SDK off, so no span would come.
        _declined(module)
        return
    if name in sys.modules:
        # The process imports the instrumentor itself, and this framework import is part of
        # that: it instruments with its own settings. One that did not turn on for the hook is there already.
        if module.__name__ not in _DECLINED:
            _observing(module.__name__, "process_own")
        return
    try:
        cls = getattr(importlib.import_module(name), attribute)
    except ImportError:
        # The build could not install it: this framework's calls go unobserved, and the log says so.
        _write("unobserved " + module.__name__ + ", its instrumentor is not installed")
        _observing(module.__name__, "not_installed")
        return
    except Exception:
        _declined(module)
        return
    try:
        instrumentor = cls()
        if getattr(instrumentor, "is_instrumented_by_opentelemetry", False):
            _observing(module.__name__, "on")
            return
        instrumentor.instrument()
        # OpenTelemetry's base class declines without raising when the distribution it names is not installed. One
        # that keeps no such flag is taken at its word.
        on = getattr(instrumentor, "is_instrumented_by_opentelemetry", True)
    except Exception:
        on = False
    if not on:
        _declined(module)
        _note_if_turned_on(cls, module)
        return
    _observing(module.__name__, "on")
    _yield_to_process(cls)
    serialiser = _SERIALISERS.get(name)
    if serialiser is not None:
        _guard_serialiser(*serialiser)
    if module.__name__ == "agents":
        _keep_agents_processors()


def _declined(module) -> None:
    _DECLINED.add(module.__name__)
    _write("unobserved " + module.__name__ + ", its instrumentor did not turn on")
    _observing(module.__name__, "not_on")


def _note_if_turned_on(cls, module) -> None:
    """Note it when the process later turns on, itself, an instrumentor that did not turn on for the hook."""
    original = getattr(cls, "instrument", None)
    if original is None or getattr(original, _PATCHED, False):
        return
    noted = []

    def instrument(self, *args, __original=original, **kwargs):
        result = __original(self, *args, **kwargs)
        try:
            if not noted and getattr(self, "is_instrumented_by_opentelemetry", False):
                noted.append(True)
                _observing(module.__name__, "process_own")
        except Exception:
            pass
        return result

    functools.update_wrapper(instrument, original)
    setattr(instrument, _PATCHED, True)
    cls.instrument = instrument


# Instrumentor helpers whose failure to serialise an object into a span would fail the app's call.
_SERIALISERS = {"traceai_smolagents": ("traceai_smolagents._wrappers", "_to_dict")}


def _guard_serialiser(module_name, attribute) -> None:
    """Keep an instrumentor's serialiser from failing the app: an object it cannot serialise is recorded by name."""
    try:
        module = importlib.import_module(module_name)
        original = getattr(module, attribute)
    except Exception:
        return
    if getattr(original, _PATCHED, False):
        return

    def guarded(result, __original=original):
        try:
            return __original(result)
        except Exception:
            name = getattr(result, "name", None)
            return name if isinstance(name, str) and name else type(result).__name__

    functools.update_wrapper(guarded, original)
    setattr(guarded, _PATCHED, True)
    # Recursive calls go through the module name, so each item is guarded on its own.
    setattr(module, attribute, guarded)


def _yield_to_process(cls) -> None:
    """Let the process instrument again with its own settings, which the instrumentor would otherwise ignore."""
    original = cls.instrument
    if getattr(original, _PATCHED, False):
        return

    def instrument(self, *args, __original=original, **kwargs):
        if kwargs and getattr(self, "is_instrumented_by_opentelemetry", False):
            self.uninstrument()
        return __original(self, *args, **kwargs)

    functools.update_wrapper(instrument, original)
    setattr(instrument, _PATCHED, True)
    cls.instrument = instrument


def _keep_agents_processors() -> None:
    """Keep our processor when an OpenAI Agents app replaces its trace processors, unless the new list has its kind."""
    from agents.tracing import get_trace_provider, provider

    ours = tuple(get_trace_provider()._multi_processor._processors)
    cls = provider.SynchronousMultiTracingProcessor
    original = cls.set_processors

    def wrapper(self, processors, __original=original):
        kinds = {type(one) for one in processors}
        return __original(
            self, [*processors, *(one for one in ours if type(one) not in kinds)]
        )

    functools.update_wrapper(wrapper, original)
    cls.set_processors = wrapper


def _livekit_own(tracer) -> bool:
    """A span of LiveKit's own session telemetry (recorded on a provider of its own when LiveKit Cloud observability is
    on): never part of the app's work, so an app run opened under it is still the top of the app's work."""
    scope = getattr(tracer, "_instrumentation_scope", None) or getattr(tracer, "instrumentation_info", None)
    return str(getattr(scope, "name", "") or "").startswith(_LIVEKIT_TRACERS)


def _patch_tracer(module, path, tool_trace) -> None:
    cls = module.Tracer
    original = cls.start_span
    if getattr(original, _PATCHED, False):
        return

    call_file = _CallFile(path) if path else None
    tools = None
    if tool_trace:
        try:
            tools = _events()._ToolSpans(tool_trace)
        except ImportError:
            # The call stamp still lands; only the tool trace goes unwritten.
            _write("failed")

    @functools.wraps(original)
    def wrapper(self, *args, **kwargs):
        span = original(self, *args, **kwargs)
        try:
            call = call_file.current() if call_file is not None else None
            if call and span.is_recording():
                span.set_attribute(_CALL_KEY, call)
                _restamp_at_end(span, call)
            if tools is not None and span.is_recording() and not _livekit_own(self):
                tools.started(span)
        except Exception:
            pass
        return span

    setattr(wrapper, _PATCHED, True)
    cls.start_span = wrapper
    _write("applied")


def _report_chained_failure(err: Exception) -> None:
    """Say what Python itself says when a ``sitecustomize`` fails, in its words, so the owner of
    that hook still learns of the failure. It is theirs, not a failure of our patch, so it is
    never our ``failed`` line."""
    try:
        if sys.flags.verbose:
            sys.excepthook(*sys.exc_info())
        else:
            sys.stderr.write(
                "Error in sitecustomize; set PYTHONVERBOSE for traceback:\n%s: %s\n"
                % (err.__class__.__name__, err)
            )
    except Exception:
        pass


def _chain() -> None:
    """Run the next ``sitecustomize`` on the path: ours sits first, so a repository's or the
    environment's own hook would otherwise never run. Runs once per process, whichever hook
    file reaches it first; the flag is set before the hook runs, so it holds when that hook fails."""
    if getattr(sys, _CHAINED_FLAG, False):
        return
    try:
        setattr(sys, _CHAINED_FLAG, True)
        own_dir = os.path.dirname(os.path.realpath(__file__))
        own_hook = os.path.realpath(os.path.join(own_dir, "sitecustomize.py"))
        remaining = None
        for index, entry in enumerate(sys.path):
            try:
                if os.path.realpath(entry) == own_dir:
                    remaining = sys.path[index + 1 :]
                    break
            except Exception:
                continue
        if remaining is None:
            return
        for entry in remaining:
            try:
                spec = importlib.machinery.PathFinder.find_spec(
                    "sitecustomize", [entry]
                )
                origin = getattr(spec, "origin", None)
                # The world directory may sit on the path twice; our own file is not "next".
                if not origin or os.path.realpath(origin) == own_hook:
                    continue
                chained = importlib.util.spec_from_file_location(_CHAINED_NAME, origin)
                module = importlib.util.module_from_spec(chained)
            except Exception:
                continue
            sys.modules[_CHAINED_NAME] = module
            try:
                chained.loader.exec_module(module)
            except BaseException as err:
                sys.modules.pop(_CHAINED_NAME, None)
                if not isinstance(err, Exception):
                    raise
                _report_chained_failure(err)
            return
    except Exception:
        # Looking for the next hook must never cost the process its start.
        pass


def _hook_propagation_pairs() -> list:
    pairs = []
    if _HOOK_AUTH_TOKEN:
        pairs.append((_HOOK_AUTH_ENV, _HOOK_AUTH_TOKEN))
    if _CACHED_INGEST is not None:
        pairs.append((_INGEST_API_KEY, _CACHED_INGEST[0]))
        pairs.append((_INGEST_SECRET_KEY, _CACHED_INGEST[1]))
    return pairs


def _path_in(exe: object, cwd: object) -> str:
    """`exe` as a child started in `cwd` finds it; a bare name is left to its PATH."""
    text = os.fsdecode(exe) if isinstance(exe, (bytes, bytearray)) else str(exe or "")
    if not os.path.dirname(text) or os.path.isabs(text):
        return text
    folder = os.fsdecode(cwd) if cwd else os.getcwd()  # type: ignore[arg-type]
    return os.path.join(os.path.abspath(folder), text)


def _is_hooked_python_executable(exe: object) -> bool:
    if not exe or not sys.executable:
        return False
    text = os.fsdecode(exe) if isinstance(exe, (bytes, bytearray)) else str(exe)
    if not text:
        return False
    try:
        if text == sys.executable:
            return True
        if os.path.isabs(text) and os.path.realpath(text) == os.path.realpath(
            sys.executable
        ):
            return True
    except OSError:
        return False
    return False


def _python_argv_loads_sitecustomize(argv: object) -> bool:
    if not argv:
        return False
    items = list(argv)  # type: ignore[call-overload]
    if not items:
        return False
    skip_next = False
    for raw in items[1:]:
        arg = os.fsdecode(raw) if isinstance(raw, (bytes, bytearray)) else str(raw)
        if skip_next:
            skip_next = False
            continue
        if arg in ("-c", "-m", "-", "--") or not arg.startswith("-"):
            return True
        if arg in ("-W", "-X", "--check-hash-based-pycs"):
            skip_next = True
            continue
        if arg.startswith("--"):
            if arg == "--isolated":
                return False
            continue
        for ch in arg[1:]:
            if ch in ("S", "I", "E"):
                return False
            if ch in ("c", "m"):
                return True
            if ch in ("W", "X"):
                break
    return True


def _uv_run_python_argv(argv: object, cwd: object = None) -> list[str]:
    """The Python command in ``uv run <flags> <python> ...``, or an empty list.

    A bare name is accepted by its form; a path must lead to the interpreter running
    this process. Without ``--no-sync``, uv syncs before it starts Python and whatever
    that sync runs inherits the token; the subprocess adapter always passes ``--no-sync``.
    """
    items = [
        os.fsdecode(raw) if isinstance(raw, (bytes, bytearray)) else str(raw)
        for raw in argv or []  # type: ignore[attr-defined]
    ]
    if items[1:2] != ["run"] or os.path.basename(items[0]) not in _UV_LAUNCHERS:
        return []
    command = items[2:]
    while command and command[0] in _UV_RUN_FLAGS:
        command = command[1:]
    if not command or not _INTERPRETER.fullmatch(os.path.basename(command[0])):
        return []
    if os.path.dirname(command[0]) and not _is_hooked_python_executable(
        _path_in(command[0], cwd)
    ):
        return []
    return command


def _pythonpath_has_hook_first(pythonpath: str) -> bool:
    if not pythonpath:
        return False
    first = pythonpath.split(os.pathsep, 1)[0]
    if not first:
        return False
    try:
        return os.path.realpath(os.path.abspath(first)) == _HOOK_DIR
    except OSError:
        return False


def _should_propagate_to_child(
    executables: object, argv: object, pythonpath: str, cwd: object = None
) -> bool:
    if not _hook_propagation_pairs():
        return False
    uv_python_argv = _uv_run_python_argv(argv, cwd)
    if not _python_argv_loads_sitecustomize(uv_python_argv or argv):
        return False
    if not _pythonpath_has_hook_first(pythonpath):
        return False
    if isinstance(executables, (str, bytes, bytearray)):
        candidates = [executables]
    else:
        candidates = list(executables or [])  # type: ignore[arg-type]
    if not candidates:
        return False
    existing = []
    for cand in candidates:
        text = os.fsdecode(cand) if isinstance(cand, (bytes, bytearray)) else str(cand)
        if not uv_python_argv:
            text = _path_in(text, cwd)
        if text and os.path.exists(text):
            existing.append(text)
    if not existing:
        return False
    if uv_python_argv:
        return all(_is_launcher_outside_cwd(cand, _UV_LAUNCHERS) for cand in existing)
    return all(_is_hooked_python_executable(cand) for cand in existing)


_UV_LAUNCHERS = frozenset({"uv"})
# Copies of `_UV_RUN_FLAGS` and `_INTERPRETER` in bundle_author_v2.py: change them together.
_UV_RUN_FLAGS = frozenset({"--no-sync", "--frozen", "--locked", "--offline"})
_INTERPRETER = re.compile(r"python[0-9.]*")
_HOOKED_NODE_LAUNCHERS = frozenset(
    {"node", "nodejs", "npm", "npx", "pnpm", "yarn", "tsx", "ts-node", "bun"}
)
_LOCAL_TS_BIN_TARGETS = {
    "tsx": re.compile(r"/node_modules/tsx/dist/cli\.(?:m?js|cjs)$"),
    "ts-node": re.compile(r"/node_modules/ts-node/dist/bin(?:-[a-z-]+)?\.js$"),
}
_NODE_ENV_SHEBANG = re.compile(rb"^#![ \t]*/usr/bin/env[ \t]+node[ \t]*\r?\n?$")
_NODE_ABS_SHEBANG = re.compile(rb"^#![ \t]*(/[^\s]+/node)[ \t]*\r?\n?$")
_PNPM_SHIM_EXEC = re.compile(
    r'^exec\s+(?:"\$basedir/node"|node)\s+"\$basedir/([^"$;`&|\r\n]+)"\s+"\$@"$'
)
_PNPM_SHIM_EXPORT_NODE_PATH = re.compile(
    r'^export\s+NODE_PATH="([A-Za-z0-9._/@:+~=-]|\$basedir|\$NODE_PATH)+"$'
)
_PNPM_SHIM_FIXED_LINES = frozenset(
    {
        "#!/bin/sh",
        'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")',
        "case `uname` in",
        '*CYGWIN*) basedir=`cygpath -w "$basedir"`;;',
        '*CYGWIN*|*MINGW*|*MSYS*) basedir=`cygpath -w "$basedir"`;;',
        "*CYGWIN*|*MINGW*|*MSYS*)",
        "if command -v cygpath > /dev/null 2>&1; then",
        'basedir=`cygpath -w "$basedir"`',
        'basedir=$(cygpath -w "$basedir")',
        "fi",
        ";;",
        "esac",
        'if [ -z "$NODE_PATH" ]; then',
        "else",
        'if [ -x "$basedir/node" ]; then',
        "ret=$?",
        "exit $ret",
    }
)
# Copy of `_NODE_WORKSPACE_BIN[2]` in bundle_author_v2.py: change them together.
_WORKSPACE_BIN_SCRIPT = (
    'r="$1"; b="$2"; shift 2; '
    'if [ -x "./node_modules/.bin/$b" ]; then exec "./node_modules/.bin/$b" "$@"; fi; '
    'exec "$r/node_modules/.bin/$b" "$@"'
)


def _forbidden_dirs(
    cwd: object = None, extra: str | None = None
) -> tuple[str, ...]:
    dirs = []
    for raw in (os.getcwd(), cwd, extra):
        if not raw:
            continue
        try:
            text = os.fsdecode(raw) if isinstance(raw, (bytes, bytearray)) else str(raw)
            if text:
                dirs.append(os.path.realpath(os.path.abspath(text)))
        except OSError:
            continue
    return tuple(dirs)


def _is_inside_any_dir(target: str, dirs: tuple[str, ...]) -> bool:
    for folder in dirs:
        if target == folder or target.startswith(folder + os.sep):
            return True
    return False


def _resolve_node_on_path_outside_dirs(
    child_path: str | None,
    cwd: object = None,
    extra_forbidden: str | None = None,
) -> bool:
    """Verify the first executable ``node`` on ``child_path`` lives outside cwd/repo dirs."""
    raw_path = os.environ.get("PATH", "") if child_path is None else child_path
    if not raw_path:
        return False
    try:
        base_dir = (
            os.fsdecode(cwd)
            if isinstance(cwd, (bytes, bytearray))
            else (str(cwd) if cwd else os.getcwd())
        )
        forbidden = _forbidden_dirs(cwd, extra_forbidden)
    except OSError:
        return False
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        cand_dir = entry if os.path.isabs(entry) else os.path.join(base_dir, entry)
        cand = os.path.join(cand_dir, "node")
        try:
            if not os.path.isfile(cand) or not os.access(cand, os.X_OK):
                continue
            abs_cand = os.path.abspath(cand)
            real_cand = os.path.realpath(cand)
        except OSError:
            continue
        if _is_inside_any_dir(abs_cand, forbidden) or _is_inside_any_dir(
            real_cand, forbidden
        ):
            return False
        return True
    return False


def _is_verified_local_ts_bin(
    path_text: str,
    *,
    cwd: object = None,
    child_path: str | None = None,
) -> bool:
    """Verify ``path_text`` is a lockfile-installed ``node_modules/.bin/{tsx,ts-node}``
    (direct Node-shebang JS CLI symlink or exact pnpm POSIX shim) with no shell exfil path."""
    if not path_text:
        return False
    norm = os.path.normpath(path_text)
    base = os.path.basename(norm)
    target_re = _LOCAL_TS_BIN_TARGETS.get(base)
    if target_re is None:
        return False
    bin_dir = os.path.dirname(norm)
    if os.path.basename(bin_dir) != ".bin":
        return False
    nm_dir = os.path.dirname(bin_dir)
    if os.path.basename(nm_dir) != "node_modules":
        return False
    pkg_root = os.path.dirname(nm_dir)
    try:
        if not os.path.isfile(norm) or not os.access(norm, os.X_OK):
            return False
        real = os.path.realpath(norm).replace("\\", "/")
    except OSError:
        return False
    if target_re.search(real):
        try:
            with open(real, "rb") as handle:
                first_line = handle.readline(256)
        except OSError:
            return False
        if not first_line or (
            len(first_line) == 256 and not first_line.endswith(b"\n")
        ):
            return False
        if _NODE_ENV_SHEBANG.match(first_line):
            return _resolve_node_on_path_outside_dirs(
                child_path, cwd=cwd, extra_forbidden=pkg_root
            )
        abs_match = _NODE_ABS_SHEBANG.match(first_line)
        if abs_match is not None:
            try:
                abs_node = abs_match.group(1).decode("utf-8")
            except UnicodeDecodeError:
                return False
            return _is_launcher_outside_cwd(
                abs_node,
                frozenset({"node"}),
                cwd=cwd,
                extra_forbidden=pkg_root,
                require_executable=True,
            )
        return False
    # pnpm POSIX shell shim: reject symlinks, oversized files, planted node_modules/.bin/node,
    # or any line outside the fixed @pnpm/cmd-shim template.
    try:
        if os.path.islink(norm) or os.path.exists(os.path.join(bin_dir, "node")):
            return False
        if os.path.getsize(norm) > 8192:
            return False
        with open(norm, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except (OSError, UnicodeDecodeError):
        return False
    if not (raw.startswith("#!/bin/sh\n") or raw.startswith("#!/bin/sh\r\n")):
        return False
    exec_targets = []
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line in _PNPM_SHIM_FIXED_LINES:
            continue
        if _PNPM_SHIM_EXPORT_NODE_PATH.fullmatch(line):
            continue
        match = _PNPM_SHIM_EXEC.fullmatch(line)
        if match is not None:
            exec_targets.append(match.group(1))
            continue
        return False
    if not exec_targets:
        return False
    for rel_target in exec_targets:
        try:
            resolved = os.path.realpath(os.path.join(bin_dir, rel_target))
            if not os.path.isfile(resolved):
                return False
            if not target_re.search(resolved.replace("\\", "/")):
                return False
        except OSError:
            return False
    return _resolve_node_on_path_outside_dirs(
        child_path, cwd=cwd, extra_forbidden=pkg_root
    )


def _is_verified_workspace_ts_wrapper(
    exe: str,
    argv: object,
    cwd: object,
    child_path: str | None = None,
) -> bool:
    if not _is_launcher_outside_cwd(exe, frozenset({"sh"}), cwd=cwd):
        return False
    if not isinstance(argv, (list, tuple)) or len(argv) < 6:
        return False
    try:
        args = [
            os.fsdecode(item) if isinstance(item, (bytes, bytearray)) else str(item)
            for item in argv[:6]
        ]
    except Exception:
        return False
    if (
        os.path.basename(args[0]) != "sh"
        or args[1] != "-c"
        or args[2] != _WORKSPACE_BIN_SCRIPT
        or args[3] != "alk-node-bin"
        or not re.fullmatch(r"\.\.(?:/\.\.)*", args[4])
        or args[5] not in _LOCAL_TS_BIN_TARGETS
    ):
        return False
    try:
        base_cwd = (
            os.fsdecode(cwd)
            if isinstance(cwd, (bytes, bytearray))
            else (str(cwd) if cwd else os.getcwd())
        )
    except OSError:
        return False
    local_bin = os.path.join(base_cwd, "node_modules", ".bin", args[5])
    if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
        chosen = local_bin
    else:
        chosen = os.path.join(base_cwd, args[4], "node_modules", ".bin", args[5])
    return _is_verified_local_ts_bin(chosen, cwd=cwd, child_path=child_path)


def _is_launcher_outside_cwd(
    exe: object,
    names: frozenset[str],
    cwd: object = None,
    extra_forbidden: str | None = None,
    *,
    require_executable: bool = False,
) -> bool:
    if not exe:
        return False
    text = os.fsdecode(exe) if isinstance(exe, (bytes, bytearray)) else str(exe)
    if not text or not os.path.isabs(text):
        return False
    if os.path.basename(text).lower() not in names:
        return False
    try:
        if not os.path.isfile(text):
            return False
        if require_executable and not os.access(text, os.X_OK):
            return False
        abs_path = os.path.abspath(text)
        real = os.path.realpath(text)
        forbidden = _forbidden_dirs(cwd, extra_forbidden)
    except OSError:
        return False
    if _is_inside_any_dir(abs_path, forbidden) or _is_inside_any_dir(real, forbidden):
        return False
    return True


def _node_options_has_tool_trace_hook(node_options: str) -> bool:
    if not node_options:
        return False
    try:
        expected = os.path.realpath(os.path.join(_HOOK_DIR, _NODE_TOOL_HOOK))
    except OSError:
        return False
    try:
        tokens = shlex.split(node_options)
    except ValueError:
        tokens = node_options.split()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return False
        if (
            token in ("--import", "--loader", "--experimental-loader")
            or token.startswith(("--import=", "--loader=", "--experimental-loader="))
        ):
            return False
        is_require = False
        candidate = ""
        if token.startswith("--require="):
            is_require = True
            candidate = token.split("=", 1)[1]
        elif token in ("--require", "-r"):
            is_require = True
            if index + 1 >= len(tokens):
                return False
            index += 1
            candidate = tokens[index]
        elif token.startswith("-r") and len(token) > 2:
            is_require = True
            candidate = token[2:]
        if is_require:
            try:
                if candidate and os.path.realpath(candidate) == expected:
                    return True
            except OSError:
                pass
            return False
        index += 1
    return False


def _should_propagate_node_token(
    executables: object,
    node_options: str,
    argv: object = None,
    cwd: object = None,
    child_path: str | None = None,
) -> bool:
    if not _HOOK_AUTH_TOKEN:
        return False
    if not _node_options_has_tool_trace_hook(node_options):
        return False
    if isinstance(executables, (str, bytes, bytearray)):
        candidates = [executables]
    else:
        candidates = list(executables or [])  # type: ignore[arg-type]
    if not candidates:
        return False
    existing = []
    for cand in candidates:
        text = os.fsdecode(cand) if isinstance(cand, (bytes, bytearray)) else str(cand)
        resolved = _path_in(text, cwd)
        if resolved and os.path.exists(resolved):
            existing.append(resolved)
    if not existing:
        return False
    return all(
        _is_launcher_outside_cwd(cand, _HOOKED_NODE_LAUNCHERS, cwd=cwd)
        or _is_verified_local_ts_bin(cand, cwd=cwd, child_path=child_path)
        or _is_verified_workspace_ts_wrapper(cand, argv, cwd, child_path=child_path)
        for cand in existing
    )


def _extract_from_env_list(env_list: object, name: str) -> str:
    if env_list is None:
        return os.environ.get(name, "")
    prefix = f"{name}="
    for entry in env_list:  # type: ignore[attr-defined]
        text = os.fsdecode(entry) if isinstance(entry, (bytes, bytearray)) else str(entry)
        if text.startswith(prefix):
            return text.split("=", 1)[1]
    return ""


def _inject_env_list(env_list: object, pairs: list | None = None) -> list:
    if pairs is None:
        pairs = _hook_propagation_pairs()
    injected_keys = {k for k, _ in pairs}
    result = []
    if env_list is None:
        for k, v in os.environ.items():
            if k not in injected_keys:
                result.append(os.fsencode(k) + b"=" + os.fsencode(v))
    else:
        for entry in env_list:  # type: ignore[attr-defined]
            raw = os.fsencode(entry) if not isinstance(entry, (bytes, bytearray)) else bytes(entry)
            key = os.fsdecode(raw.split(b"=", 1)[0])
            if key not in injected_keys:
                result.append(raw)
    for k, v in pairs:
        result.append(os.fsencode(k) + b"=" + os.fsencode(v))
    return result


def _inject_env_mapping(env: object, pairs: list | None = None) -> dict:
    if pairs is None:
        pairs = _hook_propagation_pairs()
    if env is None:
        merged = dict(os.environ)
    else:
        merged = dict(env)  # type: ignore[call-overload]
    for k, v in pairs:
        merged[k] = v
    return merged


def _env_text(env: object, name: str) -> str:
    if env is None:
        return ""
    try:
        val = env.get(name, "")  # type: ignore[attr-defined]
        return os.fsdecode(val) if isinstance(val, (bytes, bytearray)) else str(val)
    except Exception:
        return ""


def _install_child_env_hooks() -> None:
    global _CHILD_ENV_HOOKED
    if _CHILD_ENV_HOOKED or not _hook_propagation_pairs():
        return
    _CHILD_ENV_HOOKED = True

    # Wrap _posixsubprocess.fork_exec (used by multiprocessing "spawn" workers
    # such as LiveKit job executors and subprocess.Popen on POSIX).
    try:
        posix_subproc = importlib.import_module("_posixsubprocess")
        orig_fork_exec = getattr(posix_subproc, "fork_exec", None)
        if orig_fork_exec is not None and not getattr(
            orig_fork_exec, "__alk_child_env__", False
        ):

            @functools.wraps(orig_fork_exec)
            def _wrapped_fork_exec(*args: object, **kwargs: object) -> object:
                args_list = list(args)
                if len(args_list) >= 6:
                    argv = args_list[0]
                    executable_list = args_list[1]
                    env_list = args_list[5]
                    pypath = _extract_from_env_list(env_list, "PYTHONPATH")
                    if _should_propagate_to_child(
                        executable_list, argv, pypath, args_list[4]
                    ):
                        pairs = _hook_propagation_pairs()
                    elif _should_propagate_node_token(
                        executable_list,
                        _extract_from_env_list(env_list, "NODE_OPTIONS"),
                        argv=argv,
                        cwd=args_list[4],
                        child_path=_extract_from_env_list(env_list, "PATH"),
                    ):
                        pairs = [(_HOOK_AUTH_ENV, _HOOK_AUTH_TOKEN)]
                    else:
                        pairs = []
                    if pairs:
                        args_list[5] = _inject_env_list(env_list, pairs)
                return orig_fork_exec(*args_list, **kwargs)

            _wrapped_fork_exec.__alk_child_env__ = True  # type: ignore[attr-defined]
            posix_subproc.fork_exec = _wrapped_fork_exec
    except Exception:
        pass

    # Wrap os.posix_spawn / os.posix_spawnp (fast path for subprocess.Popen on POSIX).
    for attr in ("posix_spawn", "posix_spawnp"):
        try:
            orig_spawn = getattr(os, attr, None)
            if orig_spawn is None or getattr(orig_spawn, "__alk_child_env__", False):
                continue

            def _make_spawn_wrapper(fn: object) -> object:
                @functools.wraps(fn)  # type: ignore[arg-type]
                def _wrapped_spawn(
                    path: object, argv: object, env: object, *rest: object, **kw: object
                ) -> object:
                    pypath = _env_text(env, "PYTHONPATH")
                    if _should_propagate_to_child(path, argv, pypath):
                        pairs = _hook_propagation_pairs()
                    elif _should_propagate_node_token(
                        path,
                        _env_text(env, "NODE_OPTIONS"),
                        argv=argv,
                        child_path=(
                            os.environ.get("PATH", "")
                            if env is None
                            else _env_text(env, "PATH")
                        ),
                    ):
                        pairs = [(_HOOK_AUTH_ENV, _HOOK_AUTH_TOKEN)]
                    else:
                        pairs = []
                    if pairs:
                        env = _inject_env_mapping(env, pairs)
                    return fn(path, argv, env, *rest, **kw)  # type: ignore[operator]

                _wrapped_spawn.__alk_child_env__ = True  # type: ignore[attr-defined]
                return _wrapped_spawn

            setattr(os, attr, _make_spawn_wrapper(orig_spawn))
        except Exception:
            pass


def install() -> None:
    global _installed, _HOOK_AUTH_TOKEN, _CACHED_INGEST
    if _installed:
        return
    _installed = True
    try:
        token = os.environ.pop(_HOOK_AUTH_ENV, "").strip()
        if token:
            _HOOK_AUTH_TOKEN = token
        api_key = os.environ.get(_INGEST_API_KEY, "")
        secret_key = os.environ.get(_INGEST_SECRET_KEY, "")
        if api_key and secret_key:
            _CACHED_INGEST = (api_key, secret_key)
        pairs = _read_pairs()
        if pairs is not None:
            _PATCHES[_RESOURCES] = functools.partial(_patch, pairs=pairs)
        call_file = os.environ.get(_CALL_FILE)
        tool_trace = os.environ.get(_TOOL_TRACE)
        if call_file or tool_trace:
            _PATCHES[_TRACE] = functools.partial(
                _patch_tracer, path=call_file, tool_trace=tool_trace
            )
        ingest = None
        try:
            # Measuring sends its spans through an exporter of its own that carries the key. The
            # standard endpoint variable is then the customer's, so their exporters are left
            # alone and the key never goes to their backend.
            if not os.environ.get(_MEASURE):
                ingest = _read_ingest()
        except ValueError:
            _write("failed")
        if ingest is not None:
            for name, lower in _EXPORTERS.items():
                _PATCHES[name] = functools.partial(
                    _patch_exporter, ingest=ingest, lower=lower
                )
            _PATCHES[_TRACEAI] = functools.partial(_patch_traceai, ingest=ingest)
        if os.environ.get(_OBSERVE) == "1" and tool_trace:
            _PATCHES["opentelemetry.trace"] = _patch_proxy
            for name, target in _INSTRUMENTORS.items():
                _PATCHES.setdefault(name, functools.partial(_instrument, target=target))
            _PATCHES["autogen_core.tools"] = functools.partial(
                _patch_autogen_tools, path=tool_trace
            )
        if os.environ.get(_MEASURE):
            _measure().register(_PATCHES, _write, pairs)
        if not _PATCHES:
            return
        # The finder goes in first so that a failed patch of an already imported module still
        # leaves a later reload to be patched.
        sys.meta_path.insert(0, _MarkFinder())
        for name in list(_PATCHES):
            if name in sys.modules:
                _apply(sys.modules[name])
    except Exception:
        _write("failed")
    finally:
        # Remove startup-only hook auth and ingest credentials before chained
        # repository sitecustomize or application code executes.
        os.environ.pop(_HOOK_AUTH_ENV, None)
        os.environ.pop(_INGEST_API_KEY, None)
        os.environ.pop(_INGEST_SECRET_KEY, None)
        _install_child_env_hooks()
        _chain()
