"""
Span enrichment utilities.

This module provides utilities for adding evaluation results to OTEL spans.
Attribute and event names are schema: use fixed names, and put result text in
values, where the completion capture, redaction and length settings apply.
"""

from typing import Dict, Any, Optional, Union
from .context import EvalContext
from .types import _span_error_attributes, _span_result_attributes

# Type alias for span attribute values
SpanValue = Union[str, int, float, bool, None]


def result_span_attributes(attributes: Dict[str, Any]) -> Dict[str, SpanValue]:
    """Filter evaluator-supplied values before combining them with span metadata."""
    from fi.evals.otel import content_policy

    filtered = {}
    for key, value in attributes.items():
        if isinstance(value, str):
            value = content_policy.apply(value, "completion")
        if _is_valid_span_value(value):
            filtered[key] = value
    return filtered


def enrich_current_span(
    eval_name: str,
    attributes: Dict[str, Any],
    prefix: str = "eval",
) -> bool:
    """
    Add attributes to current span.

    Args:
        eval_name: Name of evaluation (used as prefix)
        attributes: Attributes to add (will be flattened and prefixed)
        prefix: Prefix for all attributes (default: "eval")

    Returns:
        True if enrichment succeeded, False if no span or OTEL not available

    Example:
        enrich_current_span("faithfulness", {"score": 0.95, "passed": True})
        # Adds: eval.faithfulness.score = 0.95
        #       eval.faithfulness.passed = True
    """
    return enrich_span(get_current_span(), eval_name, attributes, prefix)


def enrich_span(
    span: Any,
    eval_name: str,
    attributes: Dict[str, Any],
    prefix: str = "eval",
) -> bool:
    """
    Add attributes to a specific span.

    Args:
        span: The OTEL span to enrich
        eval_name: Name of evaluation
        attributes: Attributes to add
        prefix: Prefix for all attributes

    Returns:
        True if enrichment succeeded
    """
    return _enrich_span(span, eval_name, attributes, prefix)


def _enrich_span(
    span: Any,
    eval_name: str,
    attributes: Dict[str, Any],
    prefix: str = "eval",
    *,
    metadata: Optional[Dict[str, Any]] = None,
) -> bool:
    if span is None:
        return False

    try:
        if not span.is_recording():
            return False

        # Only framework-generated metadata bypasses the completion policy.
        values = result_span_attributes(attributes)
        if metadata:
            values.update(metadata)
        full_prefix = f"{prefix}.{eval_name}"
        for key, value in values.items():
            if _is_valid_span_value(value):
                span.set_attribute(f"{full_prefix}.{key}", value)

        return True
    except Exception:
        return False


def add_eval_event(
    eval_name: str,
    event_name: str,
    attributes: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Add an event to the current span for evaluation tracking.

    Events are useful for tracking evaluation lifecycle:
    - eval.started
    - eval.completed
    - eval.failed

    Args:
        eval_name: Name of evaluation
        event_name: Event name (e.g., "started", "completed")
        attributes: Optional event attributes

    Returns:
        True if event was added
    """
    return _add_eval_event(eval_name, event_name, attributes)


def _add_eval_event(
    eval_name: str,
    event_name: str,
    attributes: Optional[Dict[str, Any]] = None,
    *,
    version: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> bool:
    try:
        span = get_current_span()
        if span is None:
            return False

        event_attrs = result_span_attributes(attributes or {})
        if metadata:
            event_attrs.update(metadata)
        event_attrs["eval.name"] = eval_name
        if version is not None:
            event_attrs["eval.version"] = version
        span.add_event(f"eval.{event_name}", attributes=event_attrs)
        return True
    except Exception:
        return False


def get_current_span() -> Optional[Any]:
    """
    Get the current OTEL span if available.

    Returns:
        Current span or None if OTEL not available or no active span
    """
    try:
        from opentelemetry import trace
        span = trace.get_current_span()
        if span and span.is_recording():
            return span
        return None
    except Exception:
        return None


def is_span_recording() -> bool:
    """
    Check if there's an active recording span.

    Returns:
        True if there's an active span that's recording
    """
    span = get_current_span()
    return span is not None


def get_current_trace_context() -> Optional[EvalContext]:
    """
    Get EvalContext from current span.

    Returns:
        EvalContext if span available, None otherwise
    """
    try:
        return EvalContext.from_current_span()
    except Exception:
        return None


def _is_valid_span_value(value: Any) -> bool:
    """
    Check if a value is valid for span attributes.

    OTEL span attributes only support:
    - str, int, float, bool
    - Sequences of the above (but we'll skip those for simplicity)
    """
    return isinstance(value, (str, int, float, bool))


def flatten_attributes(
    data: Dict[str, Any],
    prefix: str = "",
    separator: str = ".",
) -> Dict[str, SpanValue]:
    """
    Flatten nested dict into dot-separated keys with valid span values.

    Args:
        data: Nested dictionary
        prefix: Prefix for all keys
        separator: Separator between nested keys

    Returns:
        Flat dict with only valid span values

    Example:
        flatten_attributes({"a": {"b": 1, "c": "x"}})
        # Returns: {"a.b": 1, "a.c": "x"}
    """
    result = {}

    for key, value in data.items():
        full_key = f"{prefix}{separator}{key}" if prefix else key

        if isinstance(value, dict):
            # Recurse for nested dicts
            nested = flatten_attributes(value, full_key, separator)
            result.update(nested)
        elif _is_valid_span_value(value):
            result[full_key] = value
        # Skip invalid types (lists, objects, etc.)

    return result


class SpanEnricher:
    """
    Context manager for enriching spans with evaluation results.

    Automatically adds timing and status attributes.

    Example:
        with SpanEnricher("faithfulness") as enricher:
            result = run_evaluation()
            enricher.set_result({"score": result.score})

        # Span now has:
        # - eval.faithfulness.score
        # - eval.faithfulness.latency_ms
        # - eval.faithfulness.status
    """

    def __init__(
        self,
        eval_name: str,
        eval_version: str = "1.0.0",
        prefix: str = "eval",
    ):
        self.eval_name = eval_name
        self.eval_version = eval_version
        self.prefix = prefix
        self._start_time: Optional[float] = None
        self._result_set = False

    def __enter__(self) -> "SpanEnricher":
        import time
        self._start_time = time.perf_counter()
        self._failed = False

        # Add start event
        _add_eval_event(self.eval_name, "started", version=self.eval_version)

        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        import time

        latency_ms = 0.0
        if self._start_time is not None:
            latency_ms = (time.perf_counter() - self._start_time) * 1000

        # Add completion attributes
        status = "failed" if exc_type or self._failed else "completed"

        _enrich_span(get_current_span(), self.eval_name, {}, self.prefix, metadata={
            "latency_ms": latency_ms,
            "status": status,
            "version": self.eval_version,
        })

        _add_eval_event(self.eval_name, status, metadata=_span_error_attributes(exc_val) if exc_type else None)

    def set_result(self, attributes: Dict[str, Any]) -> bool:
        """
        Set evaluation result attributes.

        Args:
            attributes: Result attributes to add to span

        Returns:
            True if attributes were added
        """
        self._result_set = True
        attributes = _span_result_attributes(attributes)
        meta: Dict[str, Any] = {}
        if "error" in attributes or attributes.get("status") == "failed":
            attributes = attributes.copy()
            if "error" in attributes:
                meta["error"] = attributes.pop("error")
            if attributes.get("status") == "failed":
                self._failed = True
                meta["status"] = attributes.pop("status")
        return _enrich_span(get_current_span(), self.eval_name, attributes, prefix=self.prefix, metadata=meta or None)

    def set_error(self, error: str) -> bool:
        """
        Set error attribute.

        Args:
            error: Error message

        Returns:
            True if attribute was added
        """
        self._failed = True
        attributes = _span_error_attributes(error)
        return bool(attributes) and _enrich_span(get_current_span(), self.eval_name, {}, prefix=self.prefix, metadata=attributes)
