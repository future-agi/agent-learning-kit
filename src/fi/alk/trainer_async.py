"""The trainer SDK for an asyncio event loop: many episodes on one loop, no thread each.

The same episodes as ``fi.alk.trainer``, for trainers that roll out concurrently (TRL's async tools, Tinker, veRL's
agent loops). The rules are the sync client's and live there once: how a result is read, what an ungraded trial looks
like, when a write is re-sent under its own id, and what the service's refusals mean. Only the waiting and the I/O are
async here.

    import fi.alk.trainer_async as rl

    async with rl.async_episode("retail@retail_base", split="train", index=0) as episode:
        tools = await episode.tools(format="openai")
        ...
        result = await episode.finish()

Closing survives cancellation. A rollout cancelled mid-call (a trainer step timing out, a run being stopped) still
releases its episode and its session: both calls run in one shielded coroutine from a ``finally`` that catches
``BaseException``, because ``asyncio.CancelledError`` is not an ``Exception``.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
import warnings
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Mapping, Protocol

import httpx

from .trainer import (
    _DEFAULT_CREATE_TIMEOUT,
    _DEFAULT_TIMEOUT,
    _STARTING_PATIENCE,
    _STREAM_READ_TIMEOUT,
    CORPUS_SYSTEM_PROMPT as CORPUS_SYSTEM_PROMPT,
    DEFAULT_KEEPALIVE_SECONDS,
    WEIGHTED_REWARD_HEADER,
    ActionAmbiguous,
    BackendStarting,
    Episode,
    EpisodeResult,
    Observation,
    SseParser,
    TaskGroup,
    ToolResult,
    TrainerError,
    _classify_stream_error,
    _headers,
    _is_transient_http,
    _is_transient_transport,
    _label_headers,
    _note_listing,
    _parse_task_groups,
    _raise_if_split_too_large,
    _refuse_stream,
    _root,
    _starting,
    _waited_too_long,
    _weighted_reward_id,
    retry_terminal,
)

logger = logging.getLogger(__name__)

# Swapped out in tests so they never sleep for real.
_now = time.monotonic
_sleep = asyncio.sleep


class AsyncTransport(Protocol):
    """The HTTP calls the async client makes. Injectable so a trainer can be tested offline."""

    async def request(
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
    ) -> AsyncIterator[tuple[str, str]]:
        """Server-sent events as (event name, raw data). Data is text, not decoded JSON."""
        ...


class HttpxAsyncTransport:
    """The default async transport, on ``httpx`` (a core dependency), with the sync transport's timeouts."""

    def __init__(
        self,
        timeout: float = _DEFAULT_TIMEOUT,
        create_timeout: float = _DEFAULT_CREATE_TIMEOUT,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.timeout = timeout
        self.create_timeout = create_timeout
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient()

    def _timeout_for(self, url: str) -> float:
        return (
            self.create_timeout
            if url.rstrip("/").endswith(("/create", "/create_session"))
            else self.timeout
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        response = await self._client.request(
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

    async def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> AsyncIterator[tuple[str, str]]:
        read = max(self._timeout_for(url), _STREAM_READ_TIMEOUT)
        try:
            async with self._client.stream(
                method,
                url,
                headers={**headers, "Accept": "text/event-stream"},
                json=json_body,
                timeout=httpx.Timeout(read, connect=self.timeout),
            ) as response:
                if (
                    starting := _starting(response.status_code, response.headers)
                ) is not None:
                    raise starting
                if response.status_code >= 400:
                    _refuse_stream(
                        response.status_code,
                        (await response.aread()).decode(errors="replace"),
                    )
                parser = SseParser()
                async for line in response.aiter_lines():
                    if (event := parser.feed(line)) is not None:
                        yield event
                if (event := parser.feed("")) is not None:
                    yield event
        except httpx.HTTPError as exc:
            classified = _classify_stream_error(exc, url)
            if classified is exc:
                raise
            raise classified from exc


class _AsyncPatient:
    """``_Patient`` for an event loop: a "starting" answer or the org's session cap is waited out, not surfaced."""

    def __init__(self, inner: AsyncTransport) -> None:
        self._inner = inner
        self.in_flight = 0
        self.last = _now()

    async def _wait(self, starting: BackendStarting, deadline: float) -> None:
        remaining = deadline - _now()
        if remaining <= 0:
            raise _waited_too_long(starting) from starting
        await _sleep(min(max(starting.retry_after, 1.0), remaining))

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> tuple[int, Any]:
        deadline = _now() + _STARTING_PATIENCE
        self.in_flight += 1
        try:
            while True:
                try:
                    return await self._inner.request(
                        method, url, headers=headers, json_body=json_body
                    )
                except BackendStarting as starting:
                    await self._wait(starting, deadline)
        finally:
            self.in_flight -= 1
            self.last = _now()

    async def stream(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Any = None,
    ) -> AsyncIterator[tuple[str, str]]:
        deadline = _now() + _STARTING_PATIENCE
        self.in_flight += 1
        try:
            while True:
                yielded = False
                try:
                    async for event in self._inner.stream(
                        method, url, headers=headers, json_body=json_body
                    ):
                        yielded = True
                        yield event
                    return
                except BackendStarting as starting:
                    if yielded:  # "starting" only ever answers a call's first byte
                        raise
                    await self._wait(starting, deadline)
        finally:
            self.in_flight -= 1
            self.last = _now()


class AsyncEpisode:
    """One open episode on an event loop. Obtained from ``async_episode()``, which closes it for you."""

    def __init__(
        self,
        *,
        base_url: str,
        environment: str,
        session_id: str,
        headers: Mapping[str, str],
        transport: _AsyncPatient,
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
        self._ended: EpisodeResult | None = None

    @property
    def session_id(self) -> str:
        return self._session_id

    async def terminal_tool(self) -> str | None:
        """The tool that ends the episode and returns its reward, as the environment advertises it."""
        if not self._terminal_listed and self._terminal_tool is None:
            await self._listing()
        return self._terminal_tool

    async def terminal_arg(self) -> str | None:
        """The string argument the terminal tool expects for a final answer, or ``None``."""
        if not self._terminal_listed:
            await self._listing()
        return self._terminal_arg

    async def speech_tool(self) -> str | None:
        """The tool that speaks to the simulated person, as the environment advertises it; ``None`` when it has none."""
        if not self._listed:
            terminal = self._terminal_tool
            terminal_arg = self._terminal_arg
            terminal_listed = self._terminal_listed
            await self._listing("openai")
            self._terminal_tool = terminal or self._terminal_tool
            if terminal_listed:
                self._terminal_arg = terminal_arg
                self._terminal_listed = True
            self._listed = True
        return self._speech_tool

    async def _get_once(self, url: str) -> Any:
        """Idempotent GET with one retry on a transient transport or uncoded 500/502/503/504 error."""
        for attempt in range(2):
            try:
                response = await self._transport.request(
                    "GET", url, headers=self._headers
                )
            except Exception as exc:
                if attempt == 0 and _is_transient_transport(exc):
                    continue
                raise
            status, body = response
            if attempt == 0 and _is_transient_http(status, body):
                continue
            Episode._raise_for(status, body)
            return body
        raise AssertionError("unreachable")

    async def observation(self) -> Observation:
        """The task observation with ordered text and multimodal image/audio parts."""
        return Episode._parse_observation(
            await self._get_once(f"{self._base}/{self._environment}/prompt")
        )

    async def prompt(self) -> str:
        """The task, and anything the simulated person has said so far."""
        obs = await self.observation()
        if obs.media and not self._warned_prompt_media:
            self._warned_prompt_media = True
            warnings.warn(
                "this episode's prompt includes image or audio media that prompt() discards; "
                "call episode.observation() instead",
                UserWarning,
                stacklevel=2,
            )
        return obs.text

    async def tools(self, format: str | None = None) -> list[dict[str, Any]]:  # noqa: A002
        """The tools this task permits; ``format`` as in ``Episode.tools``."""
        listing = await self._listing(format)
        return list(listing.get("tools") or [])

    async def _listing(self, format: str | None = None) -> Mapping[str, Any]:  # noqa: A002
        query = Episode._tools_query(format)
        body = await self._get_once(
            f"{self._base}/{self._environment}/task_tools{query}"
        )
        listing = body if isinstance(body, Mapping) else {}
        _note_listing(self, listing)
        return listing

    async def call(self, tool: str, /, **arguments: Any) -> ToolResult:
        """Run one tool. A refusal is a ``ToolResult`` with ``ok=False``, as in the sync client."""
        return await self._call(tool, arguments)

    async def _call(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        *,
        action_id: str | None = None,
    ) -> ToolResult:
        Episode._validate_call(self._finished, self._ended)
        aid = action_id or uuid.uuid4().hex
        args = dict(arguments)
        self._last_action = (aid, tool, args)
        return self._settle(tool, await self._run(tool, args, aid))

    def _settle(self, tool: str, payload: Mapping[str, Any]) -> ToolResult:
        result = Episode._to_result(tool, payload)
        if result.finished:
            self._ended = Episode._episode_result(payload)
        return result

    async def say(self, message: str, *, tool: str | None = None) -> ToolResult:
        """Speak to the simulated person: through ``tool``, else the ``speech_tool`` once known, else ``"say"``."""
        return await self.call(tool or self._speech_tool or "say", message=message)

    async def reconnect(self) -> ToolResult | None:
        """Re-send the last action under its own id; the service replays it or runs it, once."""
        if self._last_action is None:
            return None
        action_id, tool, arguments = self._last_action
        return self._settle(
            tool, await self._run(tool, arguments, action_id, reconnecting=True)
        )

    async def _run(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        action_id: str,
        *,
        reconnecting: bool = False,
    ) -> dict[str, Any]:
        pieces: list[str] = []
        final: str | None = None
        raised: str | None = None
        async for name, data in self._transport.stream(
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
            if reconnecting:
                raise ActionAmbiguous(raised)
            return await self._run(tool, arguments, action_id, reconnecting=True)
        return Episode._parse_stream_json(final, action_id)

    async def finish(self, answer: str | None = None) -> EpisodeResult:
        """Grade the episode and release it. Safe to call once."""
        if self._finished:
            raise TrainerError("this episode is already finished")
        terminal: str | None = None
        terminal_args: dict[str, Any] = {}
        if self._ended is None:
            if not self._terminal_listed:
                await self._listing()
            terminal = self._terminal_tool
            if terminal is None:
                raise TrainerError(
                    "this environment advertises no terminal tool to end an episode"
                )
            terminal_args = Episode._terminal_arguments(answer, self._terminal_arg)
        elif answer is not None and self._terminal_arg is None:
            raise TrainerError(
                "this environment's terminal tool accepts no answer argument; call finish() without answer"
            )
        self._finished = True
        unreleased: str | None = None
        payload: Mapping[str, Any] | None = None
        try:
            if self._ended is None:
                assert terminal is not None
                action_id = uuid.uuid4().hex
                try:
                    payload = await self._run(terminal, terminal_args, action_id)
                except (TrainerError, httpx.HTTPError) as exc:
                    if not retry_terminal(exc):
                        raise
                    # Same id: the service replays the call if it already ran, never runs it twice.
                    payload = await self._run(
                        terminal, terminal_args, action_id, reconnecting=True
                    )
        finally:
            try:
                status, body = await asyncio.shield(
                    self._transport.request(
                        "POST", f"{self._base}/delete", headers=self._headers
                    )
                )
                Episode._raise_for(status, body)
            except (TrainerError, httpx.HTTPError) as exc:
                unreleased = str(exc)
        return Episode._finish_result(payload, self._ended, unreleased)


async def _release(
    client: _AsyncPatient,
    base: str,
    in_session: Mapping[str, str],
    *,
    episode_open: bool,
    owned: HttpxAsyncTransport | None = None,
    pinger: "asyncio.Task[None] | None" = None,
) -> None:
    """Stop the keepalive, free the episode, then the session's sandbox (``/delete`` frees only the episode, so both are
    always sent), then close the connection pool this episode opened."""
    if pinger is not None:
        pinger.cancel()
        try:
            await pinger
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - its pings already log; the release must still run
            logger.warning("keepalive ended with an error: %s", exc)
    try:
        await _release_session(client, base, in_session, episode_open=episode_open)
    finally:
        if owned is not None:
            await owned.aclose()


async def _release_session(
    client: _AsyncPatient,
    base: str,
    in_session: Mapping[str, str],
    *,
    episode_open: bool,
) -> None:
    if episode_open:
        try:
            await client.request("POST", f"{base}/delete", headers=in_session)
        except Exception as exc:  # noqa: BLE001 - the session must still be closed
            logger.warning(
                "the episode could not be released before closing its session: %s", exc
            )
    try:
        status, _ = await client.request(
            "POST", f"{base}/delete_session", headers=in_session
        )
    except Exception as exc:  # noqa: BLE001 - the episode's own outcome matters more
        warnings.warn(f"the session could not be closed: {exc}", stacklevel=2)
    else:
        if status >= 400:
            warnings.warn(f"the session could not be closed: {status}", stacklevel=2)


async def _keepalive(
    client: _AsyncPatient, url: str, headers: Mapping[str, str], every: float
) -> None:
    """Ping after ``every`` seconds with no call; a call in flight already keeps both deadlines alive."""
    while True:
        quiet = None if client.in_flight else _now() - client.last
        await _sleep(every if quiet is None else max(every - quiet, every / 10))
        if client.in_flight or _now() - client.last < every:
            continue
        try:
            await client.request("POST", url, headers=headers)
        except Exception as exc:  # noqa: BLE001 - the next real call reports an expired session with its code
            logger.warning("keepalive ping failed: %s", exc)


async def async_tasks(
    environment: str,
    *,
    split: str = "train",
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: AsyncTransport | None = None,
) -> list[str]:
    """The task handles in one split, as ``trainer.tasks``."""
    base = _root(base_url)
    owned = HttpxAsyncTransport() if transport is None else None
    client = _AsyncPatient(transport or owned)  # type: ignore[arg-type]
    try:
        status, body = await client.request(
            "POST",
            f"{base}/{environment}/tasks",
            headers=_headers(api_key, secret_key),
            json_body={"split": split},
        )
    finally:
        if owned is not None:
            await owned.aclose()
    _raise_if_split_too_large(status, body, environment, split)
    Episode._raise_for(status, body)
    return list((body or {}).get("tasks") or [])


async def async_task_groups(
    environment: str,
    *,
    split: str = "train",
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: AsyncTransport | None = None,
) -> list[TaskGroup]:
    """The contiguous task groups in one split, as ``trainer.task_groups``."""
    base = _root(base_url)
    owned = HttpxAsyncTransport() if transport is None else None
    client = _AsyncPatient(transport or owned)  # type: ignore[arg-type]
    try:
        status, body = await client.request(
            "POST",
            f"{base}/{environment}/task_groups",
            headers=_headers(api_key, secret_key),
            json_body={"split": split},
        )
    finally:
        if owned is not None:
            await owned.aclose()
    Episode._raise_for(status, body)
    return _parse_task_groups(body)


async def async_num_tasks(
    environment: str,
    *,
    split: str = "train",
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: AsyncTransport | None = None,
) -> int:
    """Total number of tasks in one split without downloading handle lists."""
    base = _root(base_url)
    owned = HttpxAsyncTransport() if transport is None else None
    client = _AsyncPatient(transport or owned)  # type: ignore[arg-type]
    try:
        status, body = await client.request(
            "POST",
            f"{base}/{environment}/num_tasks",
            headers=_headers(api_key, secret_key),
            json_body={"split": split},
        )
    finally:
        if owned is not None:
            await owned.aclose()
    Episode._raise_for(status, body)
    return int((body or {}).get("num_tasks") or 0)


@asynccontextmanager
async def async_episode(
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
    transport: AsyncTransport | None = None,
    create_timeout: float = _DEFAULT_CREATE_TIMEOUT,
    keepalive_seconds: float | None = DEFAULT_KEEPALIVE_SECONDS,
) -> AsyncIterator[AsyncEpisode]:
    """Open one episode on a task and close it however the block ends, cancellation included.

    The arguments are ``trainer.episode``'s. The keepalive is a task on the same loop, not a thread.
    """
    if (index is None) == (task is None):
        raise TrainerError("give exactly one of index= or task=")
    if keepalive_seconds is not None and keepalive_seconds <= 0:
        raise ValueError("keepalive_seconds must be positive or None")
    weighted = _weighted_reward_id(weighted_reward)
    base = _root(base_url)
    headers = {
        **_headers(api_key, secret_key),
        "X-Deployment": environment,
        **_label_headers(training_run, round, checkpoint),
        **({WEIGHTED_REWARD_HEADER: weighted} if weighted else {}),
    }
    # A transport made here is closed here, after the release; one passed in belongs to the caller.
    owned = (
        HttpxAsyncTransport(create_timeout=create_timeout)
        if transport is None
        else None
    )
    client = _AsyncPatient(transport or owned)  # type: ignore[arg-type]

    session_id = ""
    try:
        async for name, data in client.stream(
            "POST", f"{base}/create_session", headers=headers
        ):
            if name == "task_id" and not session_id:
                session_id = data.strip()
        if not session_id:
            raise TrainerError("the service did not return a session id")
    except BaseException:
        if session_id:
            # The session exists even though the stream did not finish (a cancel, a dropped connection): close it,
            # or it holds a sandbox until it idles out.
            in_session = {**headers, "X-Session-ID": session_id}
            await _shielded(
                _release(client, base, in_session, episode_open=False, owned=owned)
            )
        elif owned is not None:
            await asyncio.shield(owned.aclose())
        raise

    opening: dict[str, Any] = {"env_name": environment}
    if task is not None:
        opening["task_spec"] = task
    else:
        opening["split"] = split
        opening["index"] = index
    if weighted:
        opening["weighted_reward"] = weighted
    in_session = {**headers, "X-Session-ID": session_id}
    open_episode: AsyncEpisode | None = None
    pinger: asyncio.Task[None] | None = None
    try:
        status, body = await client.request(
            "POST", f"{base}/create", headers=in_session, json_body=opening
        )
        Episode._raise_for(status, body)
        open_episode = AsyncEpisode(
            base_url=base,
            environment=environment,
            session_id=session_id,
            headers=headers,
            transport=client,
        )
        if keepalive_seconds is not None and keepalive_seconds <= 0:
            raise ValueError("keepalive_seconds must be positive or None")
        if keepalive_seconds:
            pinger = asyncio.ensure_future(
                _keepalive(client, f"{base}/ping", in_session, keepalive_seconds)
            )
        yield open_episode
    finally:
        episode_open = open_episode is not None and not open_episode._finished
        if open_episode is not None:
            open_episode._finished = True
        await _shielded(
            _release(
                client,
                base,
                in_session,
                episode_open=episode_open,
                owned=owned,
                pinger=pinger,
            )
        )


_PENDING_CLOSES: set[asyncio.Task[Any]] = set()


def _on_close_done(task: asyncio.Task[Any]) -> None:
    _PENDING_CLOSES.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.warning("background episode release failed: %s", exc)


async def _shielded(release: Any) -> None:
    """Run a release as one shielded task, so a second cancellation cannot stop it between its calls."""
    closing = asyncio.ensure_future(release)
    try:
        await asyncio.shield(closing)
    except BaseException:
        # Cancelled while closing: the shielded task carries on and finishes the release on its own.
        if not closing.done():
            _PENDING_CLOSES.add(closing)
            closing.add_done_callback(_on_close_done)
        raise
