"""
OpenTelemetry Tracer Setup.

Factory functions and utilities for setting up OpenTelemetry
tracing with LLM-specific processors and exporters.
"""

from typing import Any, Dict, Optional
from contextlib import contextmanager
import logging
import os

from .config import (
    TraceConfig,
    ExporterConfig,
    SamplingStrategy,
)
from . import content_policy
from .content_policy import redaction_patterns, reset_content_policy, set_content_policy
from .types import ExporterType, ProcessorType
from .processors import (
    OTEL_AVAILABLE,
    CompositeSpanProcessor,
    LLMSpanProcessor,
    EvaluationSpanProcessor,
    CostSpanProcessor,
)

logger = logging.getLogger(__name__)

# Global tracer provider instance
_tracer_provider: Optional[Any] = None
_is_initialized = False


def setup_tracing(
    config: Optional[TraceConfig] = None,
    service_name: Optional[str] = None,
    project_name: Optional[str] = None,
    otlp_endpoint: Optional[str] = None,
    **kwargs,
) -> Any:
    """
    Set up OpenTelemetry tracing for LLM applications.

    This is the main entry point for configuring OTEL tracing.
    It creates exporters, processors, and a tracer provider.

    Args:
        config: Full TraceConfig, or None to use defaults/env vars
        service_name: Service name (overrides config)
        otlp_endpoint: OTLP endpoint (overrides config)
        **kwargs: Additional arguments passed to TraceConfig

    Returns:
        The configured TracerProvider

    Example:
        # Simple setup with environment variables
        setup_tracing(service_name="my-llm-service")

        # Full configuration
        from fi.evals.otel import TraceConfig, ExporterConfig, ExporterType

        config = TraceConfig(
            service_name="my-service",
            exporters=[
                ExporterConfig(type=ExporterType.OTLP_GRPC, endpoint="localhost:4317"),
                ExporterConfig(type=ExporterType.CONSOLE),
            ],
        )
        setup_tracing(config)
    """
    global _tracer_provider, _is_initialized

    if not OTEL_AVAILABLE:
        logger.warning(
            "OpenTelemetry SDK not available. Install with: "
            "pip install opentelemetry-sdk opentelemetry-exporter-otlp"
        )
        return None

    # Build configuration
    if config is None:
        config = _build_config_from_env(service_name, otlp_endpoint, **kwargs)
    else:
        # Override with explicit args
        if service_name:
            config.service_name = service_name
        if otlp_endpoint:
            config.exporters = [ExporterConfig(
                type=ExporterType.OTLP_GRPC,
                endpoint=otlp_endpoint,
            )]

    config.content.validate()  # also catches changes made after construction
    set_content_policy(config.content)  # instrumentors read it at call time

    if not config.enabled:
        logger.info("Tracing is disabled")
        return None

    # Import OTEL components
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.resources import Resource, SERVICE_NAME

    # Create resource
    resource_attrs = {
        SERVICE_NAME: config.service_name,
        "service.version": config.service_version or "unknown",
        "deployment.environment": config.deployment_environment,
        **config.resource.attributes,
    }

    # Always set trace source
    resource_attrs["fi.trace.source"] = "traceai"

    # Auto-inject FutureAGI project attributes when using FUTUREAGI exporter
    has_fi_exporter = any(
        e.type == ExporterType.FUTUREAGI for e in config.exporters
    )
    if has_fi_exporter:
        import json as _json
        import uuid as _uuid
        resource_attrs.setdefault(
            "project_name",
            project_name or os.environ.get("FI_PROJECT_NAME", config.service_name),
        )
        resource_attrs.setdefault("project_type", "observe")
        resource_attrs.setdefault(
            "project_version_name",
            os.environ.get("FI_PROJECT_VERSION_NAME", "v1"),
        )
        resource_attrs.setdefault("project_version_id", str(_uuid.uuid4()))
        resource_attrs.setdefault("eval_tags", _json.dumps([]))
        resource_attrs.setdefault("metadata", _json.dumps({}))

    resource = Resource.create(resource_attrs)

    # Create tracer provider
    provider = TracerProvider(
        resource=resource,
        sampler=_create_sampler(config),
    )

    # Add exporters
    installed_exporters = 0
    for exporter_config in config.exporters:
        exporter = _create_exporter(exporter_config)
        if exporter:
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            provider.add_span_processor(BatchSpanProcessor(exporter))
            installed_exporters += 1

    if config.exporters and installed_exporters == 0:
        raise RuntimeError(
            "Failed to initialize any configured OpenTelemetry exporter"
        )

    # Add custom processors
    custom_processors = _create_custom_processors(config)
    if custom_processors:
        provider.add_span_processor(custom_processors)

    # Set as global provider
    trace.set_tracer_provider(provider)
    _tracer_provider = provider
    _is_initialized = True

    logger.info(
        f"OpenTelemetry tracing initialized for '{config.service_name}' "
        f"with {installed_exporters} exporter(s)"
    )

    return provider


def _build_config_from_env(
    service_name: Optional[str] = None,
    otlp_endpoint: Optional[str] = None,
    **kwargs,
) -> TraceConfig:
    """Build TraceConfig from environment variables."""
    # Service name
    service_name = service_name or os.getenv("OTEL_SERVICE_NAME", "llm-service")

    # OTLP endpoint
    endpoint = otlp_endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")

    # Build exporters
    exporters = []
    if endpoint:
        exporters.append(ExporterConfig(
            type=ExporterType.OTLP_GRPC,
            endpoint=endpoint,
            headers=_parse_headers(os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "")),
        ))
    else:
        # Default to console
        exporters.append(ExporterConfig(type=ExporterType.CONSOLE))

    return TraceConfig(
        service_name=service_name,
        exporters=exporters,
        deployment_environment=os.getenv("OTEL_DEPLOYMENT_ENVIRONMENT", "development"),
        **kwargs,
    )


def _parse_headers(headers_str: str) -> Dict[str, str]:
    """Parse headers from comma-separated key=value string."""
    if not headers_str:
        return {}

    headers = {}
    for pair in headers_str.split(","):
        if "=" in pair:
            key, value = pair.split("=", 1)
            headers[key.strip()] = value.strip()
    return headers


def _create_sampler(config: TraceConfig) -> Any:
    """Create a sampler based on configuration."""
    from opentelemetry.sdk.trace.sampling import (
        ALWAYS_ON,
        ALWAYS_OFF,
        TraceIdRatioBased,
        ParentBased,
    )

    if config.sampling_strategy == SamplingStrategy.ALWAYS_ON:
        return ALWAYS_ON
    elif config.sampling_strategy == SamplingStrategy.ALWAYS_OFF:
        return ALWAYS_OFF
    elif config.sampling_strategy == SamplingStrategy.RATIO:
        return TraceIdRatioBased(config.sampling_ratio)
    elif config.sampling_strategy == SamplingStrategy.PARENT_BASED:
        return ParentBased(TraceIdRatioBased(config.sampling_ratio))
    else:
        return ALWAYS_ON


def _create_exporter(config: ExporterConfig) -> Optional[Any]:
    """Create an exporter based on configuration."""
    try:
        if config.type == ExporterType.CONSOLE:
            from opentelemetry.sdk.trace.export import ConsoleSpanExporter
            return ConsoleSpanExporter()

        elif config.type == ExporterType.OTLP_GRPC:
            # gRPC has no HTTP redirects to follow, so this exporter is left as it is.
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,
            )
            return OTLPSpanExporter(
                endpoint=config.endpoint or "localhost:4317",
                headers=config.headers or None,
                insecure=config.insecure,
                timeout=config.timeout_ms // 1000,
            )

        elif config.type == ExporterType.OTLP_HTTP:
            return _otlp_http_exporter(
                follow_redirects=config.follow_redirects is True,
                endpoint=config.endpoint or "http://localhost:4318/v1/traces",
                headers=config.headers or None,
                timeout=config.timeout_ms // 1000,
            )

        elif config.type == ExporterType.JAEGER:
            # The Thrift agent exporter sends over UDP, so there is no redirect to follow.
            try:
                from opentelemetry.exporter.jaeger.thrift import JaegerExporter
                return JaegerExporter(
                    agent_host_name=config.endpoint.split(":")[0] if config.endpoint else "localhost",
                    agent_port=int(config.endpoint.split(":")[1]) if config.endpoint and ":" in config.endpoint else 6831,
                )
            except ImportError:
                logger.warning("Jaeger exporter not available. Install opentelemetry-exporter-jaeger")
                return None

        elif config.type == ExporterType.ZIPKIN:
            try:
                import requests
                from opentelemetry.exporter.zipkin.json import ZipkinExporter

                # A session of its own, so bounding it changes no other session.
                session = requests.Session()
                if config.follow_redirects is not True:
                    _refuse_redirects(session)
                exporter = ZipkinExporter(
                    endpoint=config.endpoint or "http://localhost:9411/api/v2/spans",
                    session=session,
                )
                if getattr(exporter, "session", None) is not session:
                    raise RuntimeError("span exporter has no session to bound")
                return exporter
            except ImportError:
                logger.warning("Zipkin exporter not available. Install opentelemetry-exporter-zipkin")
                return None

        elif config.type in (
            ExporterType.ARIZE,
            ExporterType.PHOENIX,
            ExporterType.LANGFUSE,
            ExporterType.DATADOG,
            ExporterType.HONEYCOMB,
            ExporterType.NEWRELIC,
        ):
            # These platforms support OTLP over HTTP
            return _otlp_http_exporter(
                follow_redirects=config.follow_redirects is True,
                endpoint=config.endpoint,
                headers=config.headers or None,
                timeout=config.timeout_ms // 1000,
            )

        elif config.type == ExporterType.CUSTOM:
            custom_exporter = config.options.get("exporter")
            if custom_exporter is None or not callable(getattr(custom_exporter, "export", None)):
                raise ValueError(
                    "ExporterType.CUSTOM requires a span exporter instance in options['exporter']"
                )
            return custom_exporter

        elif config.type == ExporterType.FUTUREAGI:
            # Use OTLP HTTP for FutureAGI backend. Its export never follows redirects.
            if config.follow_redirects:
                logger.warning(
                    "follow_redirects is ignored for the FUTUREAGI exporter: "
                    "trace export does not follow redirects"
                )
            if config.endpoint:
                endpoint = config.endpoint
            else:
                base = os.environ.get("FI_BASE_URL", "https://api.futureagi.com")
                endpoint = f"{base.rstrip('/')}/tracer/v1/traces"
            # Auto-inject FI auth headers if not provided
            headers = config.headers
            if not headers:
                api_key = os.environ.get("FI_API_KEY", "")
                secret_key = os.environ.get("FI_SECRET_KEY", "")
                if api_key and secret_key:
                    headers = {
                        "X-Api-Key": api_key,
                        "X-Secret-Key": secret_key,
                    }
            return _otlp_http_exporter(
                follow_redirects=False,
                endpoint=endpoint,
                headers=headers or None,
            )

        else:
            raise ValueError(f"Unsupported exporter type: {config.type}")

    except ValueError:
        raise
    except ImportError as e:
        logger.warning(f"Failed to create exporter {config.type}: {e}")
        return None
    except Exception as e:
        logger.error(f"Error creating exporter {config.type}: {e}")
        return None


def _otlp_http_exporter(follow_redirects: bool = False, **kwargs: Any) -> Any:
    """An OTLP HTTP span exporter that keeps its configured session.

    Trace export does not follow redirects. Keep it that way; see the redirect tests.
    follow_redirects=True (ExporterConfig.follow_redirects) leaves this one exporter's
    session unbounded. Some exporter versions (e.g. 1.45) never follow redirects and
    report a redirect answer as delivered, so in that case no warning is logged.
    The exporter keeps the session the environment configures for it, loaded as
    the exporter itself loads it, and that session is bounded too; with none configured
    it gets a new one. A configured session that cannot be loaded, or an exporter that
    does not send through the session given here, raises, so _create_exporter builds
    none and nothing is exported. An exporter version that keeps its session in no
    place _exporter_session knows builds none either, and says so in a warning.
    """
    import requests
    from opentelemetry.exporter.otlp.proto.http import trace_exporter

    # The configured session if there is one, as the exporter would load it, else a new
    # one per exporter.
    session = trace_exporter._load_session_from_envvar(
        trace_exporter._OTEL_PYTHON_EXPORTER_OTLP_HTTP_TRACES_CREDENTIAL_PROVIDER
    ) or requests.Session()
    if not follow_redirects:
        _refuse_redirects(session)
    exporter = trace_exporter.OTLPSpanExporter(session=session, **kwargs)
    sent_through = _exporter_session(exporter)
    if sent_through is _UNKNOWN_SHAPE:
        logger.warning(
            "Trace export is disabled: opentelemetry-exporter-otlp-proto-http %s is an "
            "exporter version this SDK does not support",
            _otlp_http_version(),
        )
        return None
    if sent_through is not session:
        raise RuntimeError("span exporter has no session to bound")
    return exporter


# _exporter_session's answer for an exporter that keeps its session in no known place.
_UNKNOWN_SHAPE = object()


def _exporter_session(exporter: Any) -> Any:
    """The session an OTLP HTTP span exporter sends through.

    Older releases (1.39.1, 1.42.1) keep it on the exporter; newer ones (1.45.2) on the
    transport of the exporter's client. None when that place holds none, _UNKNOWN_SHAPE
    when neither place is there.
    """
    if hasattr(exporter, "_session"):
        return exporter._session
    transport = getattr(getattr(exporter, "_client", None), "_transport", None)
    if transport is not None and hasattr(transport, "_session"):
        return transport._session
    return _UNKNOWN_SHAPE


def _otlp_http_version() -> str:
    try:
        from importlib.metadata import version

        return version("opentelemetry-exporter-otlp-proto-http")
    except Exception:
        return "(version unknown)"


def _refuse_redirects(session: Any) -> None:
    """Make this session follow no redirect.

    This session only: every other session keeps its default. Without a session to
    bound it raises. The session refuses a redirect answer with an error, so the export
    fails on every supported exporter version. The response hook runs before that error,
    so the first refused answer is logged, once per session.
    """
    if session is None or not hasattr(session, "max_redirects"):
        raise RuntimeError("span exporter has no session to bound")
    session.max_redirects = 0
    warned: list = []

    def warn_once_on_redirect(response: Any, *args: Any, **kwargs: Any) -> None:
        refused = response.is_redirect or (
            300 <= response.status_code < 400 and "location" in response.headers
        )
        if refused and not warned:
            warned.append(True)
            logger.warning(_REDIRECT_REFUSED)

    session.hooks["response"].append(warn_once_on_redirect)


_REDIRECT_REFUSED = "trace export endpoint answered a redirect; spans were not delivered"


def _create_custom_processors(config: TraceConfig) -> Optional[CompositeSpanProcessor]:
    """Create custom span processors based on configuration."""
    processors = []

    # Check for processor configs
    processor_types = {p.type for p in config.processors if p.enabled}

    # LLM processor
    if ProcessorType.LLM in processor_types:
        processors.append(LLMSpanProcessor(
            capture_prompts=config.content.capture_prompts,
            capture_completions=config.content.capture_completions,
            max_content_length=config.content.max_content_length,
            redact_patterns=redaction_patterns(config.content),
        ))

    # Evaluation processor
    if config.evaluation.enabled:
        processors.append(EvaluationSpanProcessor(
            metrics=config.evaluation.metrics,
            sample_rate=config.evaluation.sample_rate,
            async_evaluation=config.evaluation.async_evaluation,
            timeout_ms=config.evaluation.timeout_ms,
            cache_enabled=config.evaluation.cache_enabled,
            cache_ttl_seconds=config.evaluation.cache_ttl_seconds,
            evaluator_model=config.evaluation.evaluator_model,
        ))

    # Cost processor
    if config.cost.enabled:
        processors.append(CostSpanProcessor(
            custom_pricing=None,  # Could extend config for this
            alert_threshold_usd=config.cost.alert_threshold_usd,
        ))

    if not processors:
        return None

    return CompositeSpanProcessor(processors)


def get_tracer(name: str = "fi.evals") -> Any:
    """
    Get a tracer instance.

    Args:
        name: Tracer name (typically module name)

    Returns:
        Tracer instance
    """
    if not OTEL_AVAILABLE:
        return _NoOpTracer()

    from opentelemetry import trace
    return trace.get_tracer(name)


def get_current_span() -> Any:
    """Get the current active span."""
    if not OTEL_AVAILABLE:
        return None

    from opentelemetry import trace
    return trace.get_current_span()


def is_tracing_enabled() -> bool:
    """Check if tracing is enabled and initialized."""
    return _is_initialized and _tracer_provider is not None


def _record_span_error(span, error, error_filter=None):
    if not OTEL_AVAILABLE:
        return
    # Imported here: the instrumentors package imports this module.
    from .instrumentors._stream import _failure, _record_failure

    # The same rule as provider create calls: the status carries the error text only
    # when the request's error filter allows it, else the type; the event names the type.
    _record_failure(span, _failure(error, error_filter, "Call failed"), error)


@contextmanager
def _start_span(tracer, name, *, attributes=None, capture_prompts=None, capture_completions=None):
    # The error text decision uses the policy in force when the span starts.
    error_filter = content_policy.stream_filters(capture_prompts, capture_completions).error
    # Otherwise OTEL records the escaping exception again, without redaction.
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield span
        except BaseException as error:
            try:
                _record_span_error(span, error, error_filter)
            except Exception:
                logger.debug("Could not record the span failure")
            raise


@contextmanager
def trace_llm_call(
    name: str,
    model: Optional[str] = None,
    system: Optional[str] = None,
    **attributes,
):
    """
    Context manager for tracing an LLM call.

    Creates a span with LLM-specific attributes.

    Args:
        name: Span name
        model: Model name
        system: Provider system (openai, anthropic, etc.)
        **attributes: Additional span attributes

    Yields:
        The active span

    Example:
        with trace_llm_call("chat", model="gpt-4", system="openai") as span:
            response = client.chat.completions.create(...)
            span.set_attribute("gen_ai.usage.input_tokens", response.usage.prompt_tokens)
    """
    from .conventions import GenAIAttributes, OPERATION_CHAT

    tracer = get_tracer()

    # Build initial attributes
    span_attrs = {
        GenAIAttributes.SPAN_KIND: "LLM",
        GenAIAttributes.OPERATION_NAME: OPERATION_CHAT,
    }
    if model:
        span_attrs[GenAIAttributes.REQUEST_MODEL] = model
    if system:
        span_attrs[GenAIAttributes.PROVIDER_NAME] = system
    span_attrs.update(attributes)

    with _start_span(tracer, name, attributes=span_attrs) as span:
        yield span


def shutdown_tracing() -> None:
    """Shutdown the tracer provider and flush pending spans."""
    global _tracer_provider, _is_initialized

    if _tracer_provider:
        try:
            _tracer_provider.shutdown()
        except Exception as e:
            logger.warning(f"Error shutting down tracer: {e}")

    _tracer_provider = None
    _is_initialized = False
    reset_content_policy()


class _NoOpTracer:
    """No-op tracer for when OTEL is not available."""

    def start_span(self, name: str, **kwargs):
        return _NoOpSpan()

    def start_as_current_span(self, name: str, **kwargs):
        return _NoOpContextManager()


class _NoOpSpan:
    """No-op span."""

    def set_attribute(self, key: str, value: Any) -> None:
        pass

    def add_event(self, name: str, attributes: Optional[Dict] = None) -> None:
        pass

    def set_status(self, status: Any) -> None:
        pass

    def end(self, end_time: Optional[int] = None) -> None:
        pass

    def record_exception(self, exception: Exception) -> None:
        pass


class _NoOpContextManager:
    """No-op context manager."""

    def __enter__(self):
        return _NoOpSpan()

    def __exit__(self, *args):
        pass


__all__ = [
    "setup_tracing",
    "get_tracer",
    "get_current_span",
    "is_tracing_enabled",
    "trace_llm_call",
    "shutdown_tracing",
]
