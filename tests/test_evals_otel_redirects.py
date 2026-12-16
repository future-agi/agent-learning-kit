"""Trace export from fi.evals.otel does not follow redirects.

The transport is stubbed at urllib3's connection pool, below every session, so nothing is
actually sent, and a redirect a session follows shows up as a second request.
"""

from __future__ import annotations

import contextlib
import http.client
import importlib.metadata
import io
import json
import logging
import sys
import types
import urllib.request
from pathlib import Path

import pytest
import requests
import urllib3
from opentelemetry.exporter.otlp.proto.http import _common as trace_exporter_common
from opentelemetry.exporter.otlp.proto.http import trace_exporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from urllib3.connectionpool import HTTPConnectionPool

from fi.evals.core import cloud_registry
from fi.evals.metrics.agents import report
from fi.evals.otel import tracer
from fi.evals.otel.config import ExporterConfig
from fi.evals.otel.types import ExporterType

# Loopback, as newer libraries require for a plain-http endpoint; the transport is
# stubbed below every session, so nothing is actually sent.
_COLLECTOR = "127.0.0.1"
_ELSEWHERE = "elsewhere.test"
_STATUSES = [301, 302, 303, 307, 308]


def _redirecting_transport(
    monkeypatch, status, location=f"http://{_ELSEWHERE}/v1/traces", content=b""
):
    """Answer the collector with a redirect to location, and anything else 200.

    Every answer carries content as its body. At urllib3's connection pool, below every
    session and adapter, so a redirect a session follows shows up as a second request.
    Returns the list of (host, headers) each request carried.
    """
    seen = []

    def urlopen(self, method, url, body=None, headers=None, **kwargs):
        seen.append((self.host, dict(headers or {})))
        answer = {"Content-Length": str(len(content))}
        code = 200
        if self.host == _COLLECTOR:
            code = status
            answer["Location"] = location
        return urllib3.HTTPResponse(
            body=io.BytesIO(content),
            headers=answer,
            status=code,
            preload_content=False,
            request_method=method,
        )

    monkeypatch.setattr(HTTPConnectionPool, "urlopen", urlopen)
    return seen


@pytest.fixture
def _collector_env(monkeypatch):
    monkeypatch.setenv("FI_API_KEY", "fake-api-key")
    monkeypatch.setenv("FI_SECRET_KEY", "fake-secret-key")
    monkeypatch.setenv("FI_BASE_URL", f"http://{_COLLECTOR}")


def _readable():
    """A finished span, built on a provider of its own."""
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    with provider.get_tracer("test").start_as_current_span("span"):
        pass
    return memory.get_finished_spans()[0]


# The exporters that send OTLP over HTTP to an endpoint from their config.
_OTLP_PLATFORMS = [ExporterType.ARIZE, ExporterType.PHOENIX, ExporterType.LANGFUSE]
_CONFIGURED = [ExporterType.OTLP_HTTP, *_OTLP_PLATFORMS]


def _config(kind, **fields):
    if kind in _CONFIGURED:
        fields.setdefault("endpoint", f"http://{_COLLECTOR}/v1/traces")
        fields.setdefault("headers", {"x-team": "a"})
    return ExporterConfig(type=kind, **fields)


# The headers each exporter sends, so a test can show the export was tried.
_SENT = {
    ExporterType.FUTUREAGI: {"x-api-key", "x-secret-key"},
    **{kind: {"x-team"} for kind in _CONFIGURED},
}


def _export(exporter):
    result = None
    with contextlib.suppress(Exception):
        result = exporter.export([_readable()])
    return result


def _library_refuses_redirects(exporter):
    """Whether the installed exporter keeps its session on its client's transport.

    Those releases (1.45.2) send every request with redirects off themselves. Opted in,
    the session is unbounded, so the redirect answer is neither followed nor refused,
    and the exporter reports it as delivered.
    """
    return not hasattr(exporter, "_session")


@pytest.fixture
def _redirect_warnings(caplog):
    """Counts the warnings logged for a refused redirect answer."""
    caplog.set_level(logging.WARNING, logger="fi.evals.otel.tracer")

    def count():
        return sum(
            1
            for r in caplog.records
            if r.name == "fi.evals.otel.tracer"
            and r.levelno == logging.WARNING
            and r.getMessage() == tracer._REDIRECT_REFUSED
        )

    return count


def _assert_not_followed(seen, kind, result, warnings=None):
    hosts = [host for host, _ in seen]
    assert hosts and set(hosts) == {_COLLECTOR}
    assert _ELSEWHERE not in hosts
    # The export was tried, so the check above is not vacuous. Zipkin takes no caller
    # headers, so for it the request reaching the collector is the evidence.
    first = {name.lower() for name in seen[0][1]}
    assert _SENT.get(kind, set()) <= first
    # A bounded session refuses the redirect answer with an error, so the export fails
    # on every exporter version and shape. None: the export raised.
    assert result != SpanExportResult.SUCCESS
    if warnings is not None:
        assert warnings() == 1


def _assert_opt_in_followed(seen, exporter, result, warnings):
    """The installed OTLP HTTP exporter, opted in, followed the redirect if it can."""
    assert tracer._exporter_session(exporter).max_redirects == (
        requests.models.DEFAULT_REDIRECT_LIMIT
    )
    if _library_refuses_redirects(exporter):
        assert [host for host, _ in seen] == [_COLLECTOR]
    else:
        assert [host for host, _ in seen] == [_COLLECTOR, _ELSEWHERE]
    # Either the redirect was followed, or (1.45) the redirect answer counts as delivered.
    assert result == SpanExportResult.SUCCESS
    # An opted-in session has no bound, so this SDK refused nothing to warn about.
    assert warnings() == 0


@pytest.mark.parametrize("kind", [ExporterType.FUTUREAGI, ExporterType.OTLP_HTTP])
@pytest.mark.parametrize("status", _STATUSES)
def test_trace_export_does_not_follow_a_redirect(
    monkeypatch, _collector_env, _redirect_warnings, kind, status
):
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(_config(kind))
    assert exporter is not None
    assert tracer._exporter_session(exporter).max_redirects == 0

    result = _export(exporter)

    _assert_not_followed(seen, kind, result, _redirect_warnings)


@pytest.mark.parametrize("kind", _OTLP_PLATFORMS)
@pytest.mark.parametrize("status", _STATUSES)
def test_otlp_platform_trace_export_does_not_follow_a_redirect(
    monkeypatch, _collector_env, _redirect_warnings, kind, status
):
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(_config(kind))
    assert exporter is not None
    assert tracer._exporter_session(exporter).max_redirects == 0

    result = _export(exporter)

    _assert_not_followed(seen, kind, result, _redirect_warnings)


# Exporters shaped like each release, so both shapes are tested whichever is installed.
# Each sends the way requests does by default, following redirects, so only the bound
# on the session it was given can refuse one.
class _StubExporter:
    def __init__(self, endpoint=None, headers=None, session=None, **kwargs):
        self._endpoint = endpoint
        self._headers = dict(headers or {})
        self._keep(session if session is not None else requests.Session())

    def export(self, spans):
        response = self._sends_through().post(
            self._endpoint, data=b"", headers=self._headers
        )
        return SpanExportResult.SUCCESS if response.ok else SpanExportResult.FAILURE


class _OnTheExporter(_StubExporter):
    """Shaped like 1.39.1 and 1.42.1."""

    def _keep(self, session):
        self._session = session

    def _sends_through(self):
        return self._session


class _OnTheTransport(_StubExporter):
    """Shaped like 1.45.2."""

    def _keep(self, session):
        self._client = types.SimpleNamespace(
            _transport=types.SimpleNamespace(_session=session)
        )

    def _sends_through(self):
        return self._client._transport._session


class _Elsewhere(_StubExporter):
    """Shaped like no known release."""

    def _keep(self, session):
        self._sender = session

    def _sends_through(self):
        return self._sender


_SHAPES = {"exporter": _OnTheExporter, "transport": _OnTheTransport}


@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("kind", [ExporterType.FUTUREAGI, *_CONFIGURED])
@pytest.mark.parametrize("status", _STATUSES)
def test_each_exporter_shape_keeps_its_session_and_does_not_follow_a_redirect(
    monkeypatch, _collector_env, _redirect_warnings, shape, kind, status
):
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", _SHAPES[shape])
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(_config(kind))
    assert isinstance(exporter, _SHAPES[shape])
    assert exporter._sends_through().max_redirects == 0
    assert tracer._exporter_session(exporter) is exporter._sends_through()

    result = _export(exporter)

    _assert_not_followed(seen, kind, result, warnings=_redirect_warnings)


@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("status", _STATUSES)
def test_each_exporter_shape_that_opts_in_follows_the_redirect(
    monkeypatch, _collector_env, _redirect_warnings, shape, status
):
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", _SHAPES[shape])
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(
        _config(ExporterType.OTLP_HTTP, follow_redirects=True)
    )
    assert isinstance(exporter, _SHAPES[shape])

    result = _export(exporter)

    assert [host for host, _ in seen] == [_COLLECTOR, _ELSEWHERE]
    assert result == SpanExportResult.SUCCESS
    # An opted-in session has no bound, so nothing was refused to warn about.
    assert _redirect_warnings() == 0


# Each stub shape, and the installed exporter (None: nothing replaced).
_SHAPES_AND_INSTALLED = {**_SHAPES, "installed": None}


def _built(monkeypatch, shape, **fields):
    if _SHAPES_AND_INSTALLED[shape] is not None:
        monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", _SHAPES_AND_INSTALLED[shape])
    exporter = tracer._create_exporter(_config(ExporterType.OTLP_HTTP, **fields))
    assert exporter is not None
    return exporter


@pytest.mark.parametrize("shape", sorted(_SHAPES_AND_INSTALLED))
def test_a_refused_redirect_is_reported_once_per_exporter(
    monkeypatch, _collector_env, _redirect_warnings, shape
):
    seen = _redirecting_transport(monkeypatch, 307)
    exporter = _built(monkeypatch, shape)

    _export(exporter)
    _export(exporter)

    # Both exports were tried and refused, and the second added no warning.
    assert [host for host, _ in seen] == [_COLLECTOR, _COLLECTOR]
    assert _redirect_warnings() == 1


@pytest.mark.parametrize("shape", sorted(_SHAPES_AND_INSTALLED))
def test_an_export_without_a_redirect_reports_nothing(
    monkeypatch, _collector_env, _redirect_warnings, shape
):
    # The collector answers 200, with a Location that is not a redirect.
    seen = _redirecting_transport(monkeypatch, 200)
    exporter = _built(monkeypatch, shape)

    result = _export(exporter)

    assert [host for host, _ in seen] == [_COLLECTOR]
    assert result == SpanExportResult.SUCCESS
    assert _redirect_warnings() == 0


def _installed_version():
    try:
        return importlib.metadata.version("opentelemetry-exporter-otlp-proto-http")
    except Exception:
        return "(version unknown)"


@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("kind", [ExporterType.FUTUREAGI, *_CONFIGURED])
def test_an_unknown_exporter_shape_builds_nothing_and_says_so(
    monkeypatch, _collector_env, caplog, follow, kind
):
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", _Elsewhere)
    seen = _redirecting_transport(monkeypatch, 307)

    with caplog.at_level(logging.WARNING, logger="fi.evals.otel.tracer"):
        exporter = tracer._create_exporter(_config(kind, follow_redirects=follow))

    assert exporter is None
    assert seen == []
    ours = [r for r in caplog.records if r.name == "fi.evals.otel.tracer"]
    disabled = [r for r in ours if "Trace export is disabled" in r.getMessage()]
    assert len(disabled) == 1
    assert disabled[0].levelno == logging.WARNING
    assert _installed_version() in disabled[0].getMessage()
    # Nothing else is logged at warning or above for it (FUTUREAGI's ignored opt-in aside).
    others = [r for r in ours if r not in disabled and r.levelno >= logging.WARNING]
    assert all("follow_redirects is ignored" in r.getMessage() for r in others)


# The session the environment configures for the OTLP HTTP exporter. The exporter's own
# loader runs; only the lookup it makes is stubbed, so no package has to be installed.
_SESSION_VARS = {
    "general": "OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER",
    "traces": "OTEL_PYTHON_EXPORTER_OTLP_HTTP_TRACES_CREDENTIAL_PROVIDER",
}
_MARKER = ("x-provider", "fake-provider-marker")


class _Marked(requests.auth.AuthBase):
    def __call__(self, request):
        request.headers[_MARKER[0]] = _MARKER[1]
        return request


def _marked_session():
    session = requests.Session()
    session.auth = _Marked()
    return session


class _EntryPoint:
    def __init__(self, factory):
        self._factory = factory

    def load(self):
        return self._factory


def _configured_session(monkeypatch, var, factory):
    """Configure a session for the exporter through var; factory makes it.

    factory None configures one that is not there. Returns the sessions made.
    """
    made = []

    def make():
        session = factory()
        made.append(session)
        return session

    for name in _SESSION_VARS.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(_SESSION_VARS[var], "stub")
    found = [] if factory is None else [_EntryPoint(make)]
    monkeypatch.setattr(trace_exporter_common, "entry_points", lambda **params: found)
    return made


@pytest.mark.parametrize("var", sorted(_SESSION_VARS))
@pytest.mark.parametrize("kind", [ExporterType.FUTUREAGI, *_CONFIGURED])
@pytest.mark.parametrize("status", _STATUSES)
def test_trace_export_keeps_its_configured_session_and_does_not_follow_a_redirect(
    monkeypatch, _collector_env, _redirect_warnings, var, kind, status
):
    made = _configured_session(monkeypatch, var, _marked_session)
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(_config(kind))
    assert exporter is not None
    [session] = made
    assert tracer._exporter_session(exporter) is session
    assert session.max_redirects == 0

    result = _export(exporter)

    _assert_not_followed(seen, kind, result, _redirect_warnings)
    assert seen[0][1].get(_MARKER[0]) == _MARKER[1]


@pytest.mark.parametrize("var", sorted(_SESSION_VARS))
@pytest.mark.parametrize("status", _STATUSES)
def test_an_exporter_that_opts_in_keeps_its_configured_session_and_follows_the_redirect(
    monkeypatch, _collector_env, _redirect_warnings, var, status
):
    made = _configured_session(monkeypatch, var, _marked_session)
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(
        _config(ExporterType.OTLP_HTTP, follow_redirects=True)
    )
    assert exporter is not None
    [session] = made
    assert tracer._exporter_session(exporter) is session

    result = _export(exporter)

    _assert_opt_in_followed(seen, exporter, result, _redirect_warnings)
    assert seen[0][1].get(_MARKER[0]) == _MARKER[1]


@pytest.mark.parametrize("var", sorted(_SESSION_VARS))
@pytest.mark.parametrize("status", _STATUSES)
def test_the_futureagi_exporter_keeps_its_configured_session_and_ignores_the_opt_in(
    monkeypatch, _collector_env, _redirect_warnings, var, status
):
    made = _configured_session(monkeypatch, var, _marked_session)
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(
        _config(ExporterType.FUTUREAGI, follow_redirects=True)
    )
    assert exporter is not None
    [session] = made
    assert tracer._exporter_session(exporter) is session
    assert session.max_redirects == 0

    result = _export(exporter)

    _assert_not_followed(seen, ExporterType.FUTUREAGI, result, _redirect_warnings)
    assert seen[0][1].get(_MARKER[0]) == _MARKER[1]


def _fails():
    raise RuntimeError("stub cannot make a session")


_UNLOADABLE = {"missing": None, "raises": _fails, "not-a-session": object}


@pytest.mark.parametrize("var", sorted(_SESSION_VARS))
@pytest.mark.parametrize("how", sorted(_UNLOADABLE))
@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("kind", [ExporterType.FUTUREAGI, *_CONFIGURED])
def test_a_configured_session_that_cannot_be_loaded_builds_no_exporter(
    monkeypatch, _collector_env, var, how, follow, kind
):
    _configured_session(monkeypatch, var, _UNLOADABLE[how])
    seen = _redirecting_transport(monkeypatch, 307)

    assert tracer._create_exporter(_config(kind, follow_redirects=follow)) is None
    assert seen == []


@pytest.mark.parametrize("status", _STATUSES)
def test_an_exporter_that_opts_in_follows_the_redirect(
    monkeypatch, _collector_env, _redirect_warnings, status
):
    seen = _redirecting_transport(monkeypatch, status)
    exporter = tracer._create_exporter(
        _config(ExporterType.OTLP_HTTP, follow_redirects=True)
    )
    assert exporter is not None

    result = _export(exporter)

    _assert_opt_in_followed(seen, exporter, result, _redirect_warnings)


@pytest.mark.parametrize("status", _STATUSES)
def test_the_futureagi_exporter_ignores_the_opt_in(
    monkeypatch, _collector_env, caplog, _redirect_warnings, status
):
    seen = _redirecting_transport(monkeypatch, status)
    with caplog.at_level(logging.WARNING, logger="fi.evals.otel.tracer"):
        exporter = tracer._create_exporter(
            _config(ExporterType.FUTUREAGI, follow_redirects=True)
        )
    assert exporter is not None
    assert any("follow_redirects is ignored" in r.getMessage() for r in caplog.records)
    assert tracer._exporter_session(exporter).max_redirects == 0

    result = _export(exporter)

    _assert_not_followed(seen, ExporterType.FUTUREAGI, result, _redirect_warnings)


def _sessionless(real):
    class Sessionless(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._session = None

    return Sessionless


def _own_session(real):
    class OwnSession(real):
        def __init__(self, *args, **kwargs):
            kwargs.pop("session", None)
            super().__init__(*args, **kwargs)

    return OwnSession


@pytest.mark.parametrize("make", [_sessionless, _own_session], ids=["none", "other"])
@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("kind", [ExporterType.FUTUREAGI, ExporterType.OTLP_HTTP])
def test_an_exporter_without_the_given_session_is_not_built(
    monkeypatch, _collector_env, make, follow, kind
):
    seen = _redirecting_transport(monkeypatch, 307)
    built = []
    replaced = make(trace_exporter.OTLPSpanExporter)

    class Recorded(replaced):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", Recorded)

    assert tracer._create_exporter(_config(kind, follow_redirects=follow)) is None
    # The exporter was made, so it is the check on its session that refused it.
    assert len(built) == 1
    assert seen == []


@pytest.mark.parametrize("holds", ["none", "other"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("follow", [False, True])
def test_each_exporter_shape_without_the_given_session_is_not_built(
    monkeypatch, _collector_env, holds, shape, follow
):
    seen = _redirecting_transport(monkeypatch, 307)
    built = []

    class Replaced(_SHAPES[shape]):
        def _keep(self, session):
            super()._keep(None if holds == "none" else requests.Session())
            built.append(self)

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", Replaced)

    exporter = tracer._create_exporter(
        _config(ExporterType.OTLP_HTTP, follow_redirects=follow)
    )

    assert exporter is None
    assert len(built) == 1
    assert seen == []


@pytest.mark.parametrize("session", [None, object()])
def test_refusing_redirects_without_a_session_raises(session):
    with pytest.raises(RuntimeError):
        tracer._refuse_redirects(session)


def test_refusing_redirects_bounds_only_that_session():
    session = requests.Session()

    tracer._refuse_redirects(session)

    assert session.max_redirects == 0
    assert len(session.hooks["response"]) == 1
    assert requests.Session().max_redirects == requests.models.DEFAULT_REDIRECT_LIMIT
    assert requests.Session().hooks["response"] == []


@pytest.mark.parametrize("status", _STATUSES)
def test_a_plain_session_still_follows_the_same_redirect(monkeypatch, status):
    seen = _redirecting_transport(monkeypatch, status)

    requests.Session().post(f"http://{_COLLECTOR}/v1/traces", headers={"x-team": "a"})

    assert [host for host, _ in seen] == [_COLLECTOR, _ELSEWHERE]
    assert seen[1][1].get("x-team") == "a"


def test_exporters_built_elsewhere_keep_their_default_redirects(_collector_env):
    tracer._create_exporter(_config(ExporterType.FUTUREAGI))
    tracer._create_exporter(_config(ExporterType.OTLP_HTTP))

    default = requests.models.DEFAULT_REDIRECT_LIMIT
    elsewhere = tracer._exporter_session(trace_exporter.OTLPSpanExporter())
    assert elsewhere.max_redirects == default
    assert requests.Session().max_redirects == default


# Neither kit-tests install has the Zipkin exporter, so these skip in the main step; a
# later step installs it and runs them, failing if any skips.
def _zipkin(follow):
    pytest.importorskip("opentelemetry.exporter.zipkin.json")
    return tracer._create_exporter(
        ExporterConfig(
            type=ExporterType.ZIPKIN,
            endpoint=f"http://{_COLLECTOR}/api/v2/spans",
            follow_redirects=follow,
        )
    )


@pytest.mark.parametrize("status", _STATUSES)
def test_zipkin_trace_export_does_not_follow_a_redirect(monkeypatch, status):
    seen = _redirecting_transport(monkeypatch, status)
    exporter = _zipkin(False)
    assert exporter is not None
    assert exporter.session.max_redirects == 0

    result = _export(exporter)

    _assert_not_followed(seen, ExporterType.ZIPKIN, result)


@pytest.mark.parametrize("status", _STATUSES)
def test_a_zipkin_exporter_that_opts_in_follows_the_redirect(monkeypatch, status):
    seen = _redirecting_transport(monkeypatch, status)
    exporter = _zipkin(True)
    assert exporter is not None
    assert exporter.session.max_redirects == requests.models.DEFAULT_REDIRECT_LIMIT

    result = _export(exporter)

    assert [host for host, _ in seen] == [_COLLECTOR, _ELSEWHERE]
    assert result == SpanExportResult.SUCCESS


def test_ci_runs_this_file():
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "sdk-smoke.yml"
    text = workflows.read_text(encoding="utf-8")
    # A whole line of the main pytest list, so the Zipkin step's node ids do not count.
    assert "tests/test_evals_otel_redirects.py" in {line.strip().rstrip("\\").strip() for line in text.splitlines()}
    for name in (
        "test_zipkin_trace_export_does_not_follow_a_redirect",
        "test_a_zipkin_exporter_that_opts_in_follows_the_redirect",
    ):
        assert f"tests/test_evals_otel_redirects.py::{name}" in text


# The agent-report evaluation hook calls through urllib, so it is stubbed at
# http.client's connection, below every urllib opener, and a redirect an opener
# follows shows up as a second request.
_HOOK_PATH = "/hook"
_HOOK_LOCATIONS = {
    "other-host": f"http://{_ELSEWHERE}/hook",
    "same-host": f"http://{_COLLECTOR}/moved",
}


class _Socket:
    def __init__(self, raw):
        self._raw = raw

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self._raw)


def _redirecting_connection(monkeypatch, status, location):
    """Answer the hook path on the collector with a redirect to location, and anything else 200.

    Returns the list of (host, path, headers) each request carried.
    """
    seen = []
    scored = json.dumps({"score": 1.0}).encode("utf-8")

    class Connection(http.client.HTTPConnection):
        def request(self, method, url, body=None, headers=None, **kwargs):
            seen.append((self.host, url, dict(headers or {})))
            if (self.host, url) == (_COLLECTOR, _HOOK_PATH):
                head = f"HTTP/1.1 {status} Redirect\r\nLocation: {location}\r\n"
                self._answer = (head + "Content-Length: 0\r\n\r\n").encode("ascii")
            else:
                head = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                head += f"Content-Length: {len(scored)}\r\n\r\n"
                self._answer = head.encode("ascii") + scored

        def getresponse(self):
            response = http.client.HTTPResponse(_Socket(self._answer))
            response.begin()
            return response

    # A proxy from the environment would take the request elsewhere.
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    return seen


def _hook(path, method):
    return {
        "name": "judge",
        "endpoint": f"http://{_COLLECTOR}{path}",
        "method": method,
        "timeout": 5,
        "headers": {"x-team": "a"},
        "auth": {"type": "bearer", "token": "fake-token"},
    }


def _run_hook(hook):
    config = report.AgentReportEvalConfig(evaluation_hooks=[hook])
    return report._evaluation_hook_metrics({}, config)


@pytest.mark.parametrize("method", ["POST", "GET"])
@pytest.mark.parametrize("where", sorted(_HOOK_LOCATIONS))
@pytest.mark.parametrize("status", _STATUSES)
def test_an_evaluation_hook_does_not_follow_a_redirect(monkeypatch, status, where, method):
    seen = _redirecting_connection(monkeypatch, status, _HOOK_LOCATIONS[where])

    [result] = _run_hook(_hook(_HOOK_PATH, method))

    assert [(host, path) for host, path, _ in seen] == [(_COLLECTOR, _HOOK_PATH)]
    # The call was tried, so the check above is not vacuous.
    assert {"x-team", "authorization"} <= {name.lower() for name in seen[0][2]}
    assert result.score == 0.0
    assert result.reason.startswith("Evaluation hook failed")
    assert result.details["evaluation_hook_trace"]["success"] is False


def test_an_evaluation_hook_without_a_redirect_still_scores(monkeypatch):
    seen = _redirecting_connection(monkeypatch, 302, _HOOK_LOCATIONS["other-host"])

    [result] = _run_hook(_hook("/scored", "POST"))

    assert [(host, path) for host, path, _ in seen] == [(_COLLECTOR, "/scored")]
    assert result.score == 1.0
    assert result.details["evaluation_hook_trace"]["success"] is True


@pytest.mark.parametrize("status", _STATUSES)
def test_a_default_urllib_opener_still_follows_the_same_redirect(monkeypatch, status):
    if status == 308 and sys.version_info < (3, 11):
        pytest.skip("urllib follows 308 from Python 3.11")
    seen = _redirecting_connection(monkeypatch, status, _HOOK_LOCATIONS["other-host"])
    request = urllib.request.Request(
        f"http://{_COLLECTOR}{_HOOK_PATH}", headers={"x-team": "a"}, method="GET"
    )

    with urllib.request.build_opener().open(request, timeout=5) as response:
        response.read()

    assert [host for host, _, _ in seen] == [_COLLECTOR, _ELSEWHERE]
    assert {name.lower(): value for name, value in seen[1][2].items()}["x-team"] == "a"


# The cloud eval registry loads through requests, so it reuses the urllib3 stub above.
_REGISTRY_LOCATIONS = {
    "other-host": f"http://{_ELSEWHERE}/sdk/api/v1/get-evals/",
    "same-host": f"http://{_COLLECTOR}/sdk/api/v1/get-evals/",
}


# Every answer, the redirect and whatever it points at, is a valid registry body. So a
# load that followed the redirect, or read the body of the redirect answer itself,
# would succeed with this entry instead of failing.
_REGISTRY_BODY = json.dumps(
    {"result": [{"name": "toxicity", "config": {"required_keys": ["output"]}}]}
).encode("utf-8")
_REGISTRY_URL = f"http://{_COLLECTOR}/sdk/api/v1/get-evals/"


def _load_registry():
    return cloud_registry.load_registry(
        f"http://{_COLLECTOR}", "fake-api-key", "fake-secret-key"
    )


@pytest.mark.parametrize("where", sorted(_REGISTRY_LOCATIONS))
@pytest.mark.parametrize("status", _STATUSES)
def test_the_cloud_eval_registry_does_not_follow_a_redirect(monkeypatch, status, where):
    monkeypatch.setattr(cloud_registry, "_CACHE", {})
    seen = _redirecting_transport(
        monkeypatch, status, _REGISTRY_LOCATIONS[where], _REGISTRY_BODY
    )

    loaded = _load_registry()

    hosts = [host for host, _ in seen]
    # One request, so not even a same-host Location was asked for.
    assert hosts == [_COLLECTOR]
    assert _ELSEWHERE not in hosts
    # The load was tried, so the check above is not vacuous.
    assert {"x-api-key", "x-secret-key"} <= {name.lower() for name in seen[0][1]}
    # The redirect answer carried a readable registry, and none of it was taken.
    assert loaded == {}
    assert cloud_registry._CACHE == {}


def test_the_cloud_eval_registry_without_a_redirect_still_loads(monkeypatch):
    monkeypatch.setattr(cloud_registry, "_CACHE", {})
    seen = _redirecting_transport(
        monkeypatch, 200, _REGISTRY_LOCATIONS["other-host"], _REGISTRY_BODY
    )

    loaded = _load_registry()

    assert [host for host, _ in seen] == [_COLLECTOR]
    assert list(loaded) == ["toxicity"]
    assert cloud_registry._CACHE == {
        ("http://" + _COLLECTOR, "fake-api-key", "fake-secret-key"): loaded
    }


@pytest.mark.parametrize("status", _STATUSES)
def test_a_plain_request_to_the_registry_follows_the_same_redirect(monkeypatch, status):
    seen = _redirecting_transport(
        monkeypatch, status, _REGISTRY_LOCATIONS["other-host"], _REGISTRY_BODY
    )

    response = requests.get(_REGISTRY_URL, headers={"x-api-key": "fake-api-key"}, timeout=5)

    # What the registry load refuses, a default request does: it reaches the target.
    assert [host for host, _ in seen] == [_COLLECTOR, _ELSEWHERE]
    assert response.json()["result"][0]["name"] == "toxicity"


@pytest.mark.parametrize("status", _STATUSES)
def test_a_redirect_answer_is_not_an_http_error_without_the_registry_status_check(
    monkeypatch, status
):
    seen = _redirecting_transport(
        monkeypatch, status, _REGISTRY_LOCATIONS["other-host"], _REGISTRY_BODY
    )

    response = requests.get(_REGISTRY_URL, timeout=5, allow_redirects=False)

    # Turning redirects off alone leaves a readable answer that raise_for_status accepts,
    # so only the registry's own status check can make the load fail.
    assert [host for host, _ in seen] == [_COLLECTOR]
    response.raise_for_status()
    assert response.json()["result"][0]["name"] == "toxicity"
