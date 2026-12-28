"""Train a model against a hosted Future AGI environment.

PR 7. The customer side of the RL endpoints: a trainer asks for a task, drives an episode one
action at a time, and gets a reward that means what a Future AGI simulation verdict means.
We host the world, the simulated people and the grading; your model and your training loop
stay with you, and nothing about them crosses this boundary.

The shape is a context manager, because an episode holds a real world on our side and leaving
one open holds capacity you are paying attention to:

    import fi.alk as alk

    with alk.trainer.episode("retail@retail_base", split="train", index=0) as episode:
        order = episode.call("look_up_order", order_id="ORD-1041")
        policy = episode.call("return_policy")
        if order.output["days_since_delivery"] <= policy.output["window_days"]:
            episode.call("refund", order_id=order.output["order_id"])
        else:
            episode.say("That order is outside our returns window, so I cannot refund it.")
        result = episode.finish()

    if result.graded:
        train_on(result.reward)      # 1.0 or 0.0
    else:
        skip(result.grading_detail)  # the trial was never judged

**The one rule worth reading twice.** ``result.reward`` is ``None``, not ``0.0``, when a trial
could not be graded -- a judge outage, evidence that could not be read, a cancellation. Zero
means "your model did the wrong thing"; ``None`` means "nobody knows". Training on ``None`` as
if it were zero teaches a model that correct behaviour was wrong, so ``graded`` is the field to
branch on and ``reward`` is only meaningful once it is true.

``finish()`` ends the rollout the way any Open Reward Standard client does: it calls the terminal
tool the environment advertises, which freezes the episode, grades it and returns the reward,
and then releases the world.

Retries are deliberately narrow. An action carries an id, and re-sending the same call with the
same id reconnects to that action rather than performing it again -- which is what makes a
dropped response safe for a write like a refund, even when the first request never arrived. That window is short, so this client reconnects once and then reports
the ambiguity instead of guessing. It never retries a write on a fresh id, because a second
refund is a real second refund.
"""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import uuid
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol, Sequence
from urllib.parse import quote

import httpx
import requests

from .config import current_config, get_api_key, get_secret_key
from .media import Media, from_wire

logger = logging.getLogger(__name__)

# Neutral default system prompt for corpus/answer-carrying tasks (shared by trainers and Platform evaluator).
CORPUS_SYSTEM_PROMPT = (
    "Follow the instructions in the prompt carefully and provide your final answer directly."
)

# Our own field on a terminal result, carrying what the standard cannot express.
GRADING_FIELD = "futureagi_grading"
WEIGHTED_REWARD_V1 = "futureagi.reward.weighted_subgoals.v1"
WEIGHTED_REWARD_HEADER = "X-FI-Weighted-Reward"
WEIGHTED_REWARD_UNAVAILABLE_CODE = "weighted_reward_unavailable"
_DEFAULT_TIMEOUT = 60.0
# A create waits for about two lane jobs, each up to the sandbox's lane timeout (300s by default, longer for a slow-probing
# agent): its own reset, and before it either the job ahead of it or the one failed lane its mend repairs (a create that
# mended does not also wait for the turn). Its timeout is past both, plus a margin, so the SDK never gives up on an episode
# the server is still opening.
_DEFAULT_CREATE_TIMEOUT = 2 * 300.0 + 60.0
# An action's stream can be silent while it runs: the terminal tool sends nothing until judging ends.
_STREAM_READ_TIMEOUT = 600.0

# Platform's RL front door. The default address is the configured API URL plus this prefix; a
# `base_url` you pass yourself is the whole root and is used exactly as given.
RL_PATH = "/simulate/api/rl/v1"
# While a session's sandbox boots, the front door answers 503 + `X-Backend-State: starting` and
# a `Retry-After`. We wait that out for up to this long per call: just past Platform's own boot limit
# (15 minutes), after which it has failed the session and answers with why.
_STARTING_PATIENCE = 16 * 60.0
_DEFAULT_RETRY_AFTER = 2.0
# Both of a session's idle deadlines (Platform's and the sandbox's) are 15 minutes; a ping after this long with no call
# keeps a slow episode alive. A session also has a 4-hour cap from its creation that no ping extends.
DEFAULT_KEEPALIVE_SECONDS = 240.0
# The error code an organisation's live-session cap answers with (HTTP 429), kept when the SDK stops waiting for room.
SESSION_LIMIT_CODE = "rl_session_limit"
# Swapped out in tests so they never sleep for real.
_now = time.monotonic
_sleep = time.sleep


class TrainerError(RuntimeError):
    """The service refused, or the episode cannot continue.

    ``code`` is the service's error code when it sent one, such as ``sandbox_lost``,
    ``rl_session_limit`` or ``rl_admissions_closed``.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        # The HTTP status the service answered with, when there was one.
        self.status = status
        self.retryable = retryable


# The terminal tool was refused (for one, the finishing call already landed but its reply was lost), or an action's
# result could not be parsed. One episode's grade is lost; the run is fine.
TERMINAL_REFUSED_CODE = "terminal_refused"
RESULT_UNREADABLE_CODE = "result_unreadable"
# Coded transient 5xx responses from Platform's RL front door and built-env bridge: one episode or attempt
# failed transiently, not the training run.
_TRANSIENT_5XX_CODES = frozenset(
    {
        "sandbox_unavailable",
        "sandbox_not_ready",
        "sandbox_start_unavailable",
        "response_too_large",
        "environment_unavailable",
        "scheduler_unavailable",
        "session_starting",
    }
)
# A sample that hit one of these lost its episode, not its label: a trainer drops it and carries on.
_DROP_CODES = (
    frozenset(
        {
            "session_expired",
            "sandbox_lost",
            SESSION_LIMIT_CODE,
            TERMINAL_REFUSED_CODE,
            RESULT_UNREADABLE_CODE,
        }
    )
    | _TRANSIENT_5XX_CODES
)
# These end the run: the trainer's key, its access, its admissions or its run are no longer valid, or the platform
# cannot isolate the agent from the hidden checks, so carrying on would only fail again.
_FATAL_CODES = frozenset(
    {
        "session_cancelled",
        "test_split_refused",
        "rl_admissions_closed",
        "sandbox_isolation_unavailable",
    }
)
_FATAL_HTTP_STATUSES = frozenset({400, 401, 403, 404})


# Transient server/gateway errors on plain requests are dropped just like mid-stream transport drops.
_TRANSIENT_HTTP_STATUSES = frozenset({500, 502, 503, 504})
_UNCODED_SERVER_CODES = frozenset({None, "", "server_error"})


def _has_ssl_cause(error: BaseException) -> bool:
    """True when an exception or its cause chain is a TLS/SSL failure."""
    seen: set[int] = set()
    cur: BaseException | None = error
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (ssl.SSLError, requests.exceptions.SSLError)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def is_connect_error(error: BaseException) -> bool:
    """True for connect-phase failures (DNS, refused, TLS, connect timeout) before a request is served."""
    return isinstance(
        error,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ConnectTimeout,
        ),
    )


def _is_transient_transport(error: BaseException) -> bool:
    """True only for mid-flight network/timeout/protocol drops, never config or TLS errors."""
    if _has_ssl_cause(error):
        return False
    if isinstance(
        error,
        (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True
    # In requests, SSLError and ProxyError subclass ConnectionError; neither is a transient drop.
    return isinstance(error, requests.exceptions.ConnectionError) and not isinstance(
        error, (requests.exceptions.SSLError, requests.exceptions.ProxyError)
    )


def _error_fields(body: Any) -> Mapping[str, Any]:
    fields = body if isinstance(body, Mapping) else {}
    if isinstance(fields.get("detail"), Mapping):
        fields = fields["detail"]
    return fields


def _extract_error_code(body: Any) -> str | None:
    code = _error_fields(body).get("error")
    return str(code) if code is not None else None


def _is_transient_http(status: int, body: Any) -> bool:
    """True when status is 500/502/503/504 and the error is uncoded or a retryable transient platform error."""
    if status not in _TRANSIENT_HTTP_STATUSES:
        return False
    code = _extract_error_code(body)
    if code in _FATAL_CODES:
        return False
    if code in _UNCODED_SERVER_CODES or code in _TRANSIENT_5XX_CODES:
        return True
    return _error_fields(body).get("retryable") is True


# Backwards-compatible alias for internal callers/tests.
_is_uncoded_transient_http = _is_transient_http


def _is_connect_before_send(exc: BaseException) -> bool:
    """True for connection errors that failed before any request bytes were sent."""
    return isinstance(
        exc,
        (
            requests.exceptions.ConnectTimeout,
            httpx.ConnectTimeout,
            httpx.ConnectError,
        ),
    )


def _classify_stream_error(exc: BaseException, url: str) -> BaseException:
    """Classify a transport exception raised during ``stream()``."""
    if not _is_transient_transport(exc):
        return TrainerError(f"the request failed before reaching the service: {exc}")
    if not url.rstrip("/").endswith("/call") or _is_connect_before_send(exc):
        return exc
    return ActionAmbiguous(f"the connection dropped before the result arrived: {exc}")


def drop_reason(error: BaseException) -> str | None:
    """Why a failed episode should be dropped as a sample, or ``None`` when the error must reach the trainer.

    Dropped: a session that expired or was closed (410), a lost sandbox, the org's session cap outlasting the wait, a
    refused terminal tool, a result that could not be read, an action whose outcome is unknown, transient transport
    errors, and transient gateway or coded platform 500/502/503/504 errors (such as ``sandbox_unavailable``,
    ``sandbox_not_ready``, ``sandbox_start_unavailable``, ``response_too_large``). Raised: a refused request or key
    (400, 401, 403, 404), fatal coded 503s (such as ``rl_admissions_closed``), config/TLS/proxy errors, the test
    split, a cancelled session, and anything this client does not recognise.
    """
    if isinstance(error, ActionAmbiguous):
        return "action_ambiguous"
    if _is_transient_transport(error):
        return "transport_error"
    if not isinstance(error, TrainerError):
        return None
    if error.code in _FATAL_CODES or error.status in _FATAL_HTTP_STATUSES:
        return None
    if error.code in _DROP_CODES:
        return error.code
    if error.status == 410:
        return error.code or "session_closed"
    if error.status in _TRANSIENT_HTTP_STATUSES:
        if error.code in _UNCODED_SERVER_CODES:
            return "transport_error"
        if error.retryable:
            return error.code or "transport_error"
    return None


def retry_terminal(error: BaseException) -> bool:
    """Whether a failed terminal call is worth one more try: it failed before running, so nothing was graded twice."""
    if isinstance(error, ActionAmbiguous):
        return False
    if _is_transient_transport(error):
        return True
    return (
        isinstance(error, TrainerError)
        and error.status in _TRANSIENT_HTTP_STATUSES
        and bool(error.retryable)
    )


class ActionAmbiguous(TrainerError):
    """A write may or may not have landed, and the service could not say which.

    Raised rather than retried. Re-sending a refund on a new id would be a second refund, and
    treating it as a failure would train against an action that may have succeeded, so the
    honest move is to surface it and let the caller drop the episode.
    """


class BackendStarting(TrainerError):
    """The front door said 503 `starting`: the sandbox is booting and the call did not run.

    A transport raises this so the wait-and-retry sits in one place. Any other 503 is not this.
    """

    def __init__(self, retry_after: float = _DEFAULT_RETRY_AFTER) -> None:
        super().__init__("the session's sandbox is still starting")
        self.retry_after = retry_after


class CapacityFull(BackendStarting):
    """The front door said 429 with a Retry-After: every sandbox the organization may hold is in use.

    The session was refused, not queued, and nothing ran; waiting and asking again is the whole
    remedy, so it is waited out exactly as a booting sandbox is.
    """

    def __init__(self, retry_after: float = _DEFAULT_RETRY_AFTER) -> None:
        super().__init__(retry_after)
        self.args = ("no capacity right now; retrying after Retry-After",)


def _starting(status: int, headers: Mapping[str, str]) -> BackendStarting | None:
    if status == 429 and headers.get("Retry-After"):
        try:
            return CapacityFull(float(headers["Retry-After"]))
        except ValueError:
            return CapacityFull()
    if status != 503 or headers.get("X-Backend-State", "").lower() != "starting":
        return None
    try:
        return BackendStarting(float(headers.get("Retry-After", "")))
    except ValueError:  # absent, or an HTTP-date we do not parse
        return BackendStarting()


@dataclass(frozen=True)
class Observation:
    """One observation from an episode, preserving ordered text and multimodal parts."""

    parts: tuple[str | Media, ...] = ()

    @property
    def text(self) -> str:
        """All text parts joined with blank lines, matching ``Episode.prompt()``."""
        return "\n\n".join(part for part in self.parts if isinstance(part, str))

    @property
    def media(self) -> tuple[Media, ...]:
        """All image/audio media parts in wire order."""
        return tuple(part for part in self.parts if isinstance(part, Media))


@dataclass(frozen=True)
class TaskGroup:
    """One contiguous group of tasks within a split, addressed by ``[start, start + count)``."""

    key: str
    labels: Mapping[str, str]
    start: int
    count: int


@dataclass(frozen=True)
class ToolResult:
    """One action's outcome, as the participant sees it."""

    tool: str
    ok: bool
    output: Any = None
    error: str | None = None
    # Why it was refused when the service says: "input_validation" (fix the call), "not_found"
    # (no such tool), "episode_finished"; None for a refusal by the world's own rules.
    reason: str | None = None
    # The episode ended on this action (the simulated person left the conversation). Its
    # reward is already decided: call `finish()` to collect it.
    finished: bool = False
    # Decoded multimodal blocks (image/audio) returned alongside the tool output, in wire order.
    media: tuple[Media, ...] = ()


@dataclass(frozen=True)
class EpisodeResult:
    """The terminal result: what the trial earned, and whether it was judged at all."""

    reward: float | None
    graded: bool
    status: str
    grading_code: str | None = None
    grading_detail: str | None = None
    # The rules that scored it, and what was scored: compare rewards only when these match.
    reward_definition: str | None = None
    provenance: Mapping[str, Any] | None = None
    # Each sub-goal's outcome (True, False, or None when undecided), to shape your own signal from. Not the reward:
    # the reward is ``reward``, and these never change it.
    sub_goals: Mapping[str, bool | None] | None = None
    # The optional weighted reward, for training only, when the episode was opened with ``weighted_reward=``. None when
    # the trial has none; ``weighted_reward_reason`` says why. Never use it to evaluate: report ``reward``.
    weighted_reward: float | None = None
    weighted_reward_definition: str | None = None
    weighted_reward_reason: str | None = None
    weighted_reward_detail: Mapping[str, Any] | None = None
    # How the episode stopped, apart from its verdict: "completed", "step_limit", "customer_done", ...
    ended: str | None = None

    @property
    def usable(self) -> bool:
        """Whether this trial carries a training label. Prefer this over ``reward is not None``."""
        return self.graded and self.reward is not None


class Transport(Protocol):
    """The HTTP calls this client makes. Injectable so a trainer can be tested offline."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]: ...

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        """Server-sent events as (event name, raw data). Data is text, not decoded JSON."""
        ...


class RequestsTransport:
    """The default transport, matching the rest of the SDK's use of ``requests``."""

    def __init__(
        self,
        timeout: float = _DEFAULT_TIMEOUT,
        create_timeout: float = _DEFAULT_CREATE_TIMEOUT,
    ) -> None:
        self.timeout = timeout
        self.create_timeout = create_timeout
        self._session = requests.Session()

    def close(self) -> None:
        self._session.close()

    def _timeout_for(self, url: str) -> float:
        """`/create` and `/create_session` open a world on our side, which takes longer than any other call."""
        return (
            self.create_timeout
            if url.rstrip("/").endswith(("/create", "/create_session"))
            else self.timeout
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        response = self._session.request(
            method,
            url,
            headers=dict(headers),
            json=json_body,
            timeout=self._timeout_for(url),
        )
        if (starting := _starting(response.status_code, response.headers)) is not None:
            raise starting
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {"detail": response.text}

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        """Server-sent events, yielded as (event name, raw data) as they arrive.

        A connection that drops or times out mid-stream is ambiguous, since the action may have
        landed: ``Episode.reconnect`` re-sends it under the same id.
        """
        try:
            yield from self._events(method, url, headers=headers, json_body=json_body)
        except requests.RequestException as exc:
            classified = _classify_stream_error(exc, url)
            if classified is exc:
                raise
            raise classified from exc

    def _events(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any
    ) -> Iterator[tuple[str, str]]:
        with self._session.request(
            method,
            url,
            headers={**headers, "Accept": "text/event-stream"},
            json=json_body,
            timeout=(self.timeout, max(self._timeout_for(url), _STREAM_READ_TIMEOUT)),
            stream=True,
        ) as response:
            if (
                starting := _starting(response.status_code, response.headers)
            ) is not None:
                raise starting
            if response.status_code >= 400:
                _refuse_stream(response.status_code, response.text)
            yield from sse_events(response.iter_lines(decode_unicode=True))


def _refuse_stream(status: int, text: str) -> None:
    """A stream refused before its first event.

    Parses JSON payloads even on 5xx so coded platform errors (such as ``rl_admissions_closed``)
    and uncoded transient server/gateway statuses (500/502/503/504) keep their exact classification.
    501 remains a fatal ``TrainerError``; other uncoded 5xx responses remain ambiguous.
    """
    try:
        body: Any = json.loads(text)
    except ValueError:
        body = {"detail": text}
    code = _extract_error_code(body)
    if (
        status >= 500
        and status != 501
        and status not in _TRANSIENT_HTTP_STATUSES
        and code in _UNCODED_SERVER_CODES
    ):
        raise ActionAmbiguous(
            f"the service refused with {status}: {text}", status=status
        )
    Episode._raise_for(status, body)
    raise TrainerError(f"the service refused with {status}: {text}", status=status)


class SseParser:
    """Server-sent events, one line at a time. Shared by the sync and async transports so both read a stream alike."""

    def __init__(self) -> None:
        self._name = ""
        self._data: list[str] = []

    def feed(self, raw: str | None) -> tuple[str, str] | None:
        """One line in; the finished (event name, raw data) when the line ends an event, else None."""
        line = raw or ""
        if not line:
            # A blank line ends one event; its data lines are joined with newlines.
            event = (self._name, "\n".join(self._data)) if self._name else None
            self._name, self._data = "", []
            return event
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            self._name = value
        elif field == "data":
            self._data.append(value)
        return None


def sse_events(lines: Iterable[str | None]) -> Iterator[tuple[str, str]]:
    """Server-sent events from a stream's lines, as (event name, raw data)."""
    parser = SseParser()
    for raw in lines:
        if (event := parser.feed(raw)) is not None:
            yield event


def _waited_too_long(starting: BackendStarting) -> TrainerError:
    """What a caller gets once the SDK stops waiting: the org's session cap keeps its own code, a boot does not."""
    if isinstance(starting, CapacityFull):
        return TrainerError(
            f"your organisation's live RL sessions stayed at its limit for {_STARTING_PATIENCE:.0f}s; close idle "
            "episodes or lower max_concurrent_sessions",
            code=SESSION_LIMIT_CODE,
        )
    return TrainerError(
        f"the session's sandbox was still starting after {_STARTING_PATIENCE:.0f}s"
    )


class _Patient:
    """Wraps a transport so a `BackendStarting` is waited out instead of surfaced.

    Safe for every call it wraps: the front door answers "starting" before it forwards anything,
    so the action has not run, and ``/call`` carries its own action id besides. The wait is
    bounded per call; past it the caller gets a plain `TrainerError`.
    """

    def __init__(self, inner: Transport) -> None:
        self._inner = inner

    @staticmethod
    def _wait(starting: BackendStarting, deadline: float) -> None:
        remaining = deadline - _now()
        if remaining <= 0:
            raise _waited_too_long(starting) from starting
        _sleep(min(max(starting.retry_after, 1.0), remaining))

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        deadline = _now() + _STARTING_PATIENCE
        while True:
            try:
                return self._inner.request(
                    method, url, headers=headers, json_body=json_body
                )
            except BackendStarting as starting:
                self._wait(starting, deadline)

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        deadline = _now() + _STARTING_PATIENCE
        while True:
            yielded = False
            try:
                for event in self._inner.stream(
                    method, url, headers=headers, json_body=json_body
                ):
                    yielded = True
                    yield event
                return
            except BackendStarting as starting:
                if yielded:  # "starting" only ever answers a call's first byte
                    raise
                self._wait(starting, deadline)


class _Tracked:
    """Wraps a transport and records when the episode last talked to the service, and whether a call is in flight.

    The keepalive reads it: any call already refreshes both idle deadlines, so a ping is only sent after a real silence.
    """

    def __init__(self, inner: Transport) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self._in_flight = 0
        self._last = _now()

    def _begin(self) -> None:
        with self._lock:
            self._in_flight += 1
            self._last = _now()

    def _end(self) -> None:
        with self._lock:
            self._in_flight -= 1
            self._last = _now()

    def touch(self) -> None:
        with self._lock:
            self._last = _now()

    def quiet_for(self) -> float | None:
        """Seconds since the last call ended, or None while one is in flight."""
        with self._lock:
            return None if self._in_flight else _now() - self._last

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        self._begin()
        try:
            return self._inner.request(
                method, url, headers=headers, json_body=json_body
            )
        finally:
            self._end()

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> Iterator[tuple[str, str]]:
        self._begin()
        try:
            yield from self._inner.stream(
                method, url, headers=headers, json_body=json_body
            )
        finally:
            self._end()


class _Keepalive:
    """Pings a session after ``every`` seconds with no call, from its own thread and its own transport.

    The episode's ``requests.Session`` is not thread-safe, so the ping never shares it. A ping that fails is not an
    error: the next real call reports an expired session with its own code.
    """

    def __init__(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        every: float,
        tracked: _Tracked,
        transport: Transport,
    ) -> None:
        self._url = url
        self._headers = dict(headers)
        self._every = every
        self._tracked = tracked
        self._stop = threading.Event()
        self._transport = transport
        self.pings = 0
        self._thread = threading.Thread(
            target=self._loop, name="fi-alk-keepalive", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def _due_in(self) -> float:
        quiet = self._tracked.quiet_for()
        return self._every if quiet is None else max(self._every - quiet, 0.0)

    def tick(self) -> bool:
        """Ping if the session has been quiet for ``every`` seconds. Returns whether it pinged."""
        quiet = self._tracked.quiet_for()
        if quiet is None or quiet < self._every:
            return False
        try:
            self._transport.request("POST", self._url, headers=self._headers)
        except Exception as exc:  # noqa: BLE001 - a lost ping is reported by the next real call
            logger.warning("keepalive ping failed: %s", exc)
            self._tracked.touch()
            return False
        self.pings += 1
        self._tracked.touch()
        return True

    def _loop(self) -> None:
        while not self._stop.wait(self._due_in() or 1.0):
            self.tick()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=5.0)


def speech_tool_name(listing: Mapping[str, Any]) -> str | None:
    """The speech tool a tools listing names; ``None`` when it names none or the environment has no conversation."""
    entry = listing.get("speech_tool")
    name = entry.get("name") if isinstance(entry, Mapping) else None
    return str(name) if name else None


def _note_listing(episode: Any, listing: Mapping[str, Any]) -> None:
    """Keep what a tools listing says on a sync or async episode: its terminal tool (and arg), and its speech tool when the
    listing carries the key (only the provider-shaped ones do; the plain ORS one never does)."""
    terminal_entry = listing.get("terminal_tool")
    if isinstance(terminal_entry, Mapping):
        episode._terminal_tool = terminal_entry.get("name")
        arg = terminal_entry.get("arg")
        episode._terminal_arg = str(arg) if arg else None
        episode._terminal_listed = True
    elif "terminal_tool" in listing:
        episode._terminal_tool = None
        episode._terminal_arg = None
        episode._terminal_listed = True
    if "speech_tool" in listing:
        episode._speech_tool = speech_tool_name(listing)
        episode._listed = True


class Episode:
    """One open episode. Obtained from ``episode()``, which closes it for you."""

    def __init__(
        self,
        *,
        base_url: str,
        environment: str,
        session_id: str,
        headers: Mapping[str, str],
        transport: Transport,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._environment = environment
        self._session_id = session_id
        self._headers = {**headers, "X-Session-ID": session_id}
        self._transport = transport
        self._finished = False
        self._last_action: tuple[str, str, Mapping[str, Any]] | None = None
        self._terminal_tool: str | None = None
        self._terminal_arg: str | None = None
        self._terminal_listed = False
        self._speech_tool: str | None = None
        self._listed = False
        self._warned_prompt_media = False
        # Set when an action came back finished, e.g. the simulated person ended the conversation.
        self._ended: EpisodeResult | None = None

    # --- reading the episode -----------------------------------------------------------

    @property
    def session_id(self) -> str:
        """The session this episode runs in, as the platform's session list names it."""
        return self._session_id

    @property
    def terminal_tool(self) -> str | None:
        """The tool that ends the episode and returns its reward, as the environment advertises it."""
        if not self._terminal_listed and self._terminal_tool is None:
            self._listing()
        return self._terminal_tool

    @property
    def terminal_arg(self) -> str | None:
        """The string argument the terminal tool expects for a final answer, or ``None``."""
        if not self._terminal_listed:
            self._listing()
        return self._terminal_arg

    @property
    def speech_tool(self) -> str | None:
        """The tool that speaks to the simulated person, as the environment advertises it; ``None`` when it has none.

        Only the provider-shaped listings name it, so the first read asks for the ``openai`` one, once per episode.
        The name is that listing's (a tool called ``say`` can be listed as ``say_``); ``call`` takes either.
        """
        if not self._listed:
            terminal = self._terminal_tool
            terminal_arg = self._terminal_arg
            terminal_listed = self._terminal_listed
            self._listing("openai")
            # Keep the terminal tool's own name if it was already read; the provider alias is not needed here.
            self._terminal_tool = terminal or self._terminal_tool
            if terminal_listed:
                self._terminal_arg = terminal_arg
                self._terminal_listed = True
            self._listed = True
        return self._speech_tool

    @staticmethod
    def _parse_observation(body: Any) -> Observation:
        blocks = body if isinstance(body, list) else []
        decoded: list[str | Media] = []
        # Decode through fi.alk.media.from_wire to preserve wire order and strip audio marker text,
        # while still handling bare {"type": "text"} blocks with missing/None "text" as "" and
        # skipping legacy URL-only image blocks (no "data" field) for backwards compatibility.
        normalized: list[Mapping[str, Any]] = []
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            btype = block.get("type")
            if btype == "image" and (
                "data" not in block
                or (block.get("data") is None and bool(block.get("url")))
            ):
                continue
            if btype == "text" and not isinstance(block.get("text"), str):
                normalized.append({**block, "text": str(block.get("text") or "")})
            else:
                normalized.append(block)
        decoded.extend(from_wire(normalized))
        return Observation(parts=tuple(decoded))

    @staticmethod
    def _parse_prompt(body: Any) -> str:
        return Episode._parse_observation(body).text

    @staticmethod
    def _tools_query(format: str | None = None) -> str:  # noqa: A002
        return f"?format={quote(format, safe='')}" if format else ""

    @staticmethod
    def _validate_call(finished: bool, ended: EpisodeResult | None) -> None:
        if finished:
            raise TrainerError("this episode is finished; open a new one")
        if ended is not None:
            raise TrainerError(
                "the conversation has ended; call finish() to collect the reward"
            )

    @staticmethod
    def _parse_stream_json(final: str | None, action_id: str) -> dict[str, Any]:
        if final is None:
            raise ActionAmbiguous(
                f"the stream for action {action_id} ended without a result"
            )
        try:
            return json.loads(final)
        except ValueError as exc:
            raise TrainerError(
                f"the result could not be read: {exc}", code=RESULT_UNREADABLE_CODE
            ) from exc

    @staticmethod
    def _finish_result(
        payload: Mapping[str, Any] | None,
        ended: EpisodeResult | None,
        unreleased: str | None,
    ) -> EpisodeResult:
        if payload is None:
            result = ended
        elif not payload.get("ok"):
            raise TrainerError(
                f"the terminal tool was refused: {payload.get('error')}",
                code=TERMINAL_REFUSED_CODE,
            )
        else:
            result = Episode._episode_result(payload)
        if unreleased is not None:
            warnings.warn(
                f"the episode was graded but not released: {unreleased}", stacklevel=2
            )
        return result  # type: ignore[return-value]

    def _get_once(self, url: str) -> Any:
        """Idempotent GET with one retry on a transient transport or uncoded 502/503/504 error."""
        for attempt in range(2):
            try:
                status, body = self._transport.request(
                    "GET", url, headers=self._headers
                )
            except Exception as exc:
                if attempt == 0 and _is_transient_transport(exc):
                    continue
                raise
            if attempt == 0 and _is_transient_http(status, body):
                continue
            self._raise_for(status, body)
            return body
        raise AssertionError("unreachable")

    def observation(self) -> Observation:
        """The task observation with ordered text and multimodal image/audio parts."""
        return self._parse_observation(
            self._get_once(f"{self._base}/{self._environment}/prompt")
        )

    def prompt(self) -> str:
        """The task, and anything the simulated person has said so far."""
        obs = self.observation()
        if obs.media and not self._warned_prompt_media:
            self._warned_prompt_media = True
            warnings.warn(
                "this episode's prompt includes image or audio media that prompt() discards; "
                "call episode.observation() instead",
                UserWarning,
                stacklevel=2,
            )
        return obs.text

    def tools(self, format: str | None = None) -> list[dict[str, Any]]:  # noqa: A002
        """The tools this task permits, with their argument schemas.

        ``format`` asks for them in a model provider's shape: ``"openai"``, ``"anthropic"`` or
        ``"mcp"`` (these include the tool that ends the episode, so the list can be passed to that
        provider as it is). The default is the Open Reward Standard's own shape. An unknown format
        raises ``TrainerError`` naming the supported ones.
        """
        listing = self._listing(format)
        return list(listing.get("tools") or [])

    def _listing(self, format: str | None = None, *, note: bool = True) -> Mapping[str, Any]:  # noqa: A002
        """The tools listing. ``note=False`` only reads it: the episode keeps the terminal and speech tool it knows."""
        query = self._tools_query(format)
        body = self._get_once(f"{self._base}/{self._environment}/task_tools{query}")
        listing = body if isinstance(body, Mapping) else {}
        if note:
            _note_listing(self, listing)
        return listing

    # --- acting ------------------------------------------------------------------------

    def call(self, tool: str, /, **arguments: Any) -> ToolResult:
        """Run one tool and return what it gave back.

        A failed action is a ``ToolResult`` with ``ok=False``, not an exception: a refusal is
        something a model should be able to see and respond to, the same way a person would.
        """
        return self._call(tool, arguments)

    def _call(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        action_id: str | None = None,
    ) -> ToolResult:
        self._validate_call(self._finished, self._ended)
        aid = action_id or uuid.uuid4().hex
        args = dict(arguments)
        self._last_action = (aid, tool, args)
        return self._settle(tool, self._run(tool, args, aid))

    def _settle(self, tool: str, payload: Mapping[str, Any]) -> ToolResult:
        result = self._to_result(tool, payload)
        if result.finished:
            self._ended = self._episode_result(payload)
        return result

    def say(self, message: str, *, tool: str | None = None) -> ToolResult:
        """Speak to the simulated person. Dialogue is an action, so its order is preserved.

        With no ``tool`` it speaks through the environment's ``speech_tool`` once that is known (after reading
        ``speech_tool`` or ``tools(format=...)``), and through ``"say"`` otherwise. It never makes a call of its own to
        find out.
        """
        return self.call(tool or self._speech_tool or "say", message=message)

    def reconnect(self) -> ToolResult | None:
        """Re-send the last action under its own id, to recover from a dropped connection.

        Returns ``None`` when nothing has been sent yet. If the first request landed, the
        service replays its result and does not act again; if it never arrived, the service
        runs it now, once. Either way the action happens exactly once. The service keeps a
        completed result until the episode is finished, so this is for a retry, not for history.
        """
        if self._last_action is None:
            return None
        action_id, tool, arguments = self._last_action
        return self._settle(
            tool, self._run(tool, arguments, action_id, reconnecting=True)
        )

    def _run(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        action_id: str,
        *,
        reconnecting: bool = False,
    ) -> dict[str, Any]:
        """One call's `RunToolOutput`, reassembled from the stream: chunks, then the end."""
        pieces: list[str] = []
        final: str | None = None
        raised: str | None = None
        for name, data in self._transport.stream(
            "POST",
            f"{self._base}/{self._environment}/call",
            headers=self._headers,
            json_body={"name": tool, "input": dict(arguments), "task_id": action_id},
        ):
            if name == "chunk":
                pieces.append(data)
            elif name == "end":
                pieces.append(data)
                final = "".join(pieces)
            elif name == "error":
                raised = data or "the action failed"

        if raised is not None:
            # The service could not say whether the action landed. Re-send the same call under
            # the same id once, then stop: the service replays or runs it, never both.
            if reconnecting:
                raise ActionAmbiguous(raised)
            return self._run(tool, arguments, action_id, reconnecting=True)
        return self._parse_stream_json(final, action_id)

    @staticmethod
    def _to_result(tool: str, payload: Mapping[str, Any]) -> ToolResult:
        """A `RunToolOutput` as the participant sees it. The tool's own result rides in a text
        block as JSON, so it is decoded back to the value the tool returned, while any image/audio
        blocks are decoded into ``ToolResult.media``."""
        if not payload.get("ok"):
            return ToolResult(
                tool=tool,
                ok=False,
                error=str(payload.get("error") or "refused"),
                reason=payload.get("reason"),
            )
        body = payload.get("output") or {}
        blocks = body.get("blocks") or []
        obs = Episode._parse_observation(blocks)
        text = "\n".join(part for part in obs.parts if isinstance(part, str))
        try:
            output: Any = json.loads(text) if text else None
        except ValueError:
            output = text
        return ToolResult(
            tool=tool,
            ok=True,
            output=output,
            finished=bool(body.get("finished")),
            media=obs.media,
        )

    # --- finishing ---------------------------------------------------------------------

    @staticmethod
    def _terminal_arguments(
        answer: str | None, terminal_arg: str | None
    ) -> dict[str, Any]:
        if answer is not None:
            if terminal_arg is None:
                raise TrainerError(
                    "this environment's terminal tool accepts no answer argument; call finish() without answer"
                )
            if not isinstance(answer, str):
                raise TrainerError("finish(answer=...) requires a string answer")
            return {terminal_arg: answer}
        if terminal_arg is not None:
            return {terminal_arg: ""}
        return {}

    def finish(self, answer: str | None = None) -> EpisodeResult:
        """Grade the episode and release it. Safe to call once; the context manager will not."""
        if self._finished:
            raise TrainerError("this episode is already finished")
        if self._ended is None:
            if not self._terminal_listed:
                self._listing()
            if self._terminal_tool is None:
                raise TrainerError(
                    "this environment advertises no terminal tool to end an episode"
                )
            terminal_args = self._terminal_arguments(answer, self._terminal_arg)
        else:
            if answer is not None and self._terminal_arg is None:
                raise TrainerError(
                    "this environment's terminal tool accepts no answer argument; call finish() without answer"
                )
            terminal_args = {}
        self._finished = True
        unreleased: str | None = None
        try:
            if self._ended is not None:
                # Already graded on the action that ended it; asking again would be refused.
                payload = None
            else:
                action_id = uuid.uuid4().hex
                try:
                    payload = self._run(self._terminal_tool, terminal_args, action_id)
                except (TrainerError, requests.RequestException) as exc:
                    if not retry_terminal(exc):
                        raise
                    # Same id: the service replays the call if it already ran, never runs it twice.
                    payload = self._run(
                        self._terminal_tool, terminal_args, action_id, reconnecting=True
                    )
        finally:
            try:
                status, body = self._transport.request(
                    "POST", f"{self._base}/delete", headers=self._headers
                )
                self._raise_for(status, body)
            except (TrainerError, requests.RequestException) as exc:
                # The grade is already in hand: failing to release the episode must not lose it.
                unreleased = str(exc)
        return self._finish_result(payload, self._ended, unreleased)

    @staticmethod
    def _episode_result(payload: Mapping[str, Any]) -> EpisodeResult:
        """A finished action's reward and what it means, from its `RunToolOutput`."""
        output = payload.get("output") or {}
        grading = (output.get("metadata") or {}).get(GRADING_FIELD) or {}
        graded = bool(grading.get("graded"))
        reward = output.get("reward")
        block = grading.get("weighted_reward")
        block = block if isinstance(block, Mapping) else None
        value = block.get("value") if block else None
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        return EpisodeResult(
            # Guard rather than trust: a null reward with graded=True would otherwise read as a
            # usable label, which is the one mistake this type exists to prevent.
            reward=float(reward) if graded and reward is not None else None,
            graded=graded,
            status=str(grading.get("status") or "unknown"),
            grading_code=grading.get("code"),
            grading_detail=grading.get("detail"),
            reward_definition=grading.get("reward_definition"),
            provenance=grading.get("provenance"),
            sub_goals=(grading.get("observations") or {}).get("sub_goals"),
            weighted_reward=float(value) if graded and numeric else None,
            weighted_reward_definition=block.get("definition") if block else None,
            weighted_reward_reason=block.get("reason") if block else None,
            weighted_reward_detail=block,
            ended=grading.get("ended"),
        )

    def _close_quietly(self) -> None:
        """Release the world on the way out of a block that never finished, without masking an error.

        Nobody reads a reward here, so it only releases: grading an abandoned trial would spend
        a judge call on a label no one will use.
        """
        if self._finished:
            return
        self._finished = True
        try:
            self._transport.request(
                "POST", f"{self._base}/delete", headers=self._headers
            )
        except Exception:  # noqa: BLE001 - the original failure matters more than this one
            pass

    @staticmethod
    def _raise_for(status: int, body: Any) -> None:
        if status < 400:
            return
        # Platform answers {error, message}; the sandbox's own routes answer {detail}.
        fields = body if isinstance(body, Mapping) else {}
        if isinstance(fields.get("detail"), Mapping):
            # A sandbox refusal with a code of its own, e.g. an unknown tool format.
            fields = fields["detail"]
        code = fields.get("error")
        said = (
            fields.get("message")
            or fields.get("detail")
            or (body if not fields else None)
        )
        named = f"{code}: {said}" if code else said
        retryable = bool(fields.get("retryable", False))
        if status == 410:
            if code == "sandbox_isolation_unavailable":
                raise TrainerError(
                    f"the platform could not start an isolated sandbox, so this run stops: {said}",
                    code=code,
                    status=status,
                )
            raise TrainerError(
                f"this episode was already closed ({named})",
                code=code,
                status=status,
                retryable=retryable,
            )
        raise TrainerError(
            f"the service refused with {status}: {named}",
            code=code,
            status=status,
            retryable=retryable,
        )


# --- opening an episode ----------------------------------------------------------------


def _headers(api_key: str | None, secret_key: str | None) -> dict[str, str]:
    key = api_key or get_api_key(required=True)
    secret = secret_key or get_secret_key()
    # The config fills a missing secret with the API key, which the front door would refuse.
    if not secret or secret == key:
        raise TrainerError(
            "the RL front door needs your secret key as well as your API key: set FI_SECRET_KEY "
            "or pass secret_key="
        )
    return {
        "Content-Type": "application/json",
        "X-Api-Key": str(key),
        "X-Secret-Key": secret,
    }


def _root(base_url: str | None) -> str:
    """Where the front door is. A `base_url` you pass is used as given, so a local sandbox works;
    otherwise it is the configured platform address plus the RL prefix."""
    if base_url:
        return base_url.rstrip("/")
    return (current_config().api_url or "").rstrip("/") + RL_PATH


def _raise_if_split_too_large(
    status: int, body: Any, environment: str, split: str
) -> None:
    if status != 400:
        return
    code = _extract_error_code(body)
    detail_text = str(_error_fields(body).get("detail") or _error_fields(body).get("message") or "")
    if code == "split_too_large" or "split_too_large" in detail_text:
        raise TrainerError(
            f"split {split!r} of {environment!r} is too large to list all task handles; "
            "use task_groups() and open episodes by split+index instead",
            code="split_too_large",
            status=400,
        )


def _parse_task_groups(body: Any) -> list[TaskGroup]:
    raw_groups = (body or {}).get("groups") if isinstance(body, Mapping) else None
    groups: list[TaskGroup] = []
    for entry in raw_groups or ():
        if not isinstance(entry, Mapping):
            continue
        labels_raw = entry.get("labels")
        labels = (
            {str(k): str(v) for k, v in labels_raw.items()}
            if isinstance(labels_raw, Mapping)
            else {}
        )
        groups.append(
            TaskGroup(
                key=str(entry.get("key") or ""),
                labels=labels,
                start=int(entry.get("start") or 0),
                count=int(entry.get("count") or 0),
            )
        )
    return groups


def tasks(
    environment: str,
    *,
    split: str = "train",
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> list[str]:
    """The task handles in one split. Handles are opaque: the task resolves on our side."""
    base = _root(base_url)
    headers = _headers(api_key, secret_key)
    client = _Patient(transport or RequestsTransport())
    status, body = client.request(
        "POST",
        f"{base}/{environment}/tasks",
        headers=headers,
        json_body={"split": split},
    )
    _raise_if_split_too_large(status, body, environment, split)
    Episode._raise_for(status, body)
    return list((body or {}).get("tasks") or [])


def task_groups(
    environment: str,
    *,
    split: str = "train",
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> list[TaskGroup]:
    """The contiguous task groups in one split, for lazy index-based addressing over large corpora."""
    base = _root(base_url)
    headers = _headers(api_key, secret_key)
    client = _Patient(transport or RequestsTransport())
    status, body = client.request(
        "POST",
        f"{base}/{environment}/task_groups",
        headers=headers,
        json_body={"split": split},
    )
    Episode._raise_for(status, body)
    return _parse_task_groups(body)


def num_tasks(
    environment: str,
    *,
    split: str = "train",
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> int:
    """Total number of tasks in one split without downloading handle lists."""
    base = _root(base_url)
    headers = _headers(api_key, secret_key)
    client = _Patient(transport or RequestsTransport())
    status, body = client.request(
        "POST",
        f"{base}/{environment}/num_tasks",
        headers=headers,
        json_body={"split": split},
    )
    Episode._raise_for(status, body)
    return int((body or {}).get("num_tasks") or 0)


_MAX_LABEL_CHARS = 128


def _validate_label_str(name: str, value: str) -> str:
    """Validate and strip a training_run or checkpoint label (1..128 printable ASCII chars, non-empty)."""
    if not isinstance(value, str):
        raise ValueError(
            f"{name} must be a non-empty printable ASCII string of at most {_MAX_LABEL_CHARS} characters"
        )
    stripped = value.strip()
    if (
        not stripped
        or len(stripped) > _MAX_LABEL_CHARS
        or any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in stripped)
    ):
        raise ValueError(
            f"{name} must be a non-empty printable ASCII string of at most {_MAX_LABEL_CHARS} characters"
        )
    return stripped


def _validate_round(value: int) -> int:
    """Validate a training round (non-negative integer, rejecting bool)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("round must be a non-negative integer")
    return value


def _weighted_reward_id(weighted_reward: str | None) -> str | None:
    if weighted_reward is None:
        return None
    if not isinstance(weighted_reward, str) or not weighted_reward.strip():
        raise ValueError(
            "weighted_reward is a reward definition id, such as fi.alk.trainer.WEIGHTED_REWARD_V1"
        )
    return weighted_reward.strip()


def _label_headers(
    training_run: str | None = None,
    round: int | None = None,  # noqa: A002
    checkpoint: str | None = None,
) -> dict[str, str]:
    """Validate optional attempt labels and return their HTTP headers."""
    out: dict[str, str] = {}
    if training_run is not None:
        out["X-FI-Training-Run"] = _validate_label_str("training_run", training_run)
    if round is not None:
        out["X-FI-Round"] = str(_validate_round(round))
    if checkpoint is not None:
        out["X-FI-Checkpoint"] = _validate_label_str("checkpoint", checkpoint)
    return out


def _label_fields(
    training_run: str | None = None,
    round: int | None = None,  # noqa: A002
    checkpoint: str | None = None,
) -> dict[str, Any]:
    """Validate optional attempt labels and return their JSON body fields."""
    out: dict[str, Any] = {}
    if training_run is not None:
        out["training_run"] = _validate_label_str("training_run", training_run)
    if round is not None:
        out["round"] = _validate_round(round)
    if checkpoint is not None:
        out["checkpoint"] = _validate_label_str("checkpoint", checkpoint)
    return out


@contextmanager
def episode(
    environment: str,
    *,
    split: str = "train",
    index: int | None = None,
    task: str | None = None,
    training_run: str | None = None,
    round: int | None = None,  # noqa: A002
    checkpoint: str | None = None,
    weighted_reward: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
    create_timeout: float = _DEFAULT_CREATE_TIMEOUT,
    keepalive_seconds: float | None = DEFAULT_KEEPALIVE_SECONDS,
) -> Iterator[Episode]:
    """Open one episode on a task, and close it however the block ends.

    Give either ``index`` within ``split``, or an opaque ``task`` handle from ``tasks()``.
    Closing is not optional: an open episode holds a world on our side, so the exit path runs
    even when the block raises.

    ``keepalive_seconds`` (default 240) pings the session after that long with no call, from a thread of its own, so a
    model that thinks for a long time does not lose its world to the 15-minute idle limit. ``None`` turns it off. No
    ping extends the 4-hour cap a session has from its creation; past it a call raises ``TrainerError`` with the code
    the service gives.

    Needs ``FI_API_KEY`` and ``FI_SECRET_KEY`` (or ``api_key=`` and ``secret_key=``). With no
    ``base_url`` it talks to the configured Future AGI address; pass one only to point at your
    own sandbox. A sandbox that is still booting is waited for, up to 16 minutes. Opening a world runs at most two of the
    sandbox's lane jobs, each cut off at its lane timeout (300s by default): the job ahead of it, or the one failed lane
    it re-provisions, then its own reset. So ``create_timeout`` (default 660s) is how long ``/create`` is waited for; keep
    it above twice the sandbox's ``ALK_RL_LANE_TIMEOUT_SECONDS`` plus a margin.
    A create that fails or times out closes its session.

    ``weighted_reward=fi.alk.trainer.WEIGHTED_REWARD_V1`` asks for the optional weighted reward: a number from 0.0 to
    1.0 on ``result.weighted_reward`` (for an environment graded by one continuous score, that score mapped so a pass
    is 0.5 or more) that gives partial credit for a failed train-split episode. ``result.reward`` stays the official
    1.0 or 0.0. For training only.
    """
    if (index is None) == (task is None):
        raise TrainerError("give exactly one of index= or task=")
    if keepalive_seconds is not None and keepalive_seconds <= 0:
        raise ValueError("keepalive_seconds must be positive or None")
    weighted = _weighted_reward_id(weighted_reward)

    base = _root(base_url)
    # A session plays one environment, named when it opens: ORS leaves that to the deployment.
    headers = {
        **_headers(api_key, secret_key),
        "X-Deployment": environment,
        **_label_headers(training_run, round, checkpoint),
        **({WEIGHTED_REWARD_HEADER: weighted} if weighted else {}),
    }
    # A transport made here is closed here, however the episode ends; one passed in belongs to the caller.
    owned = (
        RequestsTransport(create_timeout=create_timeout) if transport is None else None
    )
    try:
        with _open_episode(
            environment,
            transport or owned,  # type: ignore[arg-type]
            base=base,
            headers=headers,
            split=split,
            index=index,
            task=task,
            weighted_reward=weighted,
            keepalive_seconds=keepalive_seconds,
            own_pings=transport is None,
        ) as open_episode:
            yield open_episode
    finally:
        if owned is not None:
            owned.close()


@contextmanager
def _open_episode(
    environment: str,
    transport: Transport,
    *,
    base: str,
    headers: Mapping[str, str],
    split: str,
    index: int | None,
    task: str | None,
    weighted_reward: str | None = None,
    keepalive_seconds: float | None,
    own_pings: bool,
) -> Iterator[Episode]:
    tracked = _Tracked(transport)
    client = _Patient(tracked)

    # /create_session is SSE; the session id is the `task_id` event's data.
    session_id = next(
        (
            data.strip()
            for name, data in client.stream(
                "POST", f"{base}/create_session", headers=headers
            )
            if name == "task_id"
        ),
        "",
    )
    if not session_id:
        raise TrainerError("the service did not return a session id")

    opening: dict[str, Any] = {"env_name": environment}
    if task is not None:
        opening["task_spec"] = task
    else:
        opening["split"] = split
        opening["index"] = index
    if weighted_reward:
        opening["weighted_reward"] = weighted_reward
    in_session = {**headers, "X-Session-ID": session_id}
    keepalive: _Keepalive | None = None
    ping_transport: RequestsTransport | None = None
    try:
        status, body = client.request(
            "POST", f"{base}/create", headers=in_session, json_body=opening
        )
        Episode._raise_for(status, body)

        open_episode = Episode(
            base_url=base,
            environment=environment,
            session_id=session_id,
            headers=headers,
            transport=client,
        )
        if keepalive_seconds is not None and keepalive_seconds <= 0:
            raise ValueError("keepalive_seconds must be positive or None")
        # Only once the world is open: before that the "starting" wait covers the boot, and a ping has nothing to reach.
        if keepalive_seconds:
            # Its own transport: a requests.Session is not thread-safe. Fake transports (tests) are used as given.
            ping_transport = (
                RequestsTransport(timeout=30.0)
                if own_pings or isinstance(transport, RequestsTransport)
                else None
            )
            keepalive = _Keepalive(
                url=f"{base}/ping",
                headers=in_session,
                every=keepalive_seconds,
                tracked=tracked,
                transport=ping_transport or transport,
            )
            keepalive.start()
        try:
            yield open_episode
        finally:
            if keepalive is not None:
                keepalive.stop()
            if ping_transport is not None:
                ping_transport.close()
            open_episode._close_quietly()
    finally:
        # The session holds a sandbox until it closes; left open, it idles until it expires.
        try:
            status, _ = client.request(
                "POST", f"{base}/delete_session", headers=in_session
            )
        except Exception as exc:  # noqa: BLE001 - the episode's own outcome matters more
            warnings.warn(f"the session could not be closed: {exc}", stacklevel=2)
        else:
            if status >= 400:
                warnings.warn(
                    f"the session could not be closed: {status}", stacklevel=2
                )


# --- "train my model": we run your agent, your model answers its calls -------------------------


_HARNESS_ALLOWED_KEYS = frozenset(
    {"names", "max_calls", "timeout_seconds", "context_tokens"}
)
_HARNESS_INT_KEYS = frozenset({"max_calls", "timeout_seconds", "context_tokens"})


def _normalize_harness_payload(
    harness: Mapping[str, Any] | Sequence[str] | str,
) -> dict[str, Any]:
    """Validate and normalize a CLI harness spec to match Platform ``RlHarnessSerializer``.

    Platform accepts ONLY ``{names, max_calls, timeout_seconds, context_tokens}``
    with ``extra="forbid"``.
    """
    if isinstance(harness, str):
        names = [part.strip() for part in harness.split(",") if part.strip()]
        if not names:
            raise ValueError("harness names must be a non-empty list of strings")
        return {"names": names}
    if isinstance(harness, Mapping):
        extra = set(harness.keys()) - _HARNESS_ALLOWED_KEYS
        if extra:
            raise ValueError(
                f"unknown harness key(s) {sorted(extra)}; "
                f"allowed keys are {sorted(_HARNESS_ALLOWED_KEYS)}"
            )
        raw_names = harness.get("names")
        if (
            not isinstance(raw_names, (list, tuple))
            or not raw_names
            or any(not isinstance(n, str) or not n.strip() for n in raw_names)
        ):
            raise ValueError("harness['names'] must be a non-empty list of harness names")
        out: dict[str, Any] = {"names": [n.strip() for n in raw_names]}
        for key in ("max_calls", "timeout_seconds", "context_tokens"):
            if key in harness and harness[key] is not None:
                val = harness[key]
                if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                    raise ValueError(f"harness[{key!r}] must be a positive integer")
                out[key] = val
        return out
    if isinstance(harness, Sequence):
        return _normalize_legacy_harnesses(harness)
    raise ValueError("harness must be a mapping matching {names, max_calls, timeout_seconds, context_tokens}")


def _normalize_legacy_harnesses(
    harnesses: Sequence[str | Mapping[str, Any]],
) -> dict[str, Any]:
    """Convert a legacy list of harness names/mappings into a single Platform ``harness`` dict."""
    if not harnesses:
        raise ValueError("harnesses must be non-empty")
    names: list[str] = []
    options: dict[str, int] = {}
    for item in harnesses:
        if isinstance(item, str):
            for part in item.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in names:
                    names.append(cleaned)
        elif isinstance(item, Mapping):
            allowed_legacy = _HARNESS_ALLOWED_KEYS | {"name"}
            extra = set(item.keys()) - allowed_legacy
            if extra:
                raise ValueError(
                    f"unknown harness key(s) {sorted(extra)}; "
                    f"allowed keys are {sorted(_HARNESS_ALLOWED_KEYS)}"
                )
            if "names" in item:
                raw_names = item["names"]
                if not isinstance(raw_names, (list, tuple)) or not raw_names:
                    raise ValueError("harness['names'] must be a non-empty list of strings")
                for n in raw_names:
                    if not isinstance(n, str) or not n.strip():
                        raise ValueError("harness['names'] entries must be non-empty strings")
                    if n.strip() not in names:
                        names.append(n.strip())
            elif "name" in item:
                raw_name = item["name"]
                if not isinstance(raw_name, str) or not raw_name.strip():
                    raise ValueError("harness['name'] must be a non-empty string")
                if raw_name.strip() not in names:
                    names.append(raw_name.strip())
            else:
                raise ValueError("harness mapping must include 'names'")
            for key in _HARNESS_INT_KEYS:
                if key in item and item[key] is not None:
                    val = item[key]
                    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                        raise ValueError(f"harness[{key!r}] must be a positive integer")
                    options[key] = val
        else:
            raise ValueError("harnesses entries must be strings or mappings")
    if not names:
        raise ValueError("harnesses must specify at least one harness name")
    return _normalize_harness_payload({"names": names, **options})


def start_run(
    environment: str,
    *,
    policy_base_url: str,
    policy_api_key: str,
    policy_url_mode: str | None = None,
    policy_model: str | None = None,
    tasks: list[str] | None = None,
    trials: int = 1,
    parallelism: int | None = None,
    harness: Mapping[str, Any] | None = None,
    release_digest: str | None = None,
    training_run: str | None = None,
    round: int | None = None,  # noqa: A002
    checkpoint: str | None = None,
    idempotency_key: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Start a train-split run of the environment's own agent, whose model calls go to your
    OpenAI-compatible endpoint. Returns the run (``run_id``, ``state``, ``episodes``). The model
    key is sent once and never returned. Pass ``idempotency_key`` to make a retry safe.

    ``policy_model`` names the model your endpoint serves, ``parallelism`` (1 to 8) is how many
    episodes run at once. ``release_digest`` pins the version you trained on: give the environment's or the
    suite's ``digest`` from ``check_key(environment)["environment"]["release"]``, and the run is refused with
    ``lock_mismatch`` if the environment is no longer on it."""
    base = _root(base_url)
    headers = _headers(api_key, secret_key)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    policy: dict[str, Any] = {
        "base_url": policy_base_url,
        "api_key": policy_api_key,
    }
    if policy_url_mode is not None:
        policy["url_mode"] = policy_url_mode
    if policy_model is not None:
        policy["model"] = policy_model
    body: dict[str, Any] = {
        "env_name": environment,
        "trials": trials,
        "policy": policy,
        **_label_fields(training_run, round, checkpoint),
    }
    if tasks is not None:
        body["task_specs"] = list(tasks)
    if parallelism is not None:
        body["parallelism"] = parallelism
    if harness is not None:
        body["harness"] = _normalize_harness_payload(harness)
    if release_digest is not None:
        body["release_digest"] = release_digest
    client = _Patient(transport or RequestsTransport())
    status, answer = client.request(
        "POST", f"{base}/runs", headers=headers, json_body=body
    )
    Episode._raise_for(status, answer)
    return dict(answer or {})


def finish_training_run(
    environment: str,
    training_run: str,
    *,
    checkpoint: str | None = None,
    policy_base_url: str | None = None,
    policy_api_key: str | None = None,
    policy_model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Mark a labelled training run finished, optionally starting a held-out evaluation on ``checkpoint``."""
    training_run = _validate_label_str("training_run", training_run)
    if checkpoint is not None:
        checkpoint = _validate_label_str("checkpoint", checkpoint)
    policy_parts = (policy_base_url, policy_api_key, policy_model)
    if any(p is not None for p in policy_parts) and not all(
        isinstance(p, str) and p.strip() for p in policy_parts
    ):
        raise ValueError(
            "give all three of policy_base_url, policy_api_key, and policy_model, or none"
        )
    body: dict[str, Any] = {
        "env_name": environment,
        "training_run": training_run,
    }
    if checkpoint is not None:
        body["checkpoint"] = checkpoint
    if all(p is not None for p in policy_parts):
        body["policy"] = {
            "base_url": policy_base_url,
            "api_key": policy_api_key,
            "model": policy_model,
        }
    base = _root(base_url)
    client = _Patient(transport or RequestsTransport())
    status, answer = client.request(
        "POST", f"{base}/training_runs/finish", headers=_headers(api_key, secret_key), json_body=body
    )
    Episode._raise_for(status, answer)
    return dict(answer or {})


def run_episodes(
    run_id: str,
    *,
    finished: bool | None = None,
    include_tool_calls: bool = False,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """A run and its episodes so far: each with its task, ``reward`` (1, 0 or None) and grading.

    ``finished=True`` (or ``False``) keeps only the episodes that have (or have not) ended, and
    ``include_tool_calls=True`` adds each transcript line's tool calls and tool outputs."""
    base = _root(base_url)
    client = _Patient(transport or RequestsTransport())
    headers = _headers(api_key, secret_key)
    limit = 500
    offset = 0
    filters = ""
    if finished is not None:
        filters += f"&finished={'true' if finished else 'false'}"
    if include_tool_calls:
        filters += "&include_tool_calls=true"
    combined: dict[str, Any] | None = None
    all_episodes: list[Any] = []
    while True:
        status, answer = client.request(
            "GET",
            f"{base}/runs/{run_id}/episodes?limit={limit}&offset={offset}{filters}",
            headers=headers,
        )
        Episode._raise_for(status, answer)
        page = dict(answer or {})
        if combined is None:
            combined = dict(page)
        page_episodes = list(page.get("episodes") or [])
        all_episodes.extend(page_episodes)
        if not page.get("has_more"):
            break
        next_offset = page.get("next_offset")
        if next_offset is not None and int(next_offset) > offset:
            offset = int(next_offset)
        elif page_episodes:
            offset += len(page_episodes)
        else:
            break
    if combined is None:
        return {}
    combined["episodes"] = all_episodes
    if "has_more" in combined:
        combined["has_more"] = False
    if "next_offset" in combined:
        combined["next_offset"] = None
    return combined


def session_record(
    session_id: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """One finished or running session's record: task, split, release, reward version, status,
    reward and moves. Readable after the session closed."""
    base = _root(base_url)
    client = _Patient(transport or RequestsTransport())
    status, answer = client.request(
        "GET", f"{base}/sessions/{session_id}", headers=_headers(api_key, secret_key)
    )
    Episode._raise_for(status, answer)
    return dict(answer or {})


# --- the calls around a training loop: what the key reaches, what ran, stopping it ------------

# A hosted run stops changing once it reaches one of these.
RUN_TERMINAL_STATES = frozenset({"completed", "failed", "canceled"})

# Older or hand-written answers spell an end state differently; each is read as one of the three above.
_STATE_ALIASES = {"complete": "completed", "cancelled": "canceled", "stopped": "failed", "error": "failed"}


def _end_state(answer: Mapping[str, Any]) -> Any:
    """The answer's state, read from ``state`` or ``status`` in any case; ``done: true`` counts as completed."""
    raw = answer.get("state") or answer.get("status")
    if isinstance(raw, str):
        state = raw.strip().lower()
        return _STATE_ALIASES.get(state, state)
    return "completed" if answer.get("done") is True else raw


def _check_wait_interval(poll_interval: Any, sleep_fn: Callable[[float], None] | None) -> None:
    # With the real sleep, 0 would ask the service without pause; a caller's own sleep_fn may use 0.
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)) or poll_interval < 0:
        raise ValueError("poll_interval must be a number of seconds, zero or more")
    if poll_interval == 0 and sleep_fn is None:
        raise ValueError("poll_interval must be above zero: a wait of 0 seconds asks the service without pause")


def _ask(
    method: str,
    path: str,
    *,
    json_body: Any = None,
    extra_headers: Mapping[str, str] | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> Any:
    """One plain front-door call, waited out while the service is starting or full."""
    client = _Patient(transport or RequestsTransport())
    headers = {**_headers(api_key, secret_key), **(extra_headers or {})}
    status, answer = client.request(
        method, f"{_root(base_url)}{path}", headers=headers, json_body=json_body
    )
    Episode._raise_for(status, answer)
    return answer


def _env_query(environment: str | None) -> str:
    return f"?env_name={quote(environment, safe='')}" if environment else ""


def check_key(
    environment: str | None = None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """What this key can train on, without opening a session or spending anything.

    Returns ``ok`` and ``environments`` (every name the key reaches). With ``environment`` it also
    returns that environment's ``train_tasks`` count, its ``lock``, its ``release`` and its
    ``reward_version`` under ``environment``. A key that cannot train raises ``TrainerError``."""
    answer = _ask(
        "GET",
        f"/check_key{_env_query(environment)}",
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return dict(answer or {})


def environments(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> list[str]:
    """The names of every environment this key may train on."""
    answer = _ask(
        "GET",
        "/list_environments",
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return [str(name) for name in (answer if isinstance(answer, list) else [])]


def sessions(
    environment: str | None = None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> list[dict[str, Any]]:
    """Your latest sessions (one per episode you drove), newest first, without their moves.

    Each carries its task, status, ``reward``, grading and labels; ``session_record`` adds the moves."""
    answer = _ask(
        "GET",
        f"/sessions{_env_query(environment)}",
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return [dict(row) for row in (answer or {}).get("sessions") or []]


def runs(
    environment: str | None = None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> list[dict[str, Any]]:
    """The hosted runs ``start_run`` started, each with its ``run_id``, ``state`` and labels."""
    answer = _ask(
        "GET",
        f"/runs{_env_query(environment)}",
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return [dict(row) for row in (answer or {}).get("runs") or []]


def cancel_run(
    run_id: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Stop a hosted run. Safe to repeat: a run already stopping or ended is returned as it is."""
    answer = _ask(
        "POST",
        f"/runs/{quote(run_id, safe='')}/cancel",
        json_body={},
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return dict(answer or {})


def wait_for_run(
    run_id: str,
    *,
    poll_interval: float = 5.0,
    timeout: float | None = None,
    include_tool_calls: bool = False,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Poll a hosted run until it ends, and return it with all its episodes, as ``run_episodes`` does.

    A run that failed or was cancelled is returned, not raised, because its finished episodes still carry rewards:
    read ``state``, ``cancel_reason`` and ``error``. (``wait_for_evaluation`` raises instead: a failed evaluation
    has no score.) Past ``timeout`` seconds this raises ``TimeoutError`` and leaves the run running; call
    ``cancel_run`` to stop it. There is no route for a run without its episodes, so every poll reads all the
    episode pages: keep ``poll_interval`` at a few seconds for a large run. It must be above zero unless you pass
    your own ``sleep_fn``."""
    _check_wait_interval(poll_interval, sleep_fn)
    owned = RequestsTransport() if transport is None else None
    try:
        return _poll(
            lambda: run_episodes(
                run_id,
                include_tool_calls=include_tool_calls,
                base_url=base_url,
                api_key=api_key,
                secret_key=secret_key,
                transport=transport or owned,
            ),
            lambda state: state in RUN_TERMINAL_STATES,
            what=f"run {run_id}",
            poll_interval=poll_interval,
            timeout=timeout,
            sleep=sleep_fn or time.sleep,
        )
    finally:
        if owned is not None:
            owned.close()


def _poll(
    read: Callable[[], Mapping[str, Any]],
    ended: Callable[[Any], bool],
    *,
    what: str,
    poll_interval: float,
    timeout: float | None,
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """Read until the answer's end state (see ``_end_state``) has ended; past ``timeout`` seconds raise
    ``TimeoutError``. Callers check ``poll_interval`` first with ``_check_wait_interval``."""
    deadline = time.monotonic() + timeout if timeout is not None else None
    while True:
        answer = dict(read() or {})
        state = _end_state(answer)
        if ended(state):
            return answer
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f"{what} still {state!r} after {timeout}s")
        sleep(poll_interval)


def start_evaluation(
    environment: str,
    checkpoint_id: str,
    *,
    mode: str,
    policy_base_url: str,
    policy_api_key: str,
    policy_model: str | None = None,
    trials: int = 1,
    harness: Mapping[str, Any] | None = None,
    harnesses: Sequence[str | Mapping[str, Any]] | None = None,
    agent_prompt: str | None = None,
    training_run: str | None = None,
    idempotency_key: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """Score a checkpoint on the environment's whole held-out test split, blind.

    ``mode`` is ``"policy_only"`` when your model was trained by driving episodes itself (it needs
    ``policy_model``), or ``"hosted_agent"`` when it was trained through ``start_run``. Returns the
    evaluation (``evaluation_id``, ``state``); pass its id to ``wait_for_evaluation``. You get counts
    and a pass rate back, never a test task. Keep the model endpoint up until the state is
    ``completed``. ``training_run`` names the labelled run this checkpoint came from, in either mode,
    so the result shows on that run. A name the environment has no run for is refused
    (``training_run_not_found``), and so is a run the mode does not fit
    (``training_run_kind_mismatch``): ``policy_only`` fits a run of sessions, ``hosted_agent`` a run
    started with ``start_run``."""
    if harness is not None and harnesses is not None:
        raise ValueError("pass either harness or harnesses, not both")
    policy: dict[str, Any] = {"base_url": policy_base_url, "api_key": policy_api_key}
    if policy_model is not None:
        policy["model"] = policy_model
    body: dict[str, Any] = {
        "env_name": environment,
        "checkpoint_id": checkpoint_id,
        "mode": mode,
        "policy": policy,
        "trials": trials,
    }
    if harness is not None:
        body["harness"] = _normalize_harness_payload(harness)
    elif harnesses is not None:
        body["harness"] = _normalize_legacy_harnesses(harnesses)
    if agent_prompt is not None:
        body["agent_prompt"] = agent_prompt
    if training_run is not None:
        body["training_run"] = _validate_label_str("training_run", training_run)
    answer = _ask(
        "POST",
        "/evaluations",
        json_body=body,
        extra_headers={"Idempotency-Key": idempotency_key} if idempotency_key else None,
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return dict(answer or {})


def evaluation(
    evaluation_id: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """One held-out evaluation as it stands now: ``state``, counts, ``pass_rate`` and its 95% range.

    This reads once and never raises on a failed or cancelled evaluation; ``wait_for_evaluation`` polls."""
    answer = _ask(
        "GET",
        f"/evaluations/{quote(evaluation_id, safe='')}",
        base_url=base_url,
        api_key=api_key,
        secret_key=secret_key,
        transport=transport,
    )
    return dict(answer or {})


def wait_for_evaluation(
    evaluation_id: str,
    *,
    poll_interval: float = 5.0,
    timeout: float | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Poll ``evaluation(evaluation_id)`` until the evaluation leaves pending/running, and return it.

    An evaluation that ends in any state but ``completed`` raises ``RuntimeError``: it has no score to read.
    (``wait_for_run`` returns a failed run instead, because its finished episodes still carry rewards.)
    ``poll_interval`` must be above zero unless you pass your own ``sleep_fn``."""
    _check_wait_interval(poll_interval, sleep_fn)
    owned = RequestsTransport() if transport is None else None
    try:
        ev = _poll(
            lambda: evaluation(
                evaluation_id,
                base_url=base_url,
                api_key=api_key,
                secret_key=secret_key,
                transport=transport or owned,
            ),
            lambda state: state not in ("pending", "running"),
            what=f"evaluation {evaluation_id}",
            poll_interval=poll_interval,
            timeout=timeout,
            sleep=sleep_fn or time.sleep,
        )
    finally:
        if owned is not None:
            owned.close()
    if ev.get("state") != "completed":
        raise RuntimeError(
            f"evaluation {evaluation_id} ended in state={ev.get('state')!r}: {ev}"
        )
    unreach = (ev.get("ungraded_by") or {}).get("checkpoint_unreachable", 0)
    if unreach:
        warnings.warn(
            f"evaluation {evaluation_id} recorded checkpoint_unreachable={unreach}; "
            "keep the eval server and tunnel alive until state == 'completed'",
            stacklevel=2,
        )
    return ev


class EvalServerSession:
    """Context manager that keeps an eval server running until all registered evals finish."""

    def __init__(self, stop_server: Callable[[], Any]) -> None:
        self._stop_server = stop_server
        self._waiters: list[Callable[[], Mapping[str, Any]]] = []
        self.results: list[Mapping[str, Any]] = []

    def register(self, waiter: Callable[[], Mapping[str, Any]]) -> None:
        self._waiters.append(waiter)

    def wait_all(self) -> list[Mapping[str, Any]]:
        while self._waiters:
            waiter = self._waiters.pop(0)
            self.results.append(waiter())
        return list(self.results)

    def __enter__(self) -> EvalServerSession:
        return self

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        try:
            if exc_type is None:
                self.wait_all()
        finally:
            self._stop_server()
