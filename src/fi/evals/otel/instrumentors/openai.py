"""
OpenAI Instrumentor.

Automatic instrumentation for the OpenAI Python client library.
Supports both sync and async APIs.
"""

from collections.abc import Iterable
from typing import Any, Dict, Callable, Optional
import functools
import logging

from ._stream import response_span, wrap_stream
from .base import BaseInstrumentor
from ..content_policy import capture_filter, message_text
from ..processors import OTEL_AVAILABLE
from ..conventions import (
    GenAIAttributes,
    SYSTEM_OPENAI,
    OPERATION_CHAT,
    OPERATION_COMPLETION,
    OPERATION_EMBEDDING,
)

if OTEL_AVAILABLE:
    from opentelemetry.trace import Status, StatusCode

logger = logging.getLogger(__name__)


class OpenAIInstrumentor(BaseInstrumentor):
    """
    Instrumentor for the OpenAI Python client.

    Automatically traces:
    - chat.completions.create
    - completions.create (legacy)
    - embeddings.create

    Example:
        from fi.evals.otel.instrumentors import OpenAIInstrumentor

        # Instrument OpenAI
        instrumentor = OpenAIInstrumentor()
        instrumentor.instrument()

        # All OpenAI calls are now traced
        from openai import OpenAI
        client = OpenAI()
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello!"}]
        )
        # Span automatically created with model, tokens, etc.

        # To disable
        instrumentor.uninstrument()
    """

    system_name = "openai"
    library_name = "openai"

    def __init__(
        self,
        capture_prompts: Optional[bool] = None,
        capture_completions: Optional[bool] = None,
        capture_streaming: bool = True,
    ):
        """
        Initialize the OpenAI instrumentor.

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
        """Apply instrumentation to OpenAI client."""
        if self._instrumented:
            return

        try:
            from openai.resources.chat import completions as chat_completions
            from openai.resources import embeddings

            # Store original methods
            self._original_methods["chat_completions_create"] = (
                chat_completions.Completions.create
            )
            self._original_methods["async_chat_completions_create"] = (
                chat_completions.AsyncCompletions.create
            )
            self._original_methods["embeddings_create"] = (
                embeddings.Embeddings.create
            )
            self._original_methods["async_embeddings_create"] = (
                embeddings.AsyncEmbeddings.create
            )

            # Patch chat completions
            chat_completions.Completions.create = self._wrap_chat_create(
                self._original_methods["chat_completions_create"],
                is_async=False,
            )
            chat_completions.AsyncCompletions.create = self._wrap_chat_create(
                self._original_methods["async_chat_completions_create"],
                is_async=True,
            )

            # Patch embeddings
            embeddings.Embeddings.create = self._wrap_embeddings_create(
                self._original_methods["embeddings_create"],
                is_async=False,
            )
            embeddings.AsyncEmbeddings.create = self._wrap_embeddings_create(
                self._original_methods["async_embeddings_create"],
                is_async=True,
            )

            # Try to patch legacy completions if available
            try:
                from openai.resources import completions as legacy_completions
                self._original_methods["completions_create"] = (
                    legacy_completions.Completions.create
                )
                legacy_completions.Completions.create = self._wrap_completions_create(
                    self._original_methods["completions_create"],
                    is_async=False,
                )
            except (ImportError, AttributeError):
                pass  # Legacy completions not available

            self._instrumented = True
            logger.info("OpenAI instrumentation applied")

        except ImportError:
            logger.warning("OpenAI library not installed, skipping instrumentation")
        except Exception as e:
            logger.error(f"Failed to instrument OpenAI: {e}")

    def uninstrument(self, **kwargs) -> None:
        """Remove instrumentation from OpenAI client."""
        if not self._instrumented:
            return

        try:
            from openai.resources.chat import completions as chat_completions
            from openai.resources import embeddings

            # Restore original methods
            if "chat_completions_create" in self._original_methods:
                chat_completions.Completions.create = (
                    self._original_methods["chat_completions_create"]
                )
            if "async_chat_completions_create" in self._original_methods:
                chat_completions.AsyncCompletions.create = (
                    self._original_methods["async_chat_completions_create"]
                )
            if "embeddings_create" in self._original_methods:
                embeddings.Embeddings.create = (
                    self._original_methods["embeddings_create"]
                )
            if "async_embeddings_create" in self._original_methods:
                embeddings.AsyncEmbeddings.create = (
                    self._original_methods["async_embeddings_create"]
                )

            try:
                from openai.resources import completions as legacy_completions
                if "completions_create" in self._original_methods:
                    legacy_completions.Completions.create = (
                        self._original_methods["completions_create"]
                    )
            except (ImportError, AttributeError):
                pass

            self._original_methods.clear()
            self._instrumented = False
            logger.info("OpenAI instrumentation removed")

        except Exception as e:
            logger.error(f"Failed to uninstrument OpenAI: {e}")

    def _wrap_chat_create(self, original: Callable, is_async: bool) -> Callable:
        """Wrap chat.completions.create."""
        instrumentor = self

        if is_async:
            @functools.wraps(original)
            async def async_wrapper(self_arg, *args, **kwargs):
                return await instrumentor._trace_chat_completion(
                    original, self_arg, args, kwargs, is_async=True
                )
            return async_wrapper
        else:
            @functools.wraps(original)
            def wrapper(self_arg, *args, **kwargs):
                return instrumentor._trace_chat_completion(
                    original, self_arg, args, kwargs, is_async=False
                )
            return wrapper

    def _trace_chat_completion(
        self,
        original: Callable,
        self_arg: Any,
        args: tuple,
        kwargs: dict,
        is_async: bool,
    ):
        """Trace a chat completion call."""
        # Extract parameters
        model = kwargs.get("model", "unknown")
        messages = kwargs.get("messages", [])
        stream = kwargs.get("stream", False)
        temperature = kwargs.get("temperature")
        max_tokens = kwargs.get("max_tokens")

        # Build attributes
        attributes = {
            GenAIAttributes.SYSTEM: SYSTEM_OPENAI,
            GenAIAttributes.OPERATION_NAME: OPERATION_CHAT,
            GenAIAttributes.REQUEST_MODEL: model,
        }

        if temperature is not None:
            attributes[GenAIAttributes.REQUEST_TEMPERATURE] = temperature
        if max_tokens is not None:
            attributes[GenAIAttributes.REQUEST_MAX_TOKENS] = max_tokens

        transform = (
            capture_filter("completion", self._capture_completions)
            if stream and self._capture_streaming else None
        )
        # Capture prompt; a one-shot iterable is materialised so the client still gets every message
        prompt_text = None
        if messages and self._captures_prompts():
            if not isinstance(messages, (list, tuple)):
                messages = kwargs["messages"] = list(messages)
            prompt_text = self._prompt_value(self._format_messages(messages))
        if prompt_text:
            attributes[GenAIAttributes.prompt_content(0)] = prompt_text

        span_name = "openai.chat.completions.create"

        trace = self._trace_async if is_async else self._trace_sync
        return trace(original, self_arg, args, kwargs, span_name, attributes, stream, transform)

    def _trace_sync(
        self,
        original: Callable,
        self_arg: Any,
        args: tuple,
        kwargs: dict,
        span_name: str,
        attributes: Dict[str, Any],
        stream: bool,
        transform,
    ):
        """Trace a synchronous call."""
        capture_stream = stream and self._capture_streaming
        with response_span(self.get_tracer(), span_name, attributes, streaming=capture_stream) as span:
            expected = _choice_count(kwargs) if capture_stream else 1
            response = original(self_arg, *args, **kwargs)
            if capture_stream:
                return wrap_stream(response, span, transform, _collect_chunk, expected=expected)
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
        transform,
    ):
        """Trace an asynchronous call."""
        capture_stream = stream and self._capture_streaming
        with response_span(self.get_tracer(), span_name, attributes, streaming=capture_stream) as span:
            expected = _choice_count(kwargs) if capture_stream else 1
            response = await original(self_arg, *args, **kwargs)
            if capture_stream:
                return wrap_stream(response, span, transform, _collect_chunk, is_async=True, expected=expected)
            if not stream:
                self._extract_response_data(response, span)
            if OTEL_AVAILABLE:
                span.set_status(Status(StatusCode.OK))
            return response

    def _extract_response_data(self, response: Any, span: Any) -> None:
        """Extract data from a chat completion response."""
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
                if hasattr(usage, "prompt_tokens"):
                    span.set_attribute(
                        GenAIAttributes.USAGE_INPUT_TOKENS,
                        usage.prompt_tokens
                    )
                if hasattr(usage, "completion_tokens"):
                    span.set_attribute(
                        GenAIAttributes.USAGE_OUTPUT_TOKENS,
                        usage.completion_tokens
                    )
                if hasattr(usage, "total_tokens"):
                    span.set_attribute(
                        GenAIAttributes.USAGE_TOTAL_TOKENS,
                        usage.total_tokens
                    )

            # Completion content
            if hasattr(response, "choices"):
                choices = response.choices
                if choices and len(choices) > 0:
                    choice = choices[0]

                    # Finish reason
                    if hasattr(choice, "finish_reason") and choice.finish_reason:
                        span.set_attribute(
                            GenAIAttributes.RESPONSE_FINISH_REASON,
                            choice.finish_reason
                        )

                    # Content
                    if hasattr(choice, "message") and choice.message:
                        msg = choice.message
                        content = self._completion_value(getattr(msg, "content", None))
                        if content:
                            span.set_attribute(
                                GenAIAttributes.completion_content(0),
                                content
                            )
                        if hasattr(msg, "role"):
                            span.set_attribute(
                                GenAIAttributes.completion_role(0),
                                msg.role
                            )
                    elif hasattr(choice, "text"):  # Legacy completions
                        content = self._completion_value(choice.text)
                        if content:
                            span.set_attribute(GenAIAttributes.completion_content(0), content)

        except Exception as e:
            logger.debug(f"Failed to extract response data: {e}")

    def _format_messages(self, messages: list) -> str:
        """Format messages list as string."""
        parts = []
        for msg in messages:
            if isinstance(msg, dict):
                role = msg.get("role", "unknown")
                content = message_text(msg.get("content", ""))
            else:
                role = getattr(msg, "role", "unknown")
                content = message_text(getattr(msg, "content", ""))
            parts.append(f"[{role}]: {content}")
        return "\n".join(parts)

    def _wrap_embeddings_create(self, original: Callable, is_async: bool) -> Callable:
        """Wrap embeddings.create."""
        instrumentor = self

        if is_async:
            @functools.wraps(original)
            async def async_wrapper(self_arg, *args, **kwargs):
                tracer = instrumentor.get_tracer()
                model = kwargs.get("model", "text-embedding-ada-002")

                attributes = {
                    GenAIAttributes.SYSTEM: SYSTEM_OPENAI,
                    GenAIAttributes.OPERATION_NAME: OPERATION_EMBEDDING,
                    GenAIAttributes.REQUEST_MODEL: model,
                }

                # Capture input text
                input_text = kwargs.get("input", "")
                if isinstance(input_text, (list, tuple)):
                    input_text = " ".join(str(t) for t in input_text[:5])
                input_text = instrumentor._prompt_value(input_text)
                if input_text:
                    attributes[GenAIAttributes.prompt_content(0)] = input_text

                with tracer.start_as_current_span(
                    "openai.embeddings.create",
                    attributes=attributes
                ) as span:
                    try:
                        response = await original(self_arg, *args, **kwargs)

                        # Extract usage
                        if hasattr(response, "usage") and response.usage:
                            span.set_attribute(
                                GenAIAttributes.USAGE_INPUT_TOKENS,
                                response.usage.prompt_tokens
                            )
                            span.set_attribute(
                                GenAIAttributes.USAGE_TOTAL_TOKENS,
                                response.usage.total_tokens
                            )

                        if OTEL_AVAILABLE:
                            span.set_status(Status(StatusCode.OK))

                        return response
                    except Exception as e:
                        if OTEL_AVAILABLE:
                            span.set_status(Status(StatusCode.ERROR, str(e)))
                            span.record_exception(e)
                        raise

            return async_wrapper
        else:
            @functools.wraps(original)
            def wrapper(self_arg, *args, **kwargs):
                tracer = instrumentor.get_tracer()
                model = kwargs.get("model", "text-embedding-ada-002")

                attributes = {
                    GenAIAttributes.SYSTEM: SYSTEM_OPENAI,
                    GenAIAttributes.OPERATION_NAME: OPERATION_EMBEDDING,
                    GenAIAttributes.REQUEST_MODEL: model,
                }

                input_text = kwargs.get("input", "")
                if isinstance(input_text, (list, tuple)):
                    input_text = " ".join(str(t) for t in input_text[:5])
                input_text = instrumentor._prompt_value(input_text)
                if input_text:
                    attributes[GenAIAttributes.prompt_content(0)] = input_text

                with tracer.start_as_current_span(
                    "openai.embeddings.create",
                    attributes=attributes
                ) as span:
                    try:
                        response = original(self_arg, *args, **kwargs)

                        if hasattr(response, "usage") and response.usage:
                            span.set_attribute(
                                GenAIAttributes.USAGE_INPUT_TOKENS,
                                response.usage.prompt_tokens
                            )
                            span.set_attribute(
                                GenAIAttributes.USAGE_TOTAL_TOKENS,
                                response.usage.total_tokens
                            )

                        if OTEL_AVAILABLE:
                            span.set_status(Status(StatusCode.OK))

                        return response
                    except Exception as e:
                        if OTEL_AVAILABLE:
                            span.set_status(Status(StatusCode.ERROR, str(e)))
                            span.record_exception(e)
                        raise

            return wrapper

    def _wrap_completions_create(self, original: Callable, is_async: bool) -> Callable:
        """Wrap legacy completions.create."""
        instrumentor = self

        @functools.wraps(original)
        def wrapper(self_arg, *args, **kwargs):
            model = kwargs.get("model", "unknown")

            attributes = {
                GenAIAttributes.SYSTEM: SYSTEM_OPENAI,
                GenAIAttributes.OPERATION_NAME: OPERATION_COMPLETION,
                GenAIAttributes.REQUEST_MODEL: model,
            }

            stream = kwargs.get("stream", False)
            transform = (
                capture_filter("completion", instrumentor._capture_completions)
                if stream and instrumentor._capture_streaming else None
            )
            prompt = kwargs.get("prompt") or None
            if isinstance(prompt, (list, tuple)):
                # A batch of prompts is recorded as its text, not the list's repr.
                prompt = "\n".join(p for p in prompt if isinstance(p, str)) or None
            prompt = instrumentor._prompt_value(prompt)
            if prompt:
                attributes[GenAIAttributes.prompt_content(0)] = prompt

            return instrumentor._trace_sync(
                original, self_arg, args, kwargs, "openai.completions.create", attributes,
                stream, transform,
            )

        return wrapper


def _choice_count(kwargs):
    # SDK helpers may pass an omission sentinel for n. Legacy completion
    # batches have n choices per prompt; a flat list of token IDs is one prompt.
    body = kwargs.get("extra_body")
    if not isinstance(body, dict):
        body = {}
    n = body.get("n", kwargs.get("n"))
    count = n if isinstance(n, int) and n > 0 else 1
    prompt = body.get("prompt", kwargs.get("prompt"))
    if isinstance(prompt, Iterable) and not isinstance(prompt, (str, bytes, dict, list, tuple)):
        # Count one-shot token batches without consuming the provider's input.
        prompt = list(prompt)
        if "prompt" in body:
            kwargs["extra_body"] = {**body, "prompt": prompt}
        else:
            kwargs["prompt"] = prompt
    if isinstance(prompt, (list, tuple)) and prompt and not isinstance(prompt[0], int):
        count *= len(prompt)
    return count


def _collect_chunk(chunk, state):
    for choice in getattr(chunk, "choices", None) or ():
        index = getattr(choice, "index", 0)
        if not isinstance(index, int) or index < 0:
            continue
        state.expected = max(state.expected, index + 1)
        delta = getattr(choice, "delta", None)
        text = getattr(delta, "content", None) if delta is not None else getattr(choice, "text", None)
        state.text(index, text)
        if getattr(choice, "finish_reason", None):
            state.terminal(index)

    counts = getattr(chunk, "usage", None)
    if counts:
        for key, value in (
            (GenAIAttributes.USAGE_INPUT_TOKENS, getattr(counts, "prompt_tokens", None)),
            (GenAIAttributes.USAGE_OUTPUT_TOKENS, getattr(counts, "completion_tokens", None)),
            (GenAIAttributes.USAGE_TOTAL_TOKENS, getattr(counts, "total_tokens", None)),
        ):
            if value is not None:
                state.usage[key] = value


__all__ = ["OpenAIInstrumentor"]
