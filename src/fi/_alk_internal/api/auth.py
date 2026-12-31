"""Auth + HTTP client primitives.

``APIKeyAuth`` is the common base for every cloud client in the SDK. It
reads credentials from env vars (``FI_API_KEY`` / ``FI_SECRET_KEY``)
unless explicit keys are passed.
"""
import os
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, Generic, List, Optional, TypeVar, Union

from requests import Response
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ConnectTimeout
from requests.models import PreparedRequest
from requests_futures.sessions import FuturesSession
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError

from fi._alk_internal.api.types import HttpMethod, RequestConfig
from fi._alk_internal.utils.constants import (
    API_KEY_ENVVAR_NAME,
    DEFAULT_MAX_QUEUE,
    DEFAULT_MAX_WORKERS,
    DEFAULT_TIMEOUT,
    SECRET_KEY_ENVVAR_NAME,
    get_base_url,
)
from fi._alk_internal.utils.errors import (
    DatasetNotFoundError,
    EvaluationBadRequestError,
    EvaluationBatchDenied,
    EvaluationRefused,
    InvalidAuthError,
    MissingAuthError,
)
from fi._alk_internal.utils.executor import BoundedExecutor

try:  # urllib3 2.x; on 1.26 a failed lookup is a NewConnectionError.
    from urllib3.exceptions import NameResolutionError
except ImportError:  # pragma: no cover - depends on the installed urllib3
    NameResolutionError = NewConnectionError  # type: ignore[assignment,misc]

T = TypeVar("T")
U = TypeVar("U")

# Methods that may be sent again after any failure. Any other method (POST,
# PATCH, ...) may start work on the server that is finished, and billed, even
# when the client never sees the answer, so it is sent again only when the
# failure proves the request never left the client, or when the server answers
# with a 500 that reports nothing ran (see _declares_no_progress).
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# urllib3 reasons raised before a single byte of the request is written: the
# connection was never made (refused, unreachable, name not resolved, or the
# connect timed out).
_NEVER_CONNECTED = (NewConnectionError, NameResolutionError, ConnectTimeoutError)

# Errors raised at once and never sent again, whatever the method: a missing
# dataset, a batch refused partway (the finished items would run, and be
# charged, again), and a refusal (a 400 included: resending it repeats the
# same failure), which is final.
_RAISE_AT_ONCE = (
    DatasetNotFoundError,
    EvaluationBadRequestError,
    EvaluationBatchDenied,
    EvaluationRefused,
    InvalidAuthError,
)


_UNSET = object()


def _decode_error_body(response: Any) -> Any:
    """Decode an HTTP error response's JSON body at most once.

    Returns ``None`` when the body is not valid JSON or exceeds the parser's
    nesting limit, caching the result on the response so both the retry check
    and the response handler share one decode.
    """
    cached = getattr(response, "_fi_decoded_error_body", _UNSET)
    if cached is not _UNSET:
        return cached
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    try:
        setattr(response, "_fi_decoded_error_body", body)
    except Exception:
        pass
    return body


def _declares_no_progress(response: Any) -> bool:
    """True only for a 500 whose JSON body says that no item of the request ran.

    The body must be a JSON object holding both ``completed_results``, an empty
    list, and ``failed_index``, the integer 0 (a boolean does not count). Such
    an answer ran (and charged) nothing, so the request may be sent again.
    Current servers report a request in which nothing ran with a 400, which is
    never sent again; this covers a 500 that says the same.
    """
    if getattr(response, "status_code", None) != 500:
        return False
    body = _decode_error_body(response)
    if not isinstance(body, dict):
        return False
    if "completed_results" not in body or "failed_index" not in body:
        return False
    completed_results = body["completed_results"]
    failed_index = body["failed_index"]
    return (
        isinstance(completed_results, list)
        and len(completed_results) == 0
        and isinstance(failed_index, int)
        and not isinstance(failed_index, bool)
        and failed_index == 0
    )


def _record_responses(seen: List[Any]):
    """A requests ``response`` hook that records every response, one per hop."""

    def hook(response, *args, **kwargs):
        seen.append(response)
        return None

    return hook


def _prepared_url(url: str, params: Dict[str, Any]) -> Optional[str]:
    """The URL requests sends for ``url`` plus ``params``, or None if it cannot be built."""
    try:
        prepared = PreparedRequest()
        prepared.prepare_url(url, params)
        return prepared.url
    except Exception:
        return None


def _never_sent(
    exc: BaseException,
    method: str,
    url: str,
    params: Dict[str, Any],
    responses: List[Any],
) -> bool:
    """True only when ``exc`` proves this attempt reached no server at all.

    That holds for a connect failure (ConnectTimeout, or a ConnectionError
    caused by a refused connection, a failed name lookup or a connect timeout)
    on the first hop, with no response received in the attempt. Anything that
    cannot be proven (a read, write or reset failure, a failure after a
    redirect, any response) counts as possibly sent.
    """
    if responses:
        return False
    if getattr(exc, "response", None) is not None:
        return False
    if not isinstance(exc, ConnectTimeout):
        if type(exc) is not RequestsConnectionError:
            # Subclasses such as ProxyError and SSLError are not proven unsent.
            return False
        cause = exc.args[0] if exc.args else None
        if not (
            isinstance(cause, MaxRetryError)
            and isinstance(cause.reason, _NEVER_CONNECTED)
        ):
            return False
    failing = getattr(exc, "request", None)
    if failing is None:
        return True
    expected_url = _prepared_url(url, params)
    if expected_url is None:
        return False
    return (
        str(getattr(failing, "method", "") or "").upper() == method.upper()
        and getattr(failing, "url", None) == expected_url
    )


class ResponseHandler(Generic[T, U], ABC):
    """Parses + validates a requests.Response into a typed result."""

    @classmethod
    def parse(cls, response: Response) -> Union[T, U]:
        if not response.ok or response.status_code != 200:
            cls._handle_error(response)
        return cls._parse_success(response)

    @classmethod
    @abstractmethod
    def _parse_success(cls, response: Response) -> Union[T, U]:
        ...

    @classmethod
    @abstractmethod
    def _handle_error(cls, response: Response) -> None:
        ...


class HttpClient:
    """Thin async-capable HTTP client with retries."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        session: Optional[FuturesSession] = None,
        default_headers: Optional[Dict[str, str]] = None,
        **kwargs,
    ):
        self._base_url = (base_url or get_base_url()).rstrip("/")
        self._session = session or FuturesSession(
            executor=BoundedExecutor(
                bound=kwargs.get("max_queue", DEFAULT_MAX_QUEUE),
                max_workers=kwargs.get("max_workers", DEFAULT_MAX_WORKERS),
            ),
        )
        self._default_headers = default_headers or {}
        self._default_timeout = kwargs.get("timeout", DEFAULT_TIMEOUT)

    def request(
        self,
        config: RequestConfig,
        response_handler: Optional[ResponseHandler[T, U]] = None,
    ) -> Union[Response, T]:
        url = config.url
        headers = {**self._default_headers, **(config.headers or {})}
        params = config.params or {}
        # Don't turn an empty GET configuration into a JSON request body.
        # Keep explicit nonempty payloads and the existing default for writes.
        json_body = config.json or (None if config.method == HttpMethod.GET else {})
        timeout = config.timeout or self._default_timeout
        files = config.files or {}
        data = config.data or {}
        method = config.method.value
        idempotent = method.upper() in _IDEMPOTENT_METHODS

        response: Optional[Response] = None
        for attempt in range(config.retry_attempts):
            last_attempt = attempt == config.retry_attempts - 1
            # Every response this attempt receives, one per redirect hop.
            responses: List[Any] = []
            try:
                response = self._session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    data=data,
                    files=files,
                    timeout=timeout,
                    hooks={"response": _record_responses(responses)},
                ).result()

            except Exception as exc:
                # A partially-executed batch must not be resent: the finished
                # items would run (and be charged) again. A refusal is final.
                if isinstance(exc, _RAISE_AT_ONCE):
                    raise
                if last_attempt:
                    raise
                # The server finishes (and bills) work whose answer the client
                # never reads, so a non-idempotent request is sent again only
                # when this attempt provably reached no server.
                if not idempotent and not _never_sent(
                    exc, method, url, params, responses
                ):
                    raise
                time.sleep(config.retry_delay)
                continue

            if not idempotent and not last_attempt and _declares_no_progress(response):
                # The server says nothing ran, so nothing was charged: send it again.
                time.sleep(config.retry_delay)
                continue

            if not idempotent or not response_handler:
                break

            # An idempotent request is read inside the attempt, as before: an
            # error the handler raises (such as a 5xx) is retried, except a
            # missing dataset, a refused batch or another refusal (which is
            # final), and the last attempt's error goes to the caller.
            try:
                return response_handler.parse(response=response)
            except _RAISE_AT_ONCE:
                raise
            except Exception:
                if last_attempt:
                    raise
                time.sleep(config.retry_delay)

        if response is None:
            # No attempt was made (retry_attempts < 1).
            return None

        # A non-idempotent request the server answered is parsed once and never
        # sent again: whatever the handler raises (an error status, a refused
        # or partly-run batch, a body it cannot read) goes to the caller.
        if response_handler:
            return response_handler.parse(response=response)
        return response

    def close(self) -> None:
        self._session.close()


class APIKeyAuth(HttpClient):
    """HTTP client that injects FutureAGI API + secret key headers."""

    _fi_api_key: Optional[str] = None
    _fi_secret_key: Optional[str] = None

    def __init__(
        self,
        fi_api_key: Optional[str] = None,
        fi_secret_key: Optional[str] = None,
        fi_base_url: Optional[str] = None,
        **kwargs,
    ) -> None:
        self._fi_api_key = fi_api_key or os.environ.get(API_KEY_ENVVAR_NAME)
        self._fi_secret_key = fi_secret_key or os.environ.get(SECRET_KEY_ENVVAR_NAME)
        if self._fi_api_key is None or self._fi_secret_key is None:
            raise MissingAuthError(self._fi_api_key, self._fi_secret_key)

        super().__init__(
            base_url=fi_base_url,
            default_headers={
                "X-Api-Key": self._fi_api_key,
                "X-Secret-Key": self._fi_secret_key,
            },
            **kwargs,
        )
