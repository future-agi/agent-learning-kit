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
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .. import media as _media
from .episode_driver import (
    Episode,
    EndReason,
    EpisodeClosed,
    PublicObservation,
    PublicTool,
    TerminalSpec,
    ToolNotPermitted,
)
from .reward_weighting import (
    COMPUTATION_FAILED,
    DUPLICATE_WRITE,
    GUARD_VIOLATED,
    NOT_SUPPORTED,
    OFF_SCRIPT,
    TRAIN_ONLY,
    UNGRADED,
    no_value,
    scored_reward,
)
from .terminal_verdict import REWARD_DEFINITION, Decision, Status, reward_for

# A session nothing has touched for this long is abandoned: its episode is given back and it is forgotten, so a trainer
# that crashed never keeps a lane for good. `SESSION_IDLE_ENV` overrides it for a sandbox.
SESSION_IDLE_SECONDS = 15 * 60
SESSION_IDLE_ENV = "ALK_RL_SESSION_IDLE_SECONDS"
# How many reaped session ids a store remembers as expired.
EXPIRED_REMEMBERED = 1024
# Responses above this are split across `chunk` events before `end`.
CHUNK_BYTES = 4096

logger = logging.getLogger(__name__)

# Our extension, named so it is obviously not the standard's.
GRADING_FIELD = "futureagi_grading"
# Our extension on the terminal result: what the episode used, for the platform to bill as it bills a
# chat simulation (`text_call`, amount = the simulated people's tokens).
USAGE_FIELD = "futureagi_usage"

# Maximum UTF-8 byte length for an answer submitted via an answer-carrying terminal tool.
MAX_TERMINAL_ANSWER_BYTES = 64 * 1024

# The terminal tool a client calls to end a rollout. Not in the model-visible `tools` list; it is
# advertised only as `terminal_tool`. `terminal_tool_name` keeps it clear of any published tool.
TERMINAL_TOOL = "end_conversation"
_TERMINAL_DESCRIPTION = (
    "End the episode. Freezes it, grades the trial and returns the reward with finished=true. "
    "The message is not used: grading reads what happened in the world."
)
# The customer ending the conversation ends the episode, either way it ended.
# A conversation that ended on a line to the customer: they left, or it ran out of turns.
_CONVERSATION_OVER = frozenset(
    {
        EndReason.CUSTOMER_DONE,
        EndReason.CUSTOMER_GAVE_UP,
        EndReason.STEP_LIMIT,
        EndReason.SIMULATOR_FAILED,
    }
)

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


def is_train_split(split: Any) -> bool:
    """Whether a split name or SplitType refers to the training split."""
    if isinstance(split, SplitType):
        return split is SplitType.TRAIN
    return str(split or "") == SplitType.TRAIN.value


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
    # Weighted reward definition id requested at `/create`, or None for plain sessions.
    weighted_reward: str | None = None
    # Completed action results (the `RunToolOutput` JSON), keyed by task_id, for replay.
    results: dict[str, str] = field(default_factory=dict)
    # What each task_id asked for (tool and arguments), so a reused id that asks for something else is a conflict.
    requests: dict[str, str] = field(default_factory=dict)
    # Snapshot of `/episode_log` captured when the terminal grade lands so `/episode_log` still serves after `/delete`.
    episode_log_snapshot: dict[str, Any] | None = None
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
            self.episode.close()
        self.episode = None
        self.results.clear()
        self.requests.clear()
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


def splits_response(splits: list[Split]) -> list[dict[str, Any]]:
    return [{"name": one.name, "type": one.type.value} for one in splits]


def tasks_response(env_name: str, handles: list[str]) -> dict[str, Any]:
    """Opaque task handles for one split.

    Handles only: the full task, its reference answer and its checks resolve server-side on
    `/create`, so nothing a caller holds can be substituted for them.
    """
    return {"env_name": env_name, "tasks": list(handles)}


def _validated_wire_blocks(blocks: Sequence[Mapping[str, Any] | _media.Media]) -> list[dict[str, Any]]:
    """Normalize and size-check ORS observation blocks before emitting them on the wire."""
    try:
        return _media.validate_wire_blocks(blocks)
    except _media.MediaError as exc:
        raise OrsError(500, str(exc), code="media_limit_exceeded") from exc


def prompt_blocks(observation: PublicObservation) -> list[dict[str, Any]]:
    """The prompt as ORS Blocks (text plus any multimodal image/audio/DOM blocks)."""
    # An episode with a customer has no prompt of its own: the customer's opening is the first block.
    blocks: list[Mapping[str, Any] | _media.Media] = (
        [{"type": "text", "text": observation.prompt}] if observation.prompt else []
    )
    blocks.extend({"type": "text", "text": message} for message in observation.messages)
    blocks.extend(getattr(observation, "blocks", ()))
    return _validated_wire_blocks(blocks)


def terminal_tool_name(published: Iterable[str], *, preferred: str | None = None) -> str:
    """The terminal tool's name, never one a release publishes.

    A collision would let a published tool shadow the end of the episode, or the other way
    round, so the name moves rather than the release's tools.
    """
    taken = set(published)
    name = preferred or TERMINAL_TOOL
    while name in taken:
        name += "_"
    return name


# What an argument's schema keeps: enough for an object argument to keep its own fields and
# which of them are required, and for a list argument to keep its items' shape.
_ARGUMENT_SCHEMA_KEYS = (
    "type",
    "description",
    "enum",
    "items",
    "properties",
    "required",
    "additionalProperties",
)


def _input_schema(tool: PublicTool) -> dict[str, Any]:
    """The tool's arguments as the release declares them: types, descriptions and which are
    required, so a trainer's model can call it right first time. Names only when the release
    declares nothing more."""
    schema = tool.input_schema or {}
    properties = schema.get("properties") or {}
    out: dict[str, Any] = {
        "type": "object",
        "properties": {
            name: {
                k: v
                for k, v in dict(properties.get(name) or {}).items()
                if k in _ARGUMENT_SCHEMA_KEYS
            }
            for name in tool.arguments
        },
    }
    required = [name for name in schema.get("required") or () if name in tool.arguments]
    if required:
        out["required"] = required
    return out


# The shapes a trainer can ask its tools in. `ors` is the standard's own and the default.
TOOL_FORMATS = ("ors", "openai", "anthropic", "mcp")
_NO_ARGUMENTS = {"type": "object", "properties": {}}


class UnknownToolFormat(ValueError):
    """A format we do not produce; the message lists the ones we do."""

    def __init__(self, asked: str) -> None:
        super().__init__(
            f"unknown tool format {asked!r}; supported formats: {', '.join(TOOL_FORMATS)}"
        )


_PROVIDER_NAME = re.compile(r"[^A-Za-z0-9_-]")
_PROVIDER_NAME_MAX = 64


def provider_tool_names(names: Iterable[str]) -> dict[str, str]:
    """Each tool's name as OpenAI and Anthropic accept it (letters, digits, `_` and `-`, at most 64
    characters), mapped to the tool's own name. Deterministic, so the sandbox resolves a provider
    name a model sends back to the tool it stands for.

    One to one: a name the providers already accept is its own provider name, and every other
    name is rewritten into one no tool holds, with a numbered suffix on a clash. So a provider
    name never names a different tool than the one the listing showed under it."""
    unique = sorted(set(names))
    mapping: dict[str, str] = {
        name: name
        for name in unique
        if len(name) <= _PROVIDER_NAME_MAX and not _PROVIDER_NAME.search(name)
    }
    for name in unique:
        if mapping.get(name) == name:
            continue
        base = _PROVIDER_NAME.sub("_", name)[:_PROVIDER_NAME_MAX] or "tool"
        candidate, n = base, 1
        while candidate in mapping:
            n += 1
            suffix = f"_{n}"
            candidate = base[: _PROVIDER_NAME_MAX - len(suffix)] + suffix
        mapping[candidate] = name
    return mapping


def _in_format(
    name: str, description: str, schema: Mapping[str, Any], fmt: str
) -> dict[str, Any]:
    if fmt == "openai":
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": dict(schema),
            },
        }
    if fmt == "mcp":
        return {"name": name, "description": description, "inputSchema": dict(schema)}
    return {"name": name, "description": description, "input_schema": dict(schema)}


_UNSET: Any = object()


def _terminal_input_schema(terminal: TerminalSpec | None) -> dict[str, Any]:
    if terminal is None or not terminal.arg:
        return _NO_ARGUMENTS
    return {
        "type": "object",
        "properties": {
            terminal.arg: {
                "type": "string",
                "description": "Final answer for this task.",
            }
        },
        "required": [terminal.arg],
    }


def tools_response(
    tools: Sequence[PublicTool],
    fmt: str | None = None,
    *,
    speech_tool: str | None = _UNSET,
    terminal: TerminalSpec | None = None,
) -> dict[str, Any]:
    """The tools in the shape the trainer asked for: `ors` (the default), `openai`, `anthropic`
    or `mcp`. An unknown format raises `UnknownToolFormat`, which names the supported ones.

    The provider shapes carry the terminal tool inside `tools` as well, so the list can be
    handed to that provider's API as it is; `terminal_tool` still names it.

    `speech_tool=` is given where an episode is known (`task_tools`): the provider shapes then
    carry `speech_tool`, `{"name": ...}` in the same naming as `tools`, or null with no
    conversation. The `ors` shape stays the standard's own, which the reference client checks
    strictly, so it never carries it.
    """
    fmt = (fmt or "ors").strip().lower()
    if fmt not in TOOL_FORMATS:
        raise UnknownToolFormat(fmt)
    listing = ors_tools_response(tools, terminal=terminal)
    if fmt == "ors":
        return listing
    terminal_dict = listing["terminal_tool"]
    terminal_schema = _terminal_input_schema(terminal)
    if fmt == "mcp":
        shaped = [
            _in_format(tool["name"], tool["description"], tool["input_schema"], fmt)
            for tool in listing["tools"]
        ]
        shaped.append(
            _in_format(terminal_dict["name"], terminal_dict["description"], terminal_schema, fmt)
        )
        return _with_speech(
            {"format": fmt, "tools": shaped, "terminal_tool": terminal_dict},
            speech_tool,
            None,
        )
    # OpenAI and Anthropic accept only [A-Za-z0-9_-]{1,64}; a model calls back with the provider
    # name, which `/call` resolves to the tool's own name.
    provider = {
        real: alias
        for alias, real in provider_tool_names(
            [*(t["name"] for t in listing["tools"]), terminal_dict["name"]]
        ).items()
    }
    shaped = [
        _in_format(
            provider[tool["name"]], tool["description"], tool["input_schema"], fmt
        )
        for tool in listing["tools"]
    ]
    shaped.append(
        _in_format(
            provider[terminal_dict["name"]],
            terminal_dict["description"],
            terminal_schema,
            fmt,
        )
    )
    return _with_speech(
        {
            "format": fmt,
            "tools": shaped,
            "terminal_tool": {**terminal_dict, "name": provider[terminal_dict["name"]]},
        },
        speech_tool,
        provider,
    )


def _with_speech(
    shaped: dict[str, Any], speech_tool: str | None, provider: Mapping[str, str] | None
) -> dict[str, Any]:
    """Add `speech_tool` when the caller knows it, renamed as the shaped `tools` are."""
    if speech_tool is not _UNSET:
        shaped["speech_tool"] = (
            None
            if speech_tool is None
            else {"name": (provider or {}).get(speech_tool, speech_tool)}
        )
    return shaped


def ors_tools_response(
    tools: Sequence[PublicTool],
    *,
    terminal: TerminalSpec | None = None,
) -> dict[str, Any]:
    """`ListToolsOutput`: the published tools and the terminal tool.

    Each tool is exactly `{name, description, input_schema}`, because the reference client
    builds a `ToolSpec` from it and rejects anything else. The schema is the one the hosted chat
    lane gives its agent for the same tool (typed arguments, `required`), so a trainer's model
    reads what a hosted agent reads. When ``terminal`` is None, the terminal tool takes no
    argument (`arg` null), which the standard defines as "grades from environment state, not
    from the message".
    """
    preferred = terminal.name if terminal is not None else None
    arg = terminal.arg if terminal is not None else None
    description = (
        terminal.description
        if terminal is not None and terminal.description
        else _TERMINAL_DESCRIPTION
    )
    return {
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": _input_schema(tool),
            }
            for tool in tools
        ],
        "terminal_tool": {
            "name": terminal_tool_name((tool.name for tool in tools), preferred=preferred),
            "arg": arg,
            "description": description,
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
        episode.close()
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


def _read_episode_log(episode: Episode) -> dict[str, Any]:
    door = getattr(episode, "door", None)
    cached = getattr(door, "episode_log_snapshot", None)
    if isinstance(cached, Mapping):
        return dict(cached)
    log = getattr(door, "log", None)
    if log is None:
        log = getattr(getattr(door, "door", None), "log", None)
    rows = (
        [dict(row) if isinstance(row, Mapping) else row for row in log.rows()]
        if log is not None and hasattr(log, "rows")
        else []
    )
    out: dict[str, Any] = {"rows": rows}
    reasons = getattr(door, "sub_goal_reasons", None)
    if isinstance(reasons, Mapping):
        out["sub_goal_reasons"] = dict(reasons)
    # Track D A-D3: include captured CUA document & artifact digests on `/episode_log`
    # (internal Platform-only endpoint; never exposed on `/trajectory` to trainers).
    captured = getattr(episode, "_captured_artifacts", None)
    if captured is not None:
        files_meta = [
            {
                "role": f.role,
                "path": f.path,
                "media_type": f.media_type,
                "sha256": f.sha256,
                "size": f.size,
            }
            for f in (getattr(captured, "files", None) or ())
        ]
        out["cua_document"] = {
            "document": dict(captured.document) if isinstance(getattr(captured, "document", None), Mapping) else None,
            "files": files_meta,
            "problem": str(getattr(captured, "problem", "") or ""),
        }
    return out


def snapshot_episode_log(episode: Episode) -> dict[str, Any]:
    """Read `/episode_log` safely for terminal-time snapshots, never failing the terminal call."""
    try:
        return _read_episode_log(episode)
    except Exception:
        logger.exception(
            "failed to snapshot episode log for %s",
            getattr(episode, "episode_id", None),
        )
        out: dict[str, Any] = {"rows": []}
        reasons = getattr(getattr(episode, "door", None), "sub_goal_reasons", None)
        if isinstance(reasons, Mapping):
            out["sub_goal_reasons"] = dict(reasons)
        return out


def episode_log(store: SessionStore, sid: str | None) -> dict[str, Any]:
    """`/episode_log`: the episode's action-log rows (and train-only failure reasons), even after `/delete`."""
    if not sid:
        raise OrsError(400, "missing X-Session-ID header")
    session = store.get(sid)
    if session is None or session.idle(store.idle_seconds):
        raise OrsError(404, "Active environment not found")
    if session.episode_log_snapshot is not None:
        return dict(session.episode_log_snapshot)
    if session.deleted or session.episode is None:
        raise OrsError(404, "Active environment not found")
    return _read_episode_log(session.episode)


def delete_episode(store: SessionStore, sid: str | None) -> dict[str, Any]:
    """`/delete`. Tears the episode down. Quietly 200 for a session it does not know.

    The reference client calls this in a `finally`, and again from its dead-session teardown,
    so it must be idempotent; a refusal on a clean shutdown helps no one. It no longer carries
    the reward, which the terminal tool returns. The world is released here when grading did not
    release it: a deleted session keeps only its id, for the 410 a late retry gets. It waits for a
    create or a grade in flight on the session, so it never frees a world that is still being used.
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


_HARD_ZERO_REASONS = frozenset({DUPLICATE_WRITE, OFF_SCRIPT, GUARD_VIOLATED})


def _use_scored_form(decision: Decision) -> bool:
    """Whether a scored decision should be graded with the continuous score form instead of a sub-goal block.

    ``Decision`` carries no duplicate-write or off-script flag, so a future scored grader without a ``_Trial``
    must zero duplicate writes and off-script trials itself before returning a score.
    """
    if decision.score is None:
        return False
    if decision.weighted is None:
        return True
    sub_goals = decision.weighted.get("sub_goals")
    if sub_goals is None or len(sub_goals) > 0:
        return False
    return decision.weighted.get("reason") not in _HARD_ZERO_REASONS


def weighted_block(definition: str | None, decision: Decision) -> dict[str, Any] | None:
    """The weighted reward block for a session that asked for one, else None."""
    if definition is None:
        return None
    if not decision.graded:
        return no_value(UNGRADED)
    try:
        if _use_scored_form(decision):
            # A verifier-scored trial (no sub-goal block, or 0 sub-goals without a hard zero). Train split only.
            if not is_train_split((decision.provenance or {}).get("split")):
                return no_value(TRAIN_ONLY)
            return scored_reward(
                passed=decision.status is Status.PASSED,
                score=decision.score,
                verifier=decision.score_verifier,
                gate=decision.score_gate,
                threshold=decision.score_threshold,
            )
        if decision.weighted is not None:
            return dict(decision.weighted)
        return no_value(NOT_SUPPORTED)
    except Exception:  # noqa: BLE001 - a weighted-reward bug never loses or alters the official decision
        logger.exception("weighted_block computation failed; preserving official decision")
        return no_value(COMPUTATION_FAILED)


def grading_status(
    decision: Decision,
    *,
    weighted: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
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
    world_state: Any = None
    if decision.provenance is not None:
        prov = dict(decision.provenance)
        had_world_state = "world_state" in prov
        world_state = prov.pop("world_state", None)
        if prov or not had_world_state:
            status["provenance"] = prov
    observations: dict[str, Any] = {}
    if decision.sub_goals is not None:
        # Labelled as observations: what each sub-goal came to, never a second reward to add up.
        observations["sub_goals"] = dict(decision.sub_goals)
    if world_state is not None:
        observations["world_state"] = world_state
    if observations:
        status["observations"] = observations
    if weighted is not None:
        status["weighted_reward"] = dict(weighted)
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


# What a refusal means, as a model can act on it. Written from the code alone: the world's own
# reason is for an operator and can quote state the participant must not see, so it is never used.
_REFUSAL_SENTENCES = {
    "world_rule": "the world's rules refused this action, so it did not take effect",
    "request_not_accepted": "the tool would not accept this request, so it did not take effect",
    "not_permitted": "you are not allowed to take this action, so it did not take effect",
    "idempotency_conflict": "this action id was already used for a different action, so nothing ran",
    "door_failed": "the action could not be carried out, so it did not take effect",
    "evidence_incomplete": "the action's effect could not be recorded",
    "faulted": "the tool failed, so the action did not take effect",
}


def refusal_error(tool: str, code: str | None) -> str:
    """A refused or failed action's `error`: its code first, then a plain sentence about it."""
    code = code or "refused"
    sentence = _REFUSAL_SENTENCES.get(code, "the action did not take effect")
    return f"{code}: {tool!r}: {sentence}"


def run_tool_error(error: str, reason: str | None = None) -> dict[str, Any]:
    """`RunToolError`. `reason` is one of not_found, name_collision, input_validation,
    episode_finished, or null for a refusal the vocabulary has no word for."""
    return {"ok": False, "error": error, "reason": reason}


def terminal_output(
    decision: Decision,
    blocks: Sequence[Mapping[str, Any]] = (),
    *,
    ended: str | None = None,
    usage: Mapping[str, Any] | None = None,
    weighted: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The terminal tool's result: the reward, `finished`, and what the reward means.

    `reward` is null for an ungraded trial. A client reading only the standard's fields sees
    that null and nothing more, so `futureagi_grading` in `metadata` is what tells it whether to
    keep the sample. `futureagi_usage` is the episode's usage record, as a chat simulation call
    records it (see `_usage_record`), when there is a customer.
    """
    metadata: dict[str, Any] = {
        # How the episode stopped (completed, step_limit, customer_done, ...), apart from its verdict.
        GRADING_FIELD: {
            **grading_status(decision, weighted=weighted),
            **({"ended": ended} if ended else {}),
        }
    }
    if usage is not None:
        metadata[USAGE_FIELD] = dict(usage)
    return run_tool_success(
        [dict(block) for block in blocks],
        metadata=metadata,
        reward=reward_for(decision),
        finished=True,
    )


class _RecordedUsage:
    """Takes the one record `_record_text_usage` makes, instead of journaling and posting it:
    the RL sandbox has no hosted attempt to post to, so the record rides on the terminal result."""

    def __init__(self) -> None:
        self.record_kwargs: dict[str, Any] | None = None

    def record(self, **kwargs: Any) -> None:
        self.record_kwargs = kwargs


def _usage_record(episode: Episode) -> dict[str, Any] | None:
    """The episode's usage record, made by the chat simulation's own `_record_text_usage`, so
    the action, amount and outcome follow the chat rule. None with no simulated customer."""
    import asyncio
    import concurrent.futures

    from .chat_call_runner import record_text_usage
    from .run.conversation import Transcript
    from .usage import simulator_funding

    tokens = getattr(getattr(episode, "customer", None), "simulator_tokens", None)
    if tokens is None:
        return None
    transcript = Transcript(
        simulator_input_tokens=int(tokens[0] or 0),
        simulator_output_tokens=int(tokens[1] or 0),
    )
    recorded = _RecordedUsage()
    record = record_text_usage(
        recorded,
        scenario_key=str(episode.episode_id),
        started=datetime.now(timezone.utc),
        funding=simulator_funding(),
        transcript=transcript,
        failure=None,
    )
    # The route may already run an event loop on this thread, so run the coroutine on its own loop.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, record).result()
    kwargs = recorded.record_kwargs
    if kwargs is None:
        return None
    occurred = kwargs.get("occurred_at")
    return {
        # The id the platform's usage serializer requires: one per episode, so a replay is one record.
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"rl-episode:{episode.episode_id}")),
        **{key: value for key, value in kwargs.items() if key != "occurred_at"},
        "occurred_at": occurred.isoformat() if occurred is not None else None,
    }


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

    asked = json.dumps([name, dict(arguments or {})], sort_keys=True, default=str)
    if name and session.requests.setdefault(action_id, asked) != asked:
        # The same id for another action: refused before anything runs, and the first action's result is kept.
        yield from _emit(json.dumps(run_tool_error(f"task_id {action_id} was already used for a different action")))
        return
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
    seen = episode.observe()
    published = {tool.name for tool in seen.tools}
    terminal_spec = seen.terminal
    terminal = terminal_tool_name(
        published,
        preferred=terminal_spec.name if terminal_spec is not None else None,
    )
    # A model fed the OpenAI or Anthropic listing calls back with the provider name; the map the
    # listing used resolves it, and a name the providers accept is its own.
    name = provider_tool_names([*published, terminal]).get(name, name)

    if name == terminal:
        answer: str | None = None
        if terminal_spec is not None and terminal_spec.arg:
            arg_name = terminal_spec.arg
            unknown = sorted(set(arguments) - {arg_name})
            if unknown:
                return run_tool_error(
                    f"{terminal!r} does not declare the argument(s) {', '.join(unknown)}",
                    "input_validation",
                )
            if arg_name not in arguments:
                return run_tool_error(
                    f"{terminal!r} needs the argument {arg_name}",
                    "input_validation",
                )
            raw_answer = arguments[arg_name]
            if not isinstance(raw_answer, str):
                return run_tool_error(
                    f"{terminal!r} argument {arg_name} must be a string",
                    "input_validation",
                )
            if len(raw_answer.encode("utf-8")) > MAX_TERMINAL_ANSWER_BYTES:
                return run_tool_error(
                    f"{terminal!r} argument {arg_name} exceeds {MAX_TERMINAL_ANSWER_BYTES} bytes",
                    "input_validation",
                )
            answer = raw_answer
        return _finish(session, episode, grade, answer=answer)

    try:
        receipt = episode.step(action_id=action_id, tool=name, arguments=arguments)
    except EpisodeClosed as exc:
        if not session.finished and episode.observe().end_reason is EndReason.STEP_LIMIT:
            return _finish(session, episode, grade, [{"type": "text", "text": str(exc)}])
        return run_tool_error(str(exc), "episode_finished")
    except ToolNotPermitted as exc:
        return run_tool_error(str(exc), "input_validation" if name in published else "not_found")

    public = receipt.public
    if not public.ok:
        if episode.observe().end_reason in _CONVERSATION_OVER:
            return _finish(
                session,
                episode,
                grade,
                [{"type": "text", "text": refusal_error(name, public.error)}],
            )
        return run_tool_error(refusal_error(name, public.error))
    raw_blocks = (
        list(public.blocks)
        if getattr(public, "blocks", ())
        else [{"type": "text", "text": json.dumps(public.output)}]
    )
    try:
        blocks = _validated_wire_blocks(raw_blocks)
    except OrsError as exc:
        return run_tool_error(exc.detail, exc.code or "media_limit_exceeded")
    if episode.observe().end_reason in _CONVERSATION_OVER:
        # The conversation is over, so this line is the episode's last: grade now and
        # put the reward on it, as a stock client expects, rather than refusing its next call.
        return _finish(session, episode, grade, blocks)
    step_reward = getattr(public, "step_reward", None)
    return run_tool_success(blocks, reward=step_reward)


def _finish(
    session: Session,
    episode: Episode,
    grade: Callable[[Episode], Decision | None],
    blocks: Sequence[Mapping[str, Any]] = (),
    *,
    answer: str | None = None,
) -> dict[str, Any]:
    """Freeze, grade and mark the session finished; the result carries the reward.

    Freeze before grading so nothing lands between the two, and mark finished only once grading
    returned: a grader that raised leaves the episode gradable through the terminal tool.
    """
    if answer is not None:
        episode.set_answer(answer)
    ended = episode.freeze().end_reason
    decision = grade(episode) or _UNGRADED
    session.finished = True
    session.episode_log_snapshot = snapshot_episode_log(episode)
    return terminal_output(
        decision,
        blocks,
        ended=getattr(ended, "value", ended),
        usage=_usage_record(episode),
        weighted=weighted_block(session.weighted_reward, decision),
    )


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
