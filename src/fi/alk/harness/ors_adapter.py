"""The Open Reward Standard, mapped onto an episode.

PR 4's ALK half. `Episode` already drives a world one action at a time; this turns the ORS
wire protocol into those calls, as pure functions over request data. There is no web framework
here on purpose: Platform owns transport, authentication and tenancy, and mounting this on
whatever it already serves should not drag a second framework into the harness. It also means
the protocol can be tested without a server.

The wire is checked against the reference implementation's source (`openreward` 0.1.170:
`environments/server.py`, `reconnect.py`, `types.py` and the client), not only the published
spec. `ORS_CONFORMANCE.md` records the comparison and `tests/harness/test_ors_reference_conformance.py`
keeps it from drifting. Two things here are deliberate extensions of the standard, each marked
where it lives:

* a client-chosen `task_id` on a first `/call` is executed once and replayed (see `call_events`);
* `reward: null` means *ungraded*, explained by `output.metadata.futureagi_grading`.

What the spec gives us, and what it does not:

* **A session is an episode.** `/create_session` only mints an id; `/create` instantiates.
  Creating twice on one id is a 400 and reusing one after `/delete` is refused, so the
  one-episode-per-session shape this adapter enforces is the spec's own.
* **Splits are first class**, typed `train`, `validation` or `test`, which maps directly onto
  what T28 needs.
* **Actions are tool calls and nothing else**, streamed back over SSE.
* **The reward arrives on a terminal tool.** The client ends a rollout by calling the tool named
  in the tool listing's `terminal_tool`; that call freezes and grades the episode and returns
  `finished: true` with the reward. `/delete` only tears down.
* **Reward is an optional number whose null the spec never defines**, so an ungraded trial is
  reported as a null reward plus `futureagi_grading`, our own metadata field (decision 6). A
  generic client sees only null, which is why the meaning has to live in our SDK and our docs.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .episode_driver import (
    Episode,
    EndReason,
    EpisodeClosed,
    PublicObservation,
    PublicTool,
    ToolNotPermitted,
)
from .terminal_verdict import REWARD_DEFINITION, Decision, Status, reward_for

# The spec's own limits, carried here so a caller does not have to rediscover them.
# A session nothing has touched for this long is abandoned: its episode is given back and it is forgotten, so a trainer
# that crashed never keeps a lane for good. `SESSION_IDLE_ENV` overrides it for a sandbox.
SESSION_IDLE_SECONDS = 15 * 60
SESSION_IDLE_ENV = "ALK_RL_SESSION_IDLE_SECONDS"
# How many reaped session ids a store remembers as expired.
EXPIRED_REMEMBERED = 1024
# A completed action's result stays replayable for this long, for a dropped connection.
RESULT_LINGER_SECONDS = 60
# Responses above this are split across `chunk` events before `end`.
CHUNK_BYTES = 4096

# Our extension, named so it is obviously not the standard's.
GRADING_FIELD = "futureagi_grading"

# The terminal tool a client calls to end a rollout. Not in the model-visible `tools` list; it is
# advertised only as `terminal_tool`. `terminal_tool_name` keeps it clear of any published tool.
TERMINAL_TOOL = "end_conversation"
_TERMINAL_DESCRIPTION = (
    "End the episode. Freezes it, grades the trial and returns the reward with finished=true. "
    "The message is not used: grading reads what happened in the world."
)
# The customer ending the conversation ends the episode, either way it ended.
_CUSTOMER_LEFT = frozenset({EndReason.CUSTOMER_DONE, EndReason.CUSTOMER_GAVE_UP})

# A release that cannot grade an episode yet yields no decision; that is an ungraded trial.
_UNGRADED = Decision(
    status=Status.ERRORED,
    failure_code="not_gradable",
    failure_detail="the release returned no decision for this episode",
)


class SplitType(str, Enum):
    """ORS split types. A custom split name defaults to `validation`."""

    TRAIN = "train"
    VALIDATION = "validation"
    TEST = "test"


class OrsError(RuntimeError):
    """A protocol-level refusal, carrying the status the spec assigns it.

    `code` names a refusal a client may branch on (`lanes_busy`); it leads the wire `detail` as `<code>: <detail>`.
    `headers` go on the response (`Retry-After`)."""

    def __init__(self, status: int, detail: str, *, code: str = "", headers: Mapping[str, str] | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code
        self.headers = dict(headers or {})


@dataclass(frozen=True)
class Split:
    name: str
    type: SplitType = SplitType.VALIDATION


@dataclass
class Session:
    """One allocated session and the single episode it may hold.

    Separate from `Episode` because a session exists before an episode does: `/create_session`
    mints the id, and `/create` is what instantiates the world.
    """

    sid: str
    episode: Episode | None = None
    deleted: bool = False
    # Set by the terminal tool. Every later call is `episode_finished`.
    finished: bool = False
    # Completed action results (the `RunToolOutput` JSON), keyed by task_id, for replay.
    results: dict[str, str] = field(default_factory=dict)
    # What takes turns on this session: a create (which leases a world), a terminal grade and every way the session
    # ends. One at a time, so an episode is opened once, never torn down mid-grade, and given back exactly once.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # When a request last touched it (`time.monotonic`), for idle expiry.
    touched: float = field(default_factory=time.monotonic, repr=False)

    def touch(self) -> None:
        self.touched = time.monotonic()

    def idle(self, limit: float) -> bool:
        return time.monotonic() - self.touched > limit

    def close(self) -> None:
        """The session is over: stop the episode and give back what it holds. Idempotent; the caller holds `lock`."""
        if self.deleted:
            return
        if self.episode is not None:
            self.episode.freeze()
            self.episode.release()
        self.deleted = True


class SessionStore:
    """In-memory sessions, for a single process.

    Deliberately not durable. Durable ownership and leases are Platform's (PR 5), and a store that
    looked durable here would invite someone to rely on it across workers. Idle expiry is local, though:
    a session holds a runtime lane, and nobody else in this process would ever give one back for a
    trainer that went away (`reap`).
    """

    def __init__(self, idle_seconds: float | None = None) -> None:
        self._sessions: dict[str, Session] = {}
        # The ids `reap` forgot, newest last, so a late request answers "expired" (410), not "never existed" (404).
        # shortcut: bounded at EXPIRED_REMEMBERED ids, beyond which an expired id reads as unknown.
        self._expired: dict[str, None] = {}
        # Reapers of different sessions run at once (each holds only its own session's lock) and all trim this.
        self._expired_lock = threading.Lock()
        self.idle_seconds = (
            float(os.environ.get(SESSION_IDLE_ENV, SESSION_IDLE_SECONDS)) if idle_seconds is None else idle_seconds
        )

    def create(self) -> Session:
        sid = uuid.uuid4().hex
        self._sessions[sid] = Session(sid=sid)
        return self._sessions[sid]

    def require(self, sid: str | None) -> Session:
        """The session, or the refusal the spec assigns.

        A deleted session is `410 Gone` rather than `404`, so a client can tell "this never
        existed" from "you already finished with it" — the difference between a bug and a
        late retry.
        """
        if not sid:
            raise OrsError(400, "missing X-Session-ID header")
        session = self._sessions.get(sid)
        if session is None and sid in self._expired:
            raise OrsError(410, f"session {sid} expired: nothing touched it for {self.idle_seconds:g}s")
        if session is None:
            raise OrsError(404, f"unknown session {sid}")
        if session.deleted:
            raise OrsError(410, f"session {sid} was deleted; sessions are not reusable")
        if session.idle(self.idle_seconds):
            raise OrsError(410, f"session {sid} expired: nothing touched it for {self.idle_seconds:g}s")
        session.touch()
        return session

    def get(self, sid: str) -> Session | None:
        """The session if it exists at all, deleted or not. No refusal: callers decide."""
        return self._sessions.get(sid)

    def forget(self, sid: str) -> None:
        self._sessions.pop(sid, None)

    def reap(self) -> None:
        """Give back the episode of every session idle past the limit, and forget it. A session a request is in
        the middle of (its lock is taken) is not idle. Called before each create and by the sandbox's sweep."""
        for session in list(self._sessions.values()):
            if not session.idle(self.idle_seconds) or not session.lock.acquire(blocking=False):
                continue
            try:
                if session.idle(self.idle_seconds):
                    session.close()
                    self.forget(session.sid)
                    with self._expired_lock:
                        self._expired[session.sid] = None
                        while len(self._expired) > EXPIRED_REMEMBERED:
                            del self._expired[next(iter(self._expired))]
            finally:
                session.lock.release()


# --- discovery -------------------------------------------------------------------------


def health() -> dict[str, Any]:
    return {"status": "ok"}


def list_environments(names: list[str]) -> list[str]:
    return list(names)


def splits_response(splits: list[Split]) -> list[dict[str, Any]]:
    return [{"name": one.name, "type": one.type.value} for one in splits]


def tasks_response(env_name: str, handles: list[str]) -> dict[str, Any]:
    """Opaque task handles for one split.

    Handles only: the full task, its reference answer and its checks resolve server-side on
    `/create`, so nothing a caller holds can be substituted for them.
    """
    return {"env_name": env_name, "tasks": list(handles)}


def task_range(handles: list[str], start: int | None, stop: int | None) -> list[str]:
    """A slice of a split's handles, with Python slice semantics, as the spec specifies."""
    return handles[start:stop]


def prompt_blocks(observation: PublicObservation) -> list[dict[str, Any]]:
    """The prompt as ORS Blocks. Text only here; the spec also allows base64 images."""
    # An episode with a customer has no prompt of its own: the customer's opening is the first block.
    blocks: list[dict[str, Any]] = [{"type": "text", "text": observation.prompt}] if observation.prompt else []
    blocks.extend({"type": "text", "text": message} for message in observation.messages)
    return blocks


def terminal_tool_name(published: Iterable[str]) -> str:
    """The terminal tool's name, never one a release publishes.

    A collision would let a published tool shadow the end of the episode, or the other way
    round, so the name moves rather than the release's tools.
    """
    taken = set(published)
    name = TERMINAL_TOOL
    while name in taken:
        name += "_"
    return name


def tools_response(tools: Sequence[PublicTool]) -> dict[str, Any]:
    """`ListToolsOutput`: the published tools and the terminal tool.

    Each tool is exactly `{name, description, input_schema}`, because the reference client
    builds a `ToolSpec` from it and rejects anything else. The schema is the one the hosted chat
    lane gives its agent for the same tool (typed arguments, `required`), so a trainer's model
    reads what a hosted agent reads. The terminal tool takes no argument (`arg` null), which the
    standard defines as "grades from environment state, not from the message".
    """
    return {
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": dict(tool.input_schema),
            }
            for tool in tools
        ],
        "terminal_tool": {
            "name": terminal_tool_name(tool.name for tool in tools),
            "arg": None,
            "description": _TERMINAL_DESCRIPTION,
        },
    }


# --- episode lifecycle -----------------------------------------------------------------


def create_session(store: SessionStore) -> Iterator[str]:
    """`/create_session`, as SSE. Mints an id and nothing else; `/create` builds the world.

    The reference client reads the sid from the `task_id` event's raw data.
    """
    sid = store.create().sid
    yield _event("task_id", sid)
    yield _event("end", "")


def create_episode(session: Session, episode: Episode) -> dict[str, Any]:
    """`/create`. Instantiates the one episode this session may hold.

    A session already holding an episode is a 400, matching the spec's "Session already
    exists". That is what makes one-episode-per-session the standard's shape and not a
    limitation of ours.
    """
    try:
        check_unopened(session)
    except OrsError:
        # Refused after the world was built: nothing will ever play it, so its lane goes back now.
        episode.release()
        raise
    session.episode = episode
    session.touch()
    return {"sid": session.sid}


def check_unopened(session: Session) -> None:
    """The refusal for a second `/create`, or one on a deleted session. Separate so a route can refuse before building
    a world."""
    if session.deleted:
        raise OrsError(410, f"session {session.sid} was deleted; sessions are not reusable")
    if session.episode is not None:
        raise OrsError(400, "Session already exists")


def require_episode(session: Session) -> Episode:
    if session.episode is None:
        raise OrsError(400, f"session {session.sid} has no episode; call /create first")
    return session.episode


def ping(store: SessionStore, sid: str | None) -> dict[str, Any]:
    """`/ping`: the reference client's keepalive, sent every ten seconds for a session's life.

    Only a live session answers; anything else is a 404, which the client counts toward
    declaring the session dead. A ping is activity: it keeps a quiet session from expiring.
    """
    if not sid:
        raise OrsError(400, "missing X-Session-ID header")
    session = store.get(sid)
    if session is None or session.deleted or session.episode is None or session.idle(store.idle_seconds):
        raise OrsError(404, "Active environment not found")
    session.touch()
    return {"status": "ok"}


def delete_episode(store: SessionStore, sid: str | None) -> dict[str, Any]:
    """`/delete`. Tears the episode down. Quietly 200 for a session it does not know.

    The reference client calls this in a `finally`, and again from its dead-session teardown,
    so it must be idempotent; a refusal on a clean shutdown helps no one. It no longer carries
    the reward, which the terminal tool returns. Freezing is a no-op on a finished episode, and
    what the episode holds (a leased lane) is given back here when grading did not. It waits for a
    create or a grade in flight on the session, so it never frees a lane that is still being used.
    """
    if not sid:
        raise OrsError(400, "missing X-Session-ID header")
    session = store.get(sid)
    if session is not None:
        with session.lock:
            session.close()
    return {"sid": sid}


def delete_session(store: SessionStore, sid: str | None) -> dict[str, Any]:
    """`/delete_session`, optional in the spec: ends the session as `/delete` does (the episode's world is given
    back), then forgets the id."""
    if not sid:
        raise OrsError(400, "missing X-Session-ID header")
    session = store.get(sid)
    if session is not None:
        with session.lock:
            session.close()
            store.forget(sid)
    return {"sid": sid}


def grading_status(decision: Decision) -> dict[str, Any]:
    """Our extension: what the reward means, since ORS leaves null undefined.

    `graded` is the field a trainer must branch on. When it is false the reward is null and the
    sample carries no label — never a zero, which would train against behaviour nobody judged.
    """
    status: dict[str, Any] = {
        "graded": decision.graded,
        "status": decision.status.value,
        "code": decision.failure_code,
        "detail": decision.failure_detail,
        # Which rules produced this reward: a trainer must not pool rewards across definitions.
        "reward_definition": REWARD_DEFINITION,
    }
    if decision.provenance is not None:
        status["provenance"] = dict(decision.provenance)
    return status


# --- actions ---------------------------------------------------------------------------


def _event(name: str, data: str) -> str:
    """One SSE event. `data` is raw text, never JSON-encoded.

    The reference client concatenates the data of every `chunk` and the final `end` and parses
    the result, and reads `task_id` data as the bare id, so quoting any of it breaks a client.
    """
    lines = "".join(f"data: {line}\n" for line in data.split("\n"))
    return f"event: {name}\n{lines}\n"


def run_tool_success(
    blocks: list[dict[str, Any]],
    *,
    metadata: Mapping[str, Any] | None = None,
    reward: float | None = None,
    finished: bool = False,
) -> dict[str, Any]:
    """`RunToolSuccess`. All four `output` keys are mandatory: the client subscripts them."""
    return {
        "ok": True,
        "output": {
            "blocks": blocks,
            "metadata": dict(metadata) if metadata is not None else None,
            "reward": reward,
            "finished": finished,
        },
    }


def run_tool_error(error: str, reason: str | None = None) -> dict[str, Any]:
    """`RunToolError`. `reason` is one of not_found, name_collision, input_validation,
    episode_finished, or null for a refusal the vocabulary has no word for."""
    return {"ok": False, "error": error, "reason": reason}


def terminal_output(decision: Decision, blocks: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """The terminal tool's result: the reward, `finished`, and what the reward means.

    `reward` is null for an ungraded trial. A client reading only the standard's fields sees
    that null and nothing more, so `futureagi_grading` in `metadata` is what tells it whether to
    keep the sample.
    """
    return run_tool_success(
        [dict(block) for block in blocks],
        metadata={GRADING_FIELD: grading_status(decision)},
        reward=reward_for(decision),
        finished=True,
    )


def call_events(
    session: Session,
    *,
    name: str,
    arguments: Mapping[str, Any] | None = None,
    task_id: str | None = None,
    grade: Callable[[Episode], Decision | None],
) -> Iterator[str]:
    """`/{env}/call` as an SSE stream.

    The framing is the reference's: `task_id` first, with the bare id as data, then the
    `RunToolOutput` JSON cut into `chunk` events with the last piece sent as `end`; the
    concatenation of every chunk and the `end` is the JSON. A raised action sends `error`.

    `task_id` is how the reference resumes a dropped connection: a known id replays the stored
    result, an unknown id is `error: unknown task_id` and executes nothing.

    **Deliberate extension.** An unknown `task_id` that arrives *with a tool name* is executed
    once under that key and replayed afterwards. ORS would reject it. Ours is stronger: with
    only server-issued ids, a POST whose response is lost before the id arrives cannot be
    retried safely, and PR 5 requires that it can. A stock client never sends an id on a first
    call, so it is unaffected. The id is also the episode's action id, so even a replay that
    outlives the stored result is refused by the door rather than committed twice. A bare id
    with no tool name is a pure reconnect and keeps the reference behaviour.
    """
    action_id = task_id or uuid.uuid4().hex
    stored = session.results.get(action_id)
    if task_id and stored is None and not name:
        yield _event("error", "unknown task_id")
        return
    yield _event("task_id", action_id)

    if stored is None:
        try:
            # One call at a time on a session, and never beside its create or its teardown: a grade reads a lane
            # that a delete must not give away meanwhile.
            with session.lock:
                body = _run_tool(session, action_id, name, arguments or {}, grade)
        except Exception as exc:  # noqa: BLE001 - the spec's `error` event is for a raised action
            yield _event("error", f"{type(exc).__name__}: {exc}")
            return
        finally:
            session.touch()
        stored = session.results[action_id] = json.dumps(body, separators=(",", ":"))
    yield from _emit(stored)


def _run_tool(
    session: Session,
    action_id: str,
    name: str,
    arguments: Mapping[str, Any],
    grade: Callable[[Episode], Decision | None],
) -> dict[str, Any]:
    """One call, as the `RunToolOutput` it answers with."""
    episode = require_episode(session)
    if session.finished or session.deleted:
        return run_tool_error("the episode is finished", "episode_finished")
    published = {tool.name for tool in episode.observe().tools}

    if name == terminal_tool_name(published):
        return _finish(session, episode, grade)

    try:
        receipt = episode.step(action_id=action_id, tool=name, arguments=arguments)
    except EpisodeClosed as exc:
        return run_tool_error(str(exc), "episode_finished")
    except ToolNotPermitted as exc:
        return run_tool_error(str(exc), "input_validation" if name in published else "not_found")

    public = receipt.public
    if not public.ok:
        return run_tool_error(f"{public.error}: {public.refusal}" if public.refusal else public.error or "refused")
    blocks = [{"type": "text", "text": json.dumps(public.output)}]
    if episode.observe().end_reason in _CUSTOMER_LEFT:
        # The customer ended the conversation, so this line is the episode's last: grade now and
        # put the reward on it, as a stock client expects, rather than refusing its next call.
        return _finish(session, episode, grade, blocks)
    return run_tool_success(blocks)


def _finish(
    session: Session,
    episode: Episode,
    grade: Callable[[Episode], Decision | None],
    blocks: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Freeze, grade and mark the session finished; the result carries the reward.

    Freeze before grading so nothing lands between the two, and mark finished only once grading
    returned: a grader that raised leaves the episode gradable through the terminal tool.
    """
    episode.freeze()
    decision = grade(episode) or _UNGRADED
    session.finished = True
    return terminal_output(decision, blocks)


def _emit(encoded: str) -> Iterator[str]:
    """The JSON as `chunk` events and a final `end`.

    A chunk never starts with a space: the reference client left-strips each event's data, so a
    boundary landing before a space would silently delete it and corrupt the reassembled JSON.
    The cut moves past the spaces instead. The JSON is ASCII-escaped, so no cut can split a
    character or put a newline in an event.
    """
    start = 0
    while True:
        stop = start + CHUNK_BYTES
        while stop < len(encoded) and encoded[stop] == " ":
            stop += 1
        if stop >= len(encoded):
            yield _event("end", encoded[start:])
            return
        yield _event("chunk", encoded[start:stop])
        start = stop
