"""Span ownership for streamed provider responses."""

from contextlib import contextmanager

from ..conventions import GenAIAttributes
from ..processors import OTEL_AVAILABLE

if OTEL_AVAILABLE:
    from opentelemetry.trace import Status, StatusCode


def _failure(error, transform, prefix):
    message = transform(error) if transform is not None else None
    return message or f"{prefix}: {type(error).__name__}"


def _stream_failure(error, transform=None):
    return _failure(error, transform, "Stream failed")


def _record_failure(span, description, error):
    # Never record_exception: its message and stacktrace carry the unfiltered text.
    span.set_status(Status(StatusCode.ERROR, description))
    span.add_event("exception", {"exception.type": type(error).__name__})


@contextmanager
def response_span(tracer, name, attributes, *, streaming, filters, error_filter=None):
    if not streaming:
        # error_filter is the request's error filter (content_policy.stream_filters(...).error):
        # None unless prompt and completion capture are both on and redaction rules are set.
        with tracer.start_as_current_span(
            name, attributes=attributes, record_exception=False, set_status_on_exception=False,
        ) as span:
            try:
                yield span
            except BaseException as error:
                if OTEL_AVAILABLE:
                    _record_failure(span, _failure(error, error_filter, "Call failed"), error)
                raise
        return
    # Disable OTel's automatic exception recording even for unwrapped streams:
    # its stacktrace contains the unfiltered message. Only a wrapped stream owns end().
    with tracer.start_as_current_span(
        name, attributes=attributes, end_on_exit=filters is None,
        record_exception=False, set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except BaseException as error:
            try:
                if OTEL_AVAILABLE:
                    description = _stream_failure(error, filters.error if filters is not None else None)
                    _record_failure(span, description, error)
            finally:
                if filters is not None:
                    span.end()
            raise


class _StreamState:
    def __init__(self, span, transform, expected):
        self.span = span
        self.transform = transform
        self.expected = expected
        self.finished = set()
        self.parts = {}
        self.usage = {}
        self.ended = False

    def text(self, index, value, *, block_separator=None):
        if self.transform is None or not isinstance(value, str) or (not value and block_separator is None):
            return
        # An empty block start still counts as a block; ordinary deltas never add a separator.
        if block_separator is not None and index in self.parts:
            self.parts[index].append(block_separator)
        self.parts.setdefault(index, []).append(value)

    def terminal(self, index):
        if 0 <= index < self.expected:
            self.finished.add(index)

    def finish(self, *, error=None, incomplete=False):
        if self.ended:
            return
        self.ended = True
        try:
            if error is None and not incomplete and len(self.finished) == self.expected:
                for index in self.finished:
                    if index in self.parts:
                        content = self.transform("".join(self.parts[index]))
                        if content:
                            self.span.set_attribute(GenAIAttributes.completion_content(index), content)
                for key, value in self.usage.items():
                    self.span.set_attribute(key, value)
                if OTEL_AVAILABLE:
                    self.span.set_status(Status(StatusCode.OK))
            elif OTEL_AVAILABLE:
                description = _stream_failure(error) if error is not None else "Stream ended before completion"
                self.span.set_status(Status(StatusCode.ERROR, description))
        finally:
            self.parts.clear()
            self.span.end()

    def __del__(self):
        # A consumer can abandon a plain iterator without closing it. Do not
        # perform network I/O (especially async I/O) from the GC fallback.
        self.finish()

    @contextmanager
    def closing(self, error=None, *, incomplete=False):
        try:
            yield
        except BaseException as close_error:
            self.finish(error=close_error)
            raise
        else:
            self.finish(error=error, incomplete=incomplete)


class _ResponseView:
    """The SDK helper closes stream.response directly. Before EOF, that is an early close."""

    def __init__(self, response, state):
        self._response = response
        self._state = state

    def __getattr__(self, name):
        return getattr(self._response, name)

    def close(self):
        with self._state.closing(incomplete=True):
            return self._response.close()

    async def aclose(self):
        with self._state.closing(incomplete=True):
            return await self._response.aclose()


class _Wrapper:
    def __init__(self, stream, state, collect):
        self._stream = stream
        self._state = state
        self._collect = collect

    def __getattr__(self, name):
        return getattr(self._stream, name)

    @property
    def response(self):
        # Keep this separate from the transport's response. Its internal close
        # can happen while the SDK is still decoding already-buffered chunks.
        return _ResponseView(self._stream.response, self._state)


class StreamWrapper(_Wrapper):
    def __iter__(self):
        return self

    def __next__(self):
        # Ending the span never cuts the caller off: items still come from the SDK.
        try:
            item = next(self._stream)
            if not self._state.ended:
                self._collect(item, self._state)
            return item
        except StopIteration:
            self._state.finish()
            raise
        except BaseException as error:
            self._state.finish(error=error)
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        with self._state.closing(exc):
            close = getattr(self._stream, "close", None)
            if close is not None:
                close()

    def close(self):
        self.__exit__(None, None, None)


class AsyncStreamWrapper(_Wrapper):
    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            item = await self._stream.__anext__()
            if not self._state.ended:
                self._collect(item, self._state)
            return item
        except StopAsyncIteration:
            self._state.finish()
            raise
        except BaseException as error:
            self._state.finish(error=error)
            raise

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        with self._state.closing(exc):
            # The provider SDKs use close(); async generators use aclose().
            close = getattr(self._stream, "close", None) or getattr(self._stream, "aclose", None)
            if close is not None:
                await close()

    async def close(self):
        await self.__aexit__(None, None, None)

    aclose = close


def wrap_stream(response, span, transform, collect, *, is_async=False, expected=1):
    if callable(getattr(response, "parse", None)):
        # Raw-response mode: the caller reads the body itself (parse, read,
        # iter_lines). Return it untouched and end the span as on return.
        if OTEL_AVAILABLE:
            span.set_status(Status(StatusCode.OK))
        span.end()
        return response
    wrapper = AsyncStreamWrapper if is_async else StreamWrapper
    return wrapper(response, _StreamState(span, transform, expected), collect)
