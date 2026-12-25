"""
Base Instrumentor.

Abstract base class for LLM client instrumentors.
Instrumentors automatically add tracing to LLM client libraries.
"""

from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Set
import copy
import functools
import logging
from threading import RLock

from .. import content_policy
from ..tracer import _start_span
from ..processors import OTEL_AVAILABLE
from ..conventions import GenAIAttributes, normalize_system_name

if OTEL_AVAILABLE:
    from opentelemetry import trace
    from opentelemetry.trace import Status, StatusCode

logger = logging.getLogger(__name__)


_patch_lock = RLock()


def _serialized_patch(method):
    """Keep ownership checks, class patching and restoration in one critical section."""
    @functools.wraps(method)
    def locked(*args, **kwargs):
        with _patch_lock:
            return method(*args, **kwargs)

    return locked


class _PatchConflictError(RuntimeError):
    """Capture options cannot be applied while a different instance owns the patch."""


class _CaptureOptionError(TypeError):
    """An invalid capture option, not an unavailable client library."""


class BaseInstrumentor(ABC):
    """
    Abstract base class for LLM client instrumentors.

    Instrumentors patch LLM client libraries to automatically
    create spans and capture attributes for LLM calls.

    To create a custom instrumentor:
    1. Subclass BaseInstrumentor
    2. Implement instrument() and uninstrument()
    3. Use the helper methods to create standardized spans

    Example:
        class MyLLMInstrumentor(BaseInstrumentor):
            def instrument(self, **kwargs):
                import mylib
                mylib.Client.generate = self.wrap_method(
                    mylib.Client.generate,
                    span_name="mylib.generate",
                    system="mylib",
                )

            def uninstrument(self, **kwargs):
                import mylib
                # Restore original method
    """

    # Override in subclass
    system_name: str = "custom"
    library_name: str = "unknown"

    def __init__(
        self,
        capture_prompts: Optional[bool] = None,
        capture_completions: Optional[bool] = None,
        capture_streaming: bool = True,
    ):
        self._instrumented = False
        self._original_methods: Dict[str, Callable] = {}
        self._tracer: Optional[Any] = None
        self._capture_defaults = dict(
            capture_prompts=capture_prompts,
            capture_completions=capture_completions,
            capture_streaming=capture_streaming,
        )
        self._configure_capture()

    def _configure_capture(self, **options) -> None:
        # A fresh installation starts from the constructor options. Already-active
        # wrappers read these flags when each call starts (see _for_request), so there
        # is no need to patch twice.
        if not self._instrumented:
            options = {**self._capture_defaults, **options}
        for name, value in options.items():
            if name not in self._capture_defaults:
                raise _CaptureOptionError(f"Unsupported instrumentation option: {name!r}")
            if value is None and name != "capture_streaming":
                continue  # inherit the published content policy
            if not isinstance(value, bool):
                allowed = "a bool" if name == "capture_streaming" else "a bool or None"
                raise _CaptureOptionError(f"{name} must be {allowed}")
        for name, value in options.items():
            setattr(self, f"_{name}", value)

    def _wrap_primary_create(self, original: Callable, wrap: Callable) -> Callable:
        # All installs for a provider patch this method first. Restoring the
        # original method also releases the installation for the next owner.
        if isinstance(getattr(original, "_fi_evals_patch_owner", None), BaseInstrumentor):
            raise _PatchConflictError(f"{self.library_name} is already patched by another instrumentor")
        wrapper = wrap(original, is_async=False)
        wrapper._fi_evals_patch_owner = self
        return wrapper

    def _prompt_value(self, text: Any) -> Optional[str]:
        """Prompt text as the content policy allows it, or None to omit it."""
        return content_policy.apply(text, "prompt", getattr(self, "_capture_prompts", None))

    def _captures_prompts(self) -> bool:
        """Check before formatting a prompt, so nothing is built or consumed when it is not captured."""
        return content_policy.captures("prompt", getattr(self, "_capture_prompts", None))

    def _completion_value(self, text: Any) -> Optional[str]:
        """Completion text as the content policy allows it, or None to omit it."""
        return content_policy.apply(text, "completion", getattr(self, "_capture_completions", None))

    @property
    def is_instrumented(self) -> bool:
        """Check if instrumentation is active."""
        return self._instrumented

    def get_tracer(self) -> Any:
        """Get or create a tracer for this instrumentor."""
        if self._tracer is None:
            if OTEL_AVAILABLE:
                self._tracer = trace.get_tracer(
                    f"fi.evals.otel.instrumentors.{self.library_name}"
                )
            else:
                # Return a no-op tracer
                from ..tracer import _NoOpTracer
                self._tracer = _NoOpTracer()
        return self._tracer

    def _for_request(self) -> "BaseInstrumentor":
        """A copy whose capture flags stay fixed for one call.

        instrument(**options) can reconfigure an active installation. A call that has
        already started keeps the prompt, completion, streaming and error-text
        decisions it began with, so it never mixes two configurations.
        """
        self.get_tracer()  # cache the tracer on this instance, not only on the copy
        with _patch_lock:  # _configure_capture runs under this lock via instrument()
            return copy.copy(self)

    def _span(self, name: str, attributes: Dict[str, Any]):
        return _start_span(
            self.get_tracer(), name, attributes=attributes,
            capture_prompts=self._capture_prompts, capture_completions=self._capture_completions,
        )

    @abstractmethod
    def instrument(self, **kwargs) -> None:
        """
        Apply instrumentation to the library.

        Override this to patch the target library's methods.
        Store original methods in self._original_methods.

        Args:
            **kwargs: Optional configuration
        """
        pass

    @abstractmethod
    def uninstrument(self, **kwargs) -> None:
        """
        Remove instrumentation from the library.

        Override this to restore original methods.
        """
        pass

    def wrap_method(
        self,
        original: Callable,
        span_name: str,
        system: Optional[str] = None,
        operation: str = "chat",
        extract_model: Optional[Callable[[tuple, dict], str]] = None,
        extract_input: Optional[Callable[[tuple, dict], str]] = None,
        extract_output: Optional[Callable[[Any], str]] = None,
        extract_tokens: Optional[Callable[[Any], Dict[str, int]]] = None,
    ) -> Callable:
        """
        Wrap a method to add tracing.

        Args:
            original: Original method to wrap
            span_name: Name for the span
            system: System name (default: self.system_name)
            operation: Operation type (chat, completion, embedding)
            extract_model: Function to extract model from args
            extract_input: Function to extract input/prompt from args
            extract_output: Function to extract output from response
            extract_tokens: Function to extract token counts from response

        Returns:
            Wrapped method with tracing
        """
        instrumentor = self

        @functools.wraps(original)
        def wrapper(*args, **kwargs):
            bound = instrumentor._for_request()
            # Build initial attributes
            attributes = {
                GenAIAttributes.SYSTEM: normalize_system_name(system or instrumentor.system_name),
                GenAIAttributes.OPERATION_NAME: operation,
            }

            # Extract model if possible
            if extract_model:
                try:
                    model = extract_model(args, kwargs)
                    if model:
                        attributes[GenAIAttributes.REQUEST_MODEL] = model
                except Exception as e:
                    logger.debug(f"Failed to extract model: {e}")

            # Extract input if possible
            if extract_input:
                try:
                    input_text = bound._prompt_value(extract_input(args, kwargs))
                    if input_text:
                        attributes[GenAIAttributes.prompt_content(0)] = input_text
                except Exception as e:
                    logger.debug(f"Failed to extract input: {e}")

            with bound._span(span_name, attributes) as span:
                result = original(*args, **kwargs)

                # Extract response data
                if extract_output:
                    try:
                        output = bound._completion_value(extract_output(result))
                        if output:
                            span.set_attribute(
                                GenAIAttributes.completion_content(0),
                                output
                            )
                    except Exception as e:
                        logger.debug(f"Failed to extract output: {e}")

                if extract_tokens:
                    try:
                        tokens = extract_tokens(result)
                        if tokens.get("input_tokens"):
                            span.set_attribute(
                                GenAIAttributes.USAGE_INPUT_TOKENS,
                                tokens["input_tokens"]
                            )
                        if tokens.get("output_tokens"):
                            span.set_attribute(
                                GenAIAttributes.USAGE_OUTPUT_TOKENS,
                                tokens["output_tokens"]
                            )
                        if tokens.get("input_tokens") and tokens.get("output_tokens"):
                            span.set_attribute(
                                GenAIAttributes.USAGE_TOTAL_TOKENS,
                                tokens["input_tokens"] + tokens["output_tokens"]
                            )
                    except Exception as e:
                        logger.debug(f"Failed to extract tokens: {e}")

                if OTEL_AVAILABLE:
                    span.set_status(Status(StatusCode.OK))

                return result

        return wrapper

    def wrap_async_method(
        self,
        original: Callable,
        span_name: str,
        system: Optional[str] = None,
        operation: str = "chat",
        extract_model: Optional[Callable[[tuple, dict], str]] = None,
        extract_input: Optional[Callable[[tuple, dict], str]] = None,
        extract_output: Optional[Callable[[Any], str]] = None,
        extract_tokens: Optional[Callable[[Any], Dict[str, int]]] = None,
    ) -> Callable:
        """
        Wrap an async method to add tracing.

        Same as wrap_method but for async functions.
        """
        instrumentor = self

        @functools.wraps(original)
        async def wrapper(*args, **kwargs):
            bound = instrumentor._for_request()
            attributes = {
                GenAIAttributes.SYSTEM: normalize_system_name(system or instrumentor.system_name),
                GenAIAttributes.OPERATION_NAME: operation,
            }

            if extract_model:
                try:
                    model = extract_model(args, kwargs)
                    if model:
                        attributes[GenAIAttributes.REQUEST_MODEL] = model
                except Exception as e:
                    logger.debug(f"Failed to extract model: {e}")

            if extract_input:
                try:
                    input_text = bound._prompt_value(extract_input(args, kwargs))
                    if input_text:
                        attributes[GenAIAttributes.prompt_content(0)] = input_text
                except Exception as e:
                    logger.debug(f"Failed to extract input: {e}")

            with bound._span(span_name, attributes) as span:
                result = await original(*args, **kwargs)

                if extract_output:
                    try:
                        output = bound._completion_value(extract_output(result))
                        if output:
                            span.set_attribute(
                                GenAIAttributes.completion_content(0),
                                output
                            )
                    except Exception as e:
                        logger.debug(f"Failed to extract output: {e}")

                if extract_tokens:
                    try:
                        tokens = extract_tokens(result)
                        if tokens.get("input_tokens"):
                            span.set_attribute(
                                GenAIAttributes.USAGE_INPUT_TOKENS,
                                tokens["input_tokens"]
                            )
                        if tokens.get("output_tokens"):
                            span.set_attribute(
                                GenAIAttributes.USAGE_OUTPUT_TOKENS,
                                tokens["output_tokens"]
                            )
                        if tokens.get("input_tokens") and tokens.get("output_tokens"):
                            span.set_attribute(
                                GenAIAttributes.USAGE_TOTAL_TOKENS,
                                tokens["input_tokens"] + tokens["output_tokens"]
                            )
                    except Exception as e:
                        logger.debug(f"Failed to extract tokens: {e}")

                if OTEL_AVAILABLE:
                    span.set_status(Status(StatusCode.OK))

                return result

        return wrapper


class InstrumentorManager:
    """
    Manager for multiple instrumentors.

    Provides a unified interface to instrument/uninstrument
    multiple LLM libraries at once.

    Example:
        manager = InstrumentorManager()
        manager.add(OpenAIInstrumentor())
        manager.add(AnthropicInstrumentor())

        # Instrument all
        manager.instrument_all()

        # Later...
        manager.uninstrument_all()
    """

    def __init__(self):
        self._instrumentors: Dict[str, BaseInstrumentor] = {}

    def add(self, instrumentor: BaseInstrumentor) -> None:
        """Add an instrumentor to the manager."""
        self._instrumentors[instrumentor.library_name] = instrumentor

    def remove(self, library_name: str) -> None:
        """Remove an instrumentor by library name."""
        if library_name in self._instrumentors:
            instrumentor = self._instrumentors[library_name]
            if instrumentor.is_instrumented:
                instrumentor.uninstrument()
            del self._instrumentors[library_name]

    def get(self, library_name: str) -> Optional[BaseInstrumentor]:
        """Get an instrumentor by library name."""
        return self._instrumentors.get(library_name)

    def instrument_all(self, **kwargs) -> List[str]:
        """
        Instrument all registered libraries.

        Returns list of successfully instrumented library names.
        """
        instrumented = []
        for name, instrumentor in self._instrumentors.items():
            try:
                was_active = instrumentor.is_instrumented
                if not was_active or kwargs:
                    instrumentor.instrument(**kwargs)
                    if not was_active and instrumentor.is_instrumented:
                        instrumented.append(name)
            except (_CaptureOptionError, _PatchConflictError):
                raise
            except Exception as e:
                logger.warning(f"Failed to instrument {name}: {e}")
        return instrumented

    def uninstrument_all(self, **kwargs) -> List[str]:
        """
        Uninstrument all registered libraries.

        Returns list of successfully uninstrumented library names.
        """
        uninstrumented = []
        for name, instrumentor in self._instrumentors.items():
            try:
                if instrumentor.is_instrumented:
                    instrumentor.uninstrument(**kwargs)
                    if not instrumentor.is_instrumented:
                        uninstrumented.append(name)
            except Exception as e:
                logger.warning(f"Failed to uninstrument {name}: {e}")
        return uninstrumented

    @property
    def instrumented_libraries(self) -> Set[str]:
        """Get set of currently instrumented library names."""
        return {
            name for name, inst in self._instrumentors.items()
            if inst.is_instrumented
        }


__all__ = [
    "BaseInstrumentor",
    "InstrumentorManager",
]
