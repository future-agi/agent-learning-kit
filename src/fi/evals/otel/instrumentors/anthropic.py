"""
Anthropic Instrumentor.

Automatic instrumentation for the Anthropic Python client library.
Supports both sync and async APIs.
"""

from typing import Any, Dict, Callable, Optional
import functools
import logging

from ._stream import response_span, wrap_stream
from .base import BaseInstrumentor
from ..content_policy import message_text, stream_filters
from ..processors import OTEL_AVAILABLE
from ..conventions import (
    GenAIAttributes,
    SYSTEM_ANTHROPIC,
    OPERATION_CHAT,
)

if OTEL_AVAILABLE:
    from opentelemetry.trace import Status, StatusCode

logger = logging.getLogger(__name__)

_TEXT_BLOCK_SEPARATOR = "\n"


class AnthropicInstrumentor(BaseInstrumentor):
    """
    Instrumentor for the Anthropic Python client.

    Automatically traces:
    - messages.create

    Example:
        from fi.evals.otel.instrumentors import AnthropicInstrumentor

        # Instrument Anthropic
        instrumentor = AnthropicInstrumentor()
        instrumentor.instrument()

        # All Anthropic calls are now traced
        from anthropic import Anthropic
        client = Anthropic()
        response = client.messages.create(
            model="claude-3-opus-20240229",
            messages=[{"role": "user", "content": "Hello!"}]
        )
        # Span automatically created with model, tokens, etc.

        # To disable
        instrumentor.uninstrument()
    """

    system_name = "anthropic"
    library_name = "anthropic"

    def __init__(
        self,
        capture_prompts: Optional[bool] = None,
        capture_completions: Optional[bool] = None,
        capture_streaming: bool = True,
    ):
        """
        Initialize the Anthropic instrumentor.

        Args:
            capture_prompts: Whether to capture input prompts (None: content policy)
            capture_completions: Whether to capture outputs (None: content policy)
            capture_streaming: Whether to trace streaming responses
        """
        super().__init__()
        self._capture_prompts = capture_prompts
        self._capture_completions = capture_completions
        self._capture_streaming = capture_streaming

    def instrument(self, **kwargs) -> None:
        """Apply instrumentation to Anthropic client."""
        if self._instrumented:
            return

        try:
            from anthropic.resources import messages

            # Store original methods
            self._original_methods["messages_create"] = messages.Messages.create
            self._original_methods["async_messages_create"] = (
                messages.AsyncMessages.create
            )

            # Patch messages.create
            messages.Messages.create = self._wrap_messages_create(
                self._original_methods["messages_create"],
                is_async=False,
            )
            messages.AsyncMessages.create = self._wrap_messages_create(
                self._original_methods["async_messages_create"],
                is_async=True,
            )

            self._instrumented = True
            logger.info("Anthropic instrumentation applied")

        except ImportError:
            logger.warning("Anthropic library not installed, skipping instrumentation")
        except Exception as e:
            logger.error(f"Failed to instrument Anthropic: {e}")

    def uninstrument(self, **kwargs) -> None:
        """Remove instrumentation from Anthropic client."""
        if not self._instrumented:
            return

        try:
            from anthropic.resources import messages

            # Restore original methods
            if "messages_create" in self._original_methods:
                messages.Messages.create = self._original_methods["messages_create"]
            if "async_messages_create" in self._original_methods:
                messages.AsyncMessages.create = (
                    self._original_methods["async_messages_create"]
                )

            self._original_methods.clear()
            self._instrumented = False
            logger.info("Anthropic instrumentation removed")

        except Exception as e:
            logger.error(f"Failed to uninstrument Anthropic: {e}")

    def _wrap_messages_create(self, original: Callable, is_async: bool) -> Callable:
        """Wrap messages.create."""
        instrumentor = self

        if is_async:
            @functools.wraps(original)
            async def async_wrapper(self_arg, *args, **kwargs):
                return await instrumentor._trace_messages_create(
                    original, self_arg, args, kwargs, is_async=True
                )
            return async_wrapper
        else:
            @functools.wraps(original)
            def wrapper(self_arg, *args, **kwargs):
                return instrumentor._trace_messages_create(
                    original, self_arg, args, kwargs, is_async=False
                )
            return wrapper

    def _trace_messages_create(
        self,
        original: Callable,
        self_arg: Any,
        args: tuple,
        kwargs: dict,
        is_async: bool,
    ):
        """Trace a messages.create call."""
        # Extract parameters
        model = kwargs.get("model", "unknown")
        messages = kwargs.get("messages", [])
        system = kwargs.get("system", "")
        stream = kwargs.get("stream", False)
        temperature = kwargs.get("temperature")
        max_tokens = kwargs.get("max_tokens")

        # Build attributes
        attributes = {
            GenAIAttributes.SYSTEM: SYSTEM_ANTHROPIC,
            GenAIAttributes.OPERATION_NAME: OPERATION_CHAT,
            GenAIAttributes.REQUEST_MODEL: model,
        }

        if temperature is not None:
            attributes[GenAIAttributes.REQUEST_TEMPERATURE] = temperature
        if max_tokens is not None:
            attributes[GenAIAttributes.REQUEST_MAX_TOKENS] = max_tokens

        filters = (
            stream_filters(self._capture_prompts, self._capture_completions)
            if stream and self._capture_streaming else None
        )
        # Capture prompt; a one-shot iterable is materialised so the client still gets every message
        prompt_text = None
        if self._captures_prompts():
            if messages and not isinstance(messages, (list, tuple)):
                messages = kwargs["messages"] = list(messages)
            prompt_text = self._prompt_value(self._format_messages(messages or [], system))
        if prompt_text:
            attributes[GenAIAttributes.prompt_content(0)] = prompt_text

        span_name = "anthropic.messages.create"

        trace = self._trace_async if is_async else self._trace_sync
        return trace(original, self_arg, args, kwargs, span_name, attributes, stream, filters)

    def _trace_sync(
        self,
        original: Callable,
        self_arg: Any,
        args: tuple,
        kwargs: dict,
        span_name: str,
        attributes: Dict[str, Any],
        stream: bool,
        filters,
    ):
        """Trace a synchronous call."""
        with response_span(self.get_tracer(), span_name, attributes, streaming=stream, filters=filters) as span:
            response = original(self_arg, *args, **kwargs)
            if filters is not None:
                return wrap_stream(response, span, filters.completion, _collect_event)
            if not stream:
                self._extract_response_data(response, span)
            if OTEL_AVAILABLE:
                span.set_status(Status(StatusCode.OK))
            return response

    async def _trace_async(
        self,
        original: Callable,
        self_arg: Any,
        args: tuple,
        kwargs: dict,
        span_name: str,
        attributes: Dict[str, Any],
        stream: bool,
        filters,
    ):
        """Trace an asynchronous call."""
        with response_span(self.get_tracer(), span_name, attributes, streaming=stream, filters=filters) as span:
            response = await original(self_arg, *args, **kwargs)
            if filters is not None:
                return wrap_stream(response, span, filters.completion, _collect_event, is_async=True)
            if not stream:
                self._extract_response_data(response, span)
            if OTEL_AVAILABLE:
                span.set_status(Status(StatusCode.OK))
            return response

    def _extract_response_data(self, response: Any, span: Any) -> None:
        """Extract data from a messages response."""
        try:
            # Model used
            if hasattr(response, "model"):
                span.set_attribute(GenAIAttributes.RESPONSE_MODEL, response.model)

            # Response ID
            if hasattr(response, "id"):
                span.set_attribute(GenAIAttributes.RESPONSE_ID, response.id)

            # Token usage
            if hasattr(response, "usage") and response.usage:
                usage = response.usage
                if hasattr(usage, "input_tokens"):
                    span.set_attribute(
                        GenAIAttributes.USAGE_INPUT_TOKENS,
                        usage.input_tokens
                    )
                if hasattr(usage, "output_tokens"):
                    span.set_attribute(
                        GenAIAttributes.USAGE_OUTPUT_TOKENS,
                        usage.output_tokens
                    )
                    # Calculate total
                    input_tokens = getattr(usage, "input_tokens", 0)
                    output_tokens = getattr(usage, "output_tokens", 0)
                    span.set_attribute(
                        GenAIAttributes.USAGE_TOTAL_TOKENS,
                        input_tokens + output_tokens
                    )

            # Stop reason
            if hasattr(response, "stop_reason") and response.stop_reason:
                span.set_attribute(
                    GenAIAttributes.RESPONSE_FINISH_REASON,
                    response.stop_reason
                )

            # Content
            if hasattr(response, "content"):
                content = response.content
                if content and len(content) > 0:
                    # Anthropic returns list of content blocks
                    text_parts = []
                    for block in content:
                        if hasattr(block, "text"):
                            text_parts.append(block.text)
                        elif hasattr(block, "type") and block.type == "text":
                            text_parts.append(getattr(block, "text", ""))

                    text = self._completion_value(_TEXT_BLOCK_SEPARATOR.join(text_parts))
                    if text:
                        span.set_attribute(
                            GenAIAttributes.completion_content(0),
                            text
                        )
                        span.set_attribute(
                            GenAIAttributes.completion_role(0),
                            "assistant"
                        )

        except Exception as e:
            logger.debug(f"Failed to extract response data: {e}")

    def _format_messages(self, messages: list, system: str = "") -> str:
        """Format messages list as string."""
        parts = []

        # Add system prompt if present; it can be a list of text blocks
        if system:
            parts.append(f"[system]: {message_text(system)}")

        for msg in messages:
            # Content can be string or list of content blocks
            if isinstance(msg, dict):
                role = msg.get("role", "unknown")
                content = message_text(msg.get("content", ""))
            else:
                role = getattr(msg, "role", "unknown")
                content = message_text(getattr(msg, "content", ""))
            parts.append(f"[{role}]: {content}")

        return "\n".join(parts)


def _collect_event(event, state):
    usage = state.usage
    event_type = getattr(event, "type", None)
    if event_type == "message_stop":
        state.terminal(0)
    elif event_type == "content_block_start":
        block = getattr(event, "content_block", None)
        if getattr(block, "type", None) == "text":
            state.text(0, block.text, block_separator=_TEXT_BLOCK_SEPARATOR)
    elif event_type == "content_block_delta":
        state.text(0, getattr(getattr(event, "delta", None), "text", None))
    elif event_type == "message_start":
        counts = getattr(getattr(event, "message", None), "usage", None)
        input_tokens = getattr(counts, "input_tokens", None)
        if input_tokens is not None:
            usage[GenAIAttributes.USAGE_INPUT_TOKENS] = input_tokens
    elif event_type == "message_delta":
        output_tokens = getattr(getattr(event, "usage", None), "output_tokens", None)
        if output_tokens is not None:
            usage[GenAIAttributes.USAGE_OUTPUT_TOKENS] = output_tokens
            if GenAIAttributes.USAGE_INPUT_TOKENS in usage:
                usage[GenAIAttributes.USAGE_TOTAL_TOKENS] = (
                    usage[GenAIAttributes.USAGE_INPUT_TOKENS] + output_tokens
                )


__all__ = ["AnthropicInstrumentor"]
