"""Regression tests for OpenTelemetry exporter initialization and setup_tracing."""

import logging
import sys
import types

import pytest

from fi.evals.otel import tracer as otel_tracer
from fi.evals.otel.config import ExporterConfig, TraceConfig, get_exporter_preset
from fi.evals.otel.types import ExporterType


class _DummySpanExporter:
    def __init__(self, endpoint=None, headers=None, timeout=None):
        self.endpoint = endpoint
        self.headers = headers
        self.timeout = timeout

    def export(self, spans):
        return None

    def shutdown(self):
        return None


def _install_stub_otlp_http(monkeypatch):
    captured = []

    class _RecordingOTLPExporter(_DummySpanExporter):
        def __init__(self, endpoint=None, headers=None, timeout=None):
            super().__init__(endpoint=endpoint, headers=headers, timeout=timeout)
            captured.append(self)

    mod = types.ModuleType("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    mod.OTLPSpanExporter = _RecordingOTLPExporter
    for pkg_name in (
        "opentelemetry.exporter",
        "opentelemetry.exporter.otlp",
        "opentelemetry.exporter.otlp.proto",
        "opentelemetry.exporter.otlp.proto.http",
    ):
        monkeypatch.setitem(sys.modules, pkg_name, types.ModuleType(pkg_name))
    monkeypatch.setitem(
        sys.modules,
        "opentelemetry.exporter.otlp.proto.http.trace_exporter",
        mod,
    )
    return captured


@pytest.mark.parametrize(
    ("exporter_type", "endpoint"),
    [
        (ExporterType.DATADOG, "https://trace.agent.datadoghq.com"),
        (ExporterType.HONEYCOMB, "https://api.honeycomb.io"),
        (ExporterType.NEWRELIC, "https://otlp.nr-data.net:4318/v1/traces"),
    ],
)
def test_datadog_honeycomb_newrelic_create_otlp_exporter(
    monkeypatch, exporter_type, endpoint
):
    captured = _install_stub_otlp_http(monkeypatch)
    cfg = ExporterConfig(
        type=exporter_type,
        endpoint=endpoint,
        headers={"x-api-key": "test-key"},
        timeout_ms=15000,
    )
    exporter = otel_tracer._create_exporter(cfg)

    assert exporter is not None
    assert len(captured) == 1
    assert captured[0].endpoint == endpoint
    assert captured[0].headers == {"x-api-key": "test-key"}


def test_custom_exporter_uses_instance_and_rejects_missing():
    dummy = _DummySpanExporter()
    exporter = otel_tracer._create_exporter(
        ExporterConfig(type=ExporterType.CUSTOM, options={"exporter": dummy})
    )
    assert exporter is dummy

    with pytest.raises(ValueError, match="ExporterType.CUSTOM"):
        otel_tracer._create_exporter(ExporterConfig(type=ExporterType.CUSTOM))


def test_setup_tracing_fails_when_no_configured_exporter_initializes(monkeypatch):
    monkeypatch.setattr(otel_tracer, "_is_initialized", False)
    monkeypatch.setattr(otel_tracer, "_tracer_provider", None)
    monkeypatch.setattr(otel_tracer, "_create_exporter", lambda cfg: None)

    cfg = TraceConfig(
        service_name="test-svc",
        exporters=[get_exporter_preset("datadog")],
    )
    with pytest.raises(RuntimeError, match="Failed to initialize any configured"):
        otel_tracer.setup_tracing(config=cfg)

    assert otel_tracer._is_initialized is False
    assert otel_tracer._tracer_provider is None


def test_setup_tracing_logs_installed_exporter_count(monkeypatch, caplog):
    monkeypatch.setattr(otel_tracer, "_is_initialized", False)
    monkeypatch.setattr(otel_tracer, "_tracer_provider", None)
    from opentelemetry import trace as otel_api_trace

    monkeypatch.setattr(otel_api_trace, "set_tracer_provider", lambda provider: None)

    dummy = _DummySpanExporter()
    calls = iter([dummy, None])
    monkeypatch.setattr(otel_tracer, "_create_exporter", lambda cfg: next(calls))

    cfg = TraceConfig(
        service_name="test-svc",
        exporters=[
            ExporterConfig(type=ExporterType.CONSOLE),
            ExporterConfig(type=ExporterType.JAEGER),
        ],
    )
    with caplog.at_level(logging.INFO, logger=otel_tracer.logger.name):
        provider = otel_tracer.setup_tracing(config=cfg)

    assert provider is not None
    assert "with 1 exporter(s)" in caplog.text
