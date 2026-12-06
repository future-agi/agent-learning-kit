"""Span ownership for streamed provider responses."""

from contextlib import contextmanager

from ..conventions import GenAIAttributes
from ..processors import OTEL_AVAILABLE

if OTEL_AVAILABLE:
    from opentelemetry.trace import Status, StatusCode


@contextmanager
def response_span(tracer, name, attributes, *, streaming):
    if not streaming:
        # Unchanged span handling for non-streaming calls: OTel's defaults still
        # record the failure and set the final "Type: message" ERROR description.
        with tracer.start_as_current_span(name, attributes=attributes) as span:
            try:
                yield span
            except Exception as error:
                if OTEL_AVAILABLE:
                    span.set_status(Status(StatusCode.ERROR, str(error)))
                    span.record_exception(error)
                raise
        return
    # Detach on return. Only a successfully returned stream takes ownership of
    # end(); even cancellation during create must end the span here.
    with tracer.start_as_current_span(
        name, attributes=attributes, end_on_exit=False,
        record_exception=False, set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except BaseException as error:
            try:
                if OTEL_AVAILABLE:
                    span.set_status(Status(StatusCode.ERROR, str(error)))
                    span.record_exception(error)
            finally:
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

    def text(self, index, value):
        if self.transform is not None and isinstance(value, str) and value:
            self.parts.setdefault(index, []).append(value)

    def terminal(self, index):
        if 0 <= index < self.expected:
            self.finished.add(index)

    def finish(self, *, reason=None):
        if self.ended:
            return
        self.ended = True
        try:
            if reason is None and len(self.finished) == self.expected:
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
                self.span.set_status(Status(StatusCode.ERROR, reason or "Stream ended before completion"))
        finally:
            self.parts.clear()
            self.span.end()

    def __del__(self):
        # A consumer can abandon a plain iterator without closing it. Do not
        # perform network I/O (especially async I/O) from the GC fallback.
        self.finish()

    @contextmanager
    def closing(self, reason=None):
        try:
            yield
        except BaseException as close_error:
            self.finish(reason=type(close_error).__name__)
            raise
        else:
            self.finish(reason=reason)


# A drained stream has already finished at EOF, so a close through the response
# view means the helper stopped early or rejected the last chunk it was given
# (e.g. structured output cut off at the length limit).
_HELPER_CLOSED = "Stream closed before the helper reached its end"


class _ResponseView:
    """The SDK chat helper closes stream.response directly, bypassing stream.close."""

    def __init__(self, response, state):
        self._response = response
        self._state = state

    def __getattr__(self, name):
        return getattr(self._response, name)

    def close(self):
        with self._state.closing(_HELPER_CLOSED):
            return self._response.close()

    async def aclose(self):
        with self._state.closing(_HELPER_CLOSED):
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
            self._state.finish(reason=type(error).__name__)
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        with self._state.closing(type(exc).__name__ if exc is not None else None):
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
            self._state.finish(reason=type(error).__name__)
            raise

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        with self._state.closing(type(exc).__name__ if exc is not None else None):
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
