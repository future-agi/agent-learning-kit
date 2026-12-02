"""Train a model against a hosted Future AGI environment.

PR 7. The customer side of the RL endpoints: a trainer asks for a task, drives an episode one
action at a time, and gets a reward that means what a Future AGI simulation verdict means.
We host the world, the simulated people and the grading; your model and your training loop
stay with you, and nothing about them crosses this boundary.

The shape is a context manager, because an episode holds a real world on our side and leaving
one open holds capacity you are paying attention to:

    import fi.alk as alk

    with alk.trainer.episode("retail-returns", split="train", index=0) as episode:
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
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, Protocol

import requests

from .config import current_config, get_api_key, get_secret_key

# Our own field on a terminal result, carrying what the standard cannot express.
GRADING_FIELD = "futureagi_grading"
_DEFAULT_TIMEOUT = 60.0
# A create waits for about two lane jobs, each up to the sandbox's lane timeout (300s by default, longer for a slow-probing
# agent): its own reset, and before it either the job ahead of it or the one failed lane its mend repairs (a create that
# mended does not also wait for the turn). Its timeout is past both, plus a margin, so the SDK never gives up on an episode
# the server is still opening.
_DEFAULT_CREATE_TIMEOUT = 2 * 300.0 + 60.0

# Platform's RL front door. The default address is the configured API URL plus this prefix; a
# `base_url` you pass yourself is the whole root and is used exactly as given.
RL_PATH = "/simulate/api/rl/v1"
# While a session's sandbox boots, the front door answers 503 + `X-Backend-State: starting` and
# a `Retry-After`. We wait that out for up to this long per call, as the reference client does.
_STARTING_PATIENCE = 600.0
_DEFAULT_RETRY_AFTER = 2.0
# Swapped out in tests so they never sleep for real.
_now = time.monotonic
_sleep = time.sleep


class TrainerError(RuntimeError):
    """The service refused, or the episode cannot continue."""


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


def _starting(status: int, headers: Mapping[str, str]) -> BackendStarting | None:
    if status != 503 or headers.get("X-Backend-State", "").lower() != "starting":
        return None
    try:
        return BackendStarting(float(headers.get("Retry-After", "")))
    except ValueError:  # absent, or an HTTP-date we do not parse
        return BackendStarting()


@dataclass(frozen=True)
class ToolResult:
    """One action's outcome, as the participant sees it."""

    tool: str
    ok: bool
    output: Any = None
    error: str | None = None


@dataclass(frozen=True)
class EpisodeResult:
    """The terminal result: what the trial earned, and whether it was judged at all."""

    reward: float | None
    graded: bool
    status: str
    grading_code: str | None = None
    grading_detail: str | None = None

    @property
    def usable(self) -> bool:
        """Whether this trial carries a training label. Prefer this over ``reward is not None``."""
        return self.graded and self.reward is not None


class Transport(Protocol):
    """The HTTP calls this client makes. Injectable so a trainer can be tested offline."""

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None
    ) -> tuple[int, Any]: ...

    def stream(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None
    ) -> Iterator[tuple[str, str]]:
        """Server-sent events as (event name, raw data). Data is text, not decoded JSON."""
        ...


class RequestsTransport:
    """The default transport, matching the rest of the SDK's use of ``requests``."""

    def __init__(self, timeout: float = _DEFAULT_TIMEOUT, create_timeout: float = _DEFAULT_CREATE_TIMEOUT) -> None:
        self.timeout = timeout
        self.create_timeout = create_timeout
        self._session = requests.Session()

    def _timeout_for(self, url: str) -> float:
        """`/create` and `/create_session` open a world on our side, which takes longer than any other call."""
        return self.create_timeout if url.rstrip("/").endswith(("/create", "/create_session")) else self.timeout

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None
    ) -> tuple[int, Any]:
        response = self._session.request(
            method, url, headers=dict(headers), json=json_body, timeout=self._timeout_for(url)
        )
        if (starting := _starting(response.status_code, response.headers)) is not None:
            raise starting
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {"detail": response.text}

    def stream(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None
    ) -> Iterator[tuple[str, str]]:
        """Server-sent events, yielded as (event name, raw data) as they arrive."""
        with self._session.request(
            method,
            url,
            headers={**headers, "Accept": "text/event-stream"},
            json=json_body,
            timeout=self._timeout_for(url),
            stream=True,
        ) as response:
            if (starting := _starting(response.status_code, response.headers)) is not None:
                raise starting
            if response.status_code >= 400:
                # A 5xx may have come after the action landed, so it is ambiguous; a 4xx is not.
                refused = f"the service refused with {response.status_code}: {response.text}"
                raise (ActionAmbiguous if response.status_code >= 500 else TrainerError)(refused)
            name = ""
            data: list[str] = []
            for raw in response.iter_lines(decode_unicode=True):
                line = raw or ""
                if not line:
                    # A blank line ends one event; its data lines are joined with newlines.
                    if name:
                        yield name, "\n".join(data)
                    name, data = "", []
                    continue
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "event":
                    name = value
                elif field == "data":
                    data.append(value)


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
            raise TrainerError(
                f"the session's sandbox was still starting after {_STARTING_PATIENCE:.0f}s"
            ) from starting
        _sleep(min(max(starting.retry_after, 1.0), remaining))

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None
    ) -> tuple[int, Any]:
        deadline = _now() + _STARTING_PATIENCE
        while True:
            try:
                return self._inner.request(method, url, headers=headers, json_body=json_body)
            except BackendStarting as starting:
                self._wait(starting, deadline)

    def stream(
        self, method: str, url: str, *, headers: Mapping[str, str], json_body: Any = None
    ) -> Iterator[tuple[str, str]]:
        deadline = _now() + _STARTING_PATIENCE
        while True:
            yielded = False
            try:
                for event in self._inner.stream(method, url, headers=headers, json_body=json_body):
                    yielded = True
                    yield event
                return
            except BackendStarting as starting:
                if yielded:  # "starting" only ever answers a call's first byte
                    raise
                self._wait(starting, deadline)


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
        # The grade, once a call has ended the episode: the terminal tool, or a `say` that ended the conversation.
        self._ended: EpisodeResult | None = None

    # --- reading the episode -----------------------------------------------------------

    def prompt(self) -> str:
        """The task, and anything the simulated person has said so far."""
        status, body = self._transport.request(
            "GET", f"{self._base}/{self._environment}/prompt", headers=self._headers
        )
        self._raise_for(status, body)
        blocks = body if isinstance(body, list) else []
        return "\n".join(
            str(block.get("text") or "") for block in blocks if block.get("type") == "text"
        )

    def tools(self) -> list[dict[str, Any]]:
        """The tools this task permits, with their argument names."""
        listing = self._listing()
        return list(listing.get("tools") or [])

    def _listing(self) -> Mapping[str, Any]:
        status, body = self._transport.request(
            "GET", f"{self._base}/{self._environment}/task_tools", headers=self._headers
        )
        self._raise_for(status, body)
        listing = body if isinstance(body, Mapping) else {}
        self._terminal_tool = (listing.get("terminal_tool") or {}).get("name")
        return listing

    # --- acting ------------------------------------------------------------------------

    def call(self, tool: str, *, _action_id: str | None = None, **arguments: Any) -> ToolResult:
        """Run one tool and return what it gave back.

        A failed action is a ``ToolResult`` with ``ok=False``, not an exception: a refusal is
        something a model should be able to see and respond to, the same way a person would.
        """
        if self._finished:
            raise TrainerError("this episode is finished; open a new one")
        action_id = _action_id or uuid.uuid4().hex
        self._last_action = (action_id, tool, arguments)
        return self._to_result(tool, self._note_end(self._run(tool, arguments, action_id)))

    def say(self, message: str, *, tool: str = "say") -> ToolResult:
        """Speak to the simulated person. Dialogue is an action, so its order is preserved."""
        return self.call(tool, message=message)

    def reconnect(self) -> ToolResult | None:
        """Re-send the last action under its own id, to recover from a dropped connection.

        Returns ``None`` when nothing has been sent yet. If the first request landed, the
        service replays its result and does not act again; if it never arrived, the service
        runs it now, once. Either way the action happens exactly once. The service keeps a
        completed result only briefly, so this is for an immediate retry, not for history.
        """
        if self._last_action is None:
            return None
        action_id, tool, arguments = self._last_action
        return self._to_result(tool, self._note_end(self._run(tool, arguments, action_id, reconnecting=True)))

    def _note_end(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Keep the grade a call carried: the customer ending the conversation grades the episode on that `say`, and the
        terminal tool is refused after it, so `finish()` returns this."""
        if payload.get("ok") and (payload.get("output") or {}).get("finished"):
            self._ended = _result_of(payload)
        return payload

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
        if final is None:
            raise ActionAmbiguous(f"the stream for action {action_id} ended without a result")
        try:
            return json.loads(final)
        except ValueError as exc:
            raise TrainerError(f"the result could not be read: {exc}") from exc

    @staticmethod
    def _to_result(tool: str, payload: Mapping[str, Any]) -> ToolResult:
        """A `RunToolOutput` as the participant sees it. The tool's own result rides in a text
        block as JSON, so it is decoded back to the value the tool returned."""
        if not payload.get("ok"):
            return ToolResult(tool=tool, ok=False, error=str(payload.get("error") or "refused"))
        blocks = (payload.get("output") or {}).get("blocks") or []
        text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
        try:
            output: Any = json.loads(text) if text else None
        except ValueError:
            output = text
        return ToolResult(tool=tool, ok=True, output=output)

    # --- finishing ---------------------------------------------------------------------

    def finish(self) -> EpisodeResult:
        """Grade the episode and release it. Safe to call once; the context manager will not."""
        if self._finished:
            raise TrainerError("this episode is already finished")
        self._finished = True
        payload: dict[str, Any] | None = None
        try:
            if self._ended is None:  # a `say` that ended the conversation already graded it
                if self._terminal_tool is None:
                    self._listing()
                if self._terminal_tool is None:
                    raise TrainerError("this environment advertises no terminal tool to end an episode")
                payload = self._run(self._terminal_tool, {}, uuid.uuid4().hex)
        finally:
            status, body = self._release()
        self._raise_for(status, body)
        if payload is None:
            assert self._ended is not None
            return self._ended
        if not payload.get("ok"):
            raise TrainerError(f"the terminal tool was refused: {payload.get('error')}")
        return _result_of(payload)

    def _release(self) -> tuple[int, Any]:
        """Tear the episode down (`/delete`, whose answer is returned) and close the session, which is what frees its sandbox
        at once instead of at its idle expiry. The session close never masks anything: a server without it does not matter."""
        try:
            return self._transport.request("POST", f"{self._base}/delete", headers=self._headers)
        finally:
            _delete_session(self._transport, self._base, self._headers)

    def _close_quietly(self) -> None:
        """Release the world on the way out of a block that never finished, without masking an error.

        Nobody reads a reward here, so it only releases: grading an abandoned trial would spend
        a judge call on a label no one will use.
        """
        if self._finished:
            return
        self._finished = True
        try:
            self._release()
        except Exception:  # noqa: BLE001 - the original failure matters more than this one
            pass

    @staticmethod
    def _raise_for(status: int, body: Any) -> None:
        if status >= 400:
            detail = _refusal_text(body)
            if status == 410:
                raise TrainerError(f"this episode was already closed ({detail})")
            raise TrainerError(f"the service refused with {status}: {detail}")


def _refusal_text(body: Any) -> Any:
    """Why the service refused: a sandbox answers `{"detail": ...}`, Platform's front door `{"error": code, "message": ...}`."""
    if not isinstance(body, Mapping):
        return body
    if body.get("detail") is not None:
        return body["detail"]
    message = body.get("message")
    return f"{body['error']}: {message}" if body.get("error") and message else message or body.get("error")


def _result_of(payload: Mapping[str, Any]) -> EpisodeResult:
    """The grade a successful call carried: `reward` and `futureagi_grading` on its output."""
    output = payload.get("output") or {}
    grading = (output.get("metadata") or {}).get(GRADING_FIELD) or {}
    graded = bool(grading.get("graded"))
    reward = output.get("reward")
    return EpisodeResult(
        # Guard rather than trust: a null reward with graded=True would otherwise read as a
        # usable label, which is the one mistake this type exists to prevent.
        reward=float(reward) if graded and reward is not None else None,
        graded=graded,
        status=str(grading.get("status") or "unknown"),
        grading_code=grading.get("code"),
        grading_detail=grading.get("detail"),
    )


def _delete_session(transport: Transport, base: str, headers: Mapping[str, str]) -> None:
    try:
        transport.request("POST", f"{base}/delete_session", headers=headers)
    except Exception:  # noqa: BLE001 - optional in the spec, and never worth masking an outcome
        pass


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
    return {"Content-Type": "application/json", "X-Api-Key": str(key), "X-Secret-Key": secret}


def _root(base_url: str | None) -> str:
    """Where the front door is. A `base_url` you pass is used as given, so a local sandbox works;
    otherwise it is the configured platform address plus the RL prefix."""
    if base_url:
        return base_url.rstrip("/")
    return (current_config().api_url or "").rstrip("/") + RL_PATH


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
    Episode._raise_for(status, body)
    return list((body or {}).get("tasks") or [])


@contextmanager
def episode(
    environment: str,
    *,
    split: str = "train",
    index: int | None = None,
    task: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    secret_key: str | None = None,
    transport: Transport | None = None,
    create_timeout: float = _DEFAULT_CREATE_TIMEOUT,
) -> Iterator[Episode]:
    """Open one episode on a task, and close it however the block ends.

    Give either ``index`` within ``split``, or an opaque ``task`` handle from ``tasks()``.
    Closing is not optional: an open episode holds a world on our side, so the exit path runs
    even when the block raises.

    Needs ``FI_API_KEY`` and ``FI_SECRET_KEY`` (or ``api_key=`` and ``secret_key=``). With no
    ``base_url`` it talks to the configured Future AGI address; pass one only to point at your
    own sandbox. A sandbox that is still booting is waited for, up to ten minutes. Opening a world runs at most two of the
    sandbox's lane jobs, each cut off at its lane timeout (300s by default): the job ahead of it, or the one failed lane
    it re-provisions, then its own reset. So ``create_timeout`` (default 660s) is how long ``/create`` is waited for; keep
    it above twice the sandbox's ``ALK_RL_LANE_TIMEOUT_SECONDS`` plus a margin.
    A create that fails or times out closes its session.
    """
    if (index is None) == (task is None):
        raise TrainerError("give exactly one of index= or task=")

    base = _root(base_url)
    # A session plays one environment, named when it opens: `/create_session` has no path to carry the name, so Platform
    # reads it from `X-Deployment`.
    headers = {**_headers(api_key, secret_key), "X-Deployment": environment}
    client = _Patient(transport or RequestsTransport(create_timeout=create_timeout))

    # /create_session is SSE; the session id is the `task_id` event's data.
    session_id = next(
        (
            data.strip()
            for name, data in client.stream("POST", f"{base}/create_session", headers=headers)
            if name == "task_id"
        ),
        "",
    )
    if not session_id:
        raise TrainerError("the service did not return a session id")

    opening = {"env_name": environment}
    if task is not None:
        opening["task_spec"] = task
    else:
        opening["split"] = split
        opening["index"] = index
    held = {**headers, "X-Session-ID": session_id}
    try:
        status, body = client.request("POST", f"{base}/create", headers=held, json_body=opening)
        Episode._raise_for(status, body)
    except BaseException:
        # A create that timed out here may still be opening an episode on a lane; one refused leaves a session: either way
        # nothing will use this session, so close it instead of leaving the lane and the sandbox to the idle expiry.
        _delete_session(client, base, held)
        raise

    open_episode = Episode(
        base_url=base,
        environment=environment,
        session_id=session_id,
        headers=headers,
        transport=client,
    )
    try:
        yield open_episode
    finally:
        open_episode._close_quietly()
