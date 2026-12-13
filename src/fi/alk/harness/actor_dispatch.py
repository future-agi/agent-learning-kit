"""Plays a scenario's actors in the world, through the world's door.

Every action is sent under the actor's id, so the door checks its permissions and logs what the world made of it."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, Protocol

from fi.simulate.simulation.call_actors import (
    Moment,
    decision_brief,
    due,
    read_decision,
    seeded,
)

from .actors import (
    AGENT,
    Actor,
    PreRunSession,
    ScenarioActor,
    ScheduledAction,
    is_pre_run,
)
from .world_door import calls_tool, is_attempt, logged_as, same_action, same_json

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.25
# The agent's last call often wakes an actor just as the conversation ends.
SETTLE_SECONDS = 30.0

Decide = Callable[[str, Actor], Any]


class Acts(Protocol):
    """Sends one actor action through the world's door and says what came of it: `{status, outcome, result}`."""

    def __call__(
        self,
        actor: str,
        action: str,
        arguments: dict[str, Any],
        *,
        key: str,
        parent: str | None,
        form: str = "tool",
    ) -> Awaitable[dict[str, Any]]: ...


class DoorActs:
    """The world's door in this process: the harness itself is the caller, so no token is needed. On every channel an
    action whose tool declares who acts carries the acting actor's own identity, whatever the actor's model wrote."""

    def __init__(
        self,
        door: Any,
        contract: dict[str, Any] | None = None,
        *,
        call_execution_id: str | None = None,
    ) -> None:
        self.door = door
        self.names_actor = actions_naming_actor(contract or {})
        self.call_execution_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )

    async def __call__(
        self,
        actor: str,
        action: str,
        arguments: dict[str, Any],
        *,
        key: str,
        parent: str | None,
        form: str = "tool",
        identity: str = "",
    ) -> dict[str, Any]:
        from .world_door import ToolCall

        if action in self.names_actor:
            arguments = {**arguments, "actor_id": identity or actor}
        call = ToolCall(
            action=action,
            name=action.rsplit(".", 1)[-1],
            arguments=arguments,
            actor=actor,
            key=key,
            parent=parent,
            form=form,
            identity=identity,
            call_execution_id=self.call_execution_id,
        )
        outcome = await asyncio.to_thread(self.door.enter, call)
        return {
            "status": outcome.status,
            "outcome": outcome.outcome,
            "result": outcome.result,
        }


def contacts(arguments: Any, actor: Actor) -> bool:
    """Whether an action is addressed to one of this actor's identities: an argument value, at any depth, that is one
    of them whole. Keys are never values, so `{"manager": "someone-else"}` does not contact the actor `manager`."""
    if isinstance(arguments, (str, bytes)):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return False
    identities = [one for one in actor.identities.values() if one not in (None, "")]

    def values(value: Any) -> Any:
        if isinstance(value, dict):
            for one in value.values():
                yield from values(one)
        elif isinstance(value, (list, tuple)):
            for one in value:
                yield from values(one)
        else:
            yield value

    return any(same_json(value, identity) for value in values(arguments) for identity in identities)


def _request_arguments(cause: str, log: list[dict[str, Any]]) -> dict[str, Any]:
    """The arguments of the request an actor timed out on: what its fallback action is taken with when the actor
    names none of its own, so the answer reaches the record the request is about."""
    row = next((one for one in log if cause and str(one.get("action_id") or "") == cause), None)
    arguments = (row or {}).get("arguments")
    if isinstance(arguments, (str, bytes)):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return {}
    return dict(arguments) if isinstance(arguments, dict) else {}


def form_of(action: str, actor: Actor) -> str:
    """`record` for a permitted record change, `surface` for a permitted browser/desktop action, else `tool`."""
    from .world_door import record_action, surface_action

    if record_action(action) is not None and action in actor.permitted_actions:
        return "record"
    if surface_action(action) and action in actor.permitted_actions:
        return "surface"
    return "tool"


def _args_match(arguments: Any, expected: Mapping[str, str] | None) -> bool:
    """True when every key in ``expected`` matches the corresponding tool argument via substring or regex."""
    if not expected:
        return True
    if isinstance(arguments, (str, bytes)):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return False
    if not isinstance(arguments, Mapping):
        return False
    for key, pattern in expected.items():
        val = arguments.get(key)
        if val is None and "." in str(key):
            cur: Any = arguments
            for part in str(key).split("."):
                if isinstance(cur, Mapping) and part in cur:
                    cur = cur[part]
                else:
                    cur = None
                    break
            val = cur
        if val is None:
            return False
        text = str(val)
        pat = str(pattern)
        if pat in text:
            continue
        try:
            if re.search(pat, text) is None:
                return False
        except re.error:
            return False
    return True


# A history write the world kept: a duplicate is the same write already committed under its key.
_HISTORY_KEPT = frozenset({"committed", "duplicate"})


class PreRunWriteFailed(RuntimeError):
    """A pre-run history message the world did not keep (refused, faulted, or not sent at all). The trial cannot test
    the scenario as written, so it stops before the agent starts. Names the message, never what it said."""

    def __init__(self, message: int, actor: str, action: str, outcome: str) -> None:
        super().__init__(
            f"pre_run_write_failed: history message {message} by {actor} ({action}) was {outcome or 'not answered'}"
        )
        self.message = message
        self.actor = actor
        self.action = action
        self.outcome = outcome


class ActorDispatcher:
    def __init__(
        self,
        actors: dict[str, Actor],
        cast: list[ScenarioActor],
        *,
        act: Acts,
        trial_id: str,
        read_log: Callable[[], list[dict[str, Any]]],
        seed: str,
        clock: Callable[[], float] = time.monotonic,
        decide: Decide | None = None,
        briefs: dict[str, str] | None = None,
        world_actions: dict[str, str] | None = None,
        pre_run: list[PreRunSession] | None = None,
        records: Callable[[str], list[dict[str, Any]]] | None = None,
        names_actor: set[str] | None = None,
        reported: Callable[[], list[dict[str, Any]]] | None = None,
        write_session: Decide | None = None,
        session_briefs: dict[str, str] | None = None,
        limits: dict[str, Any] | None = None,
        action_fields: dict[str, frozenset[str]] | None = None,
        columns: Callable[[str], Collection[str]] | None = None,
        step_mode: bool = False,
        step_duration_seconds: float = 1.0,
    ) -> None:
        from fi.simulate.simulation.call_actors import LIMIT_DEFAULTS

        given = limits or {}
        # Live turns this trial may take, per actor and in all; a scenario's or the environment's limits set them. An
        # explicit null is no limit; a value never set is the default.
        self.turns_per_actor: int | None = (
            given["live_turns_per_actor"] if "live_turns_per_actor" in given else LIMIT_DEFAULTS["live_turns_per_actor"]
        )
        self.turns_per_trial: int | None = (
            given["live_turns_per_trial"] if "live_turns_per_trial" in given else LIMIT_DEFAULTS["live_turns_per_trial"]
        )
        self.act = act
        # Writes a `per_trial` pre-run session's messages inside this trial, from each actor's own brief.
        self.write_session = write_session
        self.session_briefs = session_briefs or {}
        # Actions speaking actors decided on the call, handed over by the voice engine, sent from here.
        self.reported = reported
        self.reported_sent = 0
        # World actions whose tool takes an `actor_id` argument.
        self.names_actor = set(names_actor or ())
        # The arguments each world action takes, where the contract says.
        self.action_fields = action_fields or {}
        # Each world table's columns, as its database lists them.
        self.columns = columns
        self.trial_id = trial_id
        self.read_log = read_log
        self.clock = clock
        self.records = records
        self.actors = actors
        self.seed = seed
        listed = [
            (actors[entry.id], index, action)
            for entry in cast
            if entry.id in actors
            for index, action in enumerate(entry.actions)
        ]
        # A chance trigger is drawn once per trial, the same way on a rerun of it; one drawn out never fires.
        self.pending: list[tuple[Actor, int, ScheduledAction]] = [
            (actor, index, action)
            for actor, index, action in listed
            if actor.play != "live"
            and (
                action.trigger.kind != "probability"
                or seeded(seed, actor.id, index).random() < action.trigger.p
            )
        ]
        self.started: float | None = None
        self.fired: list[dict[str, Any]] = []
        self.pre_run = list(pre_run or [])
        self.decide = decide
        self.briefs = briefs or {}
        self.world_actions = world_actions or {}
        # A speaking actor is decided by its channel, so it is never asked twice about the same moment.
        self.live = [
            actors[entry.id]
            for entry in cast
            if entry.id in actors
            and actors[entry.id].play in ("live", "both")
            and not actors[entry.id].channel
        ]
        self.live_turns: dict[str, int] = {}
        # What each live actor has already sent: the same action again is a loop, not a new turn.
        self.live_sent: dict[str, list[tuple[str, str]]] = {}
        self.answered: dict[str, set[str]] = {}
        for one in self.live:
            self._ready_live(one)
        # Live turns the trial's end cut short, with what called for them: taken again when the trial settles.
        self.cut: list[tuple[Actor, str]] = []
        self.looped: set[str] = set()
        self.woken: set[str] = set()
        self.problems: list[dict[str, Any]] = []
        # A speaking actor's trigger, wait and fallback belong to its channel's cast.
        self.triggers = {
            entry.id: entry.trigger or actors[entry.id].activation.trigger
            for entry in cast
            if entry.id in actors
            and not actors[entry.id].channel
            and (entry.trigger is not None or actors[entry.id].activation is not None)
        }
        # Actors the world waits on for at most `timeout_seconds` once due, then applies their fallback.
        self.timed = [
            actors[entry.id]
            for entry in cast
            if entry.id in actors
            and not actors[entry.id].channel
            and actors[entry.id].activation is not None
            and actors[entry.id].activation.timeout_seconds > 0
        ]
        self.waiting: dict[str, tuple[float, str]] = {}
        self.settled: set[str] = set()
        self.fell_back: set[str] = set()
        self.sent = 0
        self.step_mode = bool(step_mode)
        self._step_duration_seconds = max(0.0, float(step_duration_seconds))
        self._step_count = 0
        self._tick_lock = asyncio.Lock()
        if self.step_mode and clock is time.monotonic:
            # Deterministic virtual clock driven strictly by step index (zero wall-clock jitter).
            self.clock = lambda: float(self._step_count) * self._step_duration_seconds

    # -- when --------------------------------------------------------------------------------------------------

    @staticmethod
    def _agent_rows(log: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The agent's own actions in the log, without anything written before the run, a request stopped on its way
        out of the world, or a mark that a call ran unrecorded (its call has, or never had, its own row)."""
        return [
            row
            for row in log
            if (row.get("actor_id") or AGENT) == AGENT
            and not is_pre_run(row)
            and is_attempt(row)
        ]

    def _moment(
        self,
        actor: Actor,
        elapsed: float,
        agent_rows: list[dict[str, Any]],
        watched: str = "",
        args_match: Mapping[str, str] | None = None,
    ) -> Moment:
        # A row logged before actions were logged in full still matches the watched name.
        if watched and args_match:
            tools_called = [
                watched for row in agent_rows if self._calls(row, watched, args_match)
            ]
        else:
            tools_called = [
                watched if watched and self._calls(row, watched) else logged_as(row)
                for row in agent_rows
            ]
        return Moment(
            agent_turns=None,
            tools_called=tools_called,
            elapsed=elapsed,
            contacted=any(contacts(row.get("arguments"), actor) for row in agent_rows),
            records=self.records,
        )

    def _cause(
        self,
        actor: Actor,
        trigger: Any,
        elapsed: float,
        log: list[dict[str, Any]],
        index: int = -1,
    ) -> str | None:
        """Whether this trigger is met now (the one `due()`): None when not, else the id of the agent action that met
        it ("" when no single action did)."""
        if trigger.kind == "probability" and index >= 0:
            # A scheduled action's chance was drawn once, when the trial began; one still pending was drawn in.
            return ""
        agent_rows = self._agent_rows(log)
        args_match = getattr(trigger, "args_match", None) if trigger.kind == "on_tool" else None
        if not due(
            trigger.model_dump(),
            self._moment(
                actor,
                elapsed,
                agent_rows,
                trigger.tool if trigger.kind == "on_tool" else "",
                args_match=args_match,
            ),
            seed=self.seed,
            actor_id=actor.id,
        ):
            return None
        if trigger.kind == "on_tool":
            calls = [row for row in agent_rows if self._calls(row, trigger.tool, args_match)]
            return (
                str(calls[trigger.on_call - 1].get("action_id") or "")
                if len(calls) >= trigger.on_call
                else ""
            )
        if trigger.kind == "contacted":
            reached = next(
                (row for row in agent_rows if contacts(row.get("arguments"), actor)),
                None,
            )
            return str((reached or {}).get("action_id") or "")
        return ""

    def _sees(self, actor: Actor, row: dict[str, Any]) -> bool:
        """Whether an action in the log is one this actor can see: never its own or a pre-run row; one addressed to it;
        or one taken where it can act itself (the same action, by the agent or another actor)."""
        if (row.get("actor_id") or AGENT) == actor.id or is_pre_run(row):
            return False
        return contacts(row.get("arguments"), actor) or any(
            same_action(row, one) for one in actor.permitted_actions
        )

    def _watches(self, actor: Actor, row: dict[str, Any]) -> bool:
        """Whether a row is the agent's call this actor's own on_tool trigger watches. The actor sees it when it
        decides, whether or not it may take that action itself; when it comes in stays its trigger's to decide."""
        trigger = self.triggers.get(actor.id)
        return (
            trigger is not None
            and trigger.kind == "on_tool"
            and (row.get("actor_id") or AGENT) == AGENT
            and self._calls(row, trigger.tool, getattr(trigger, "args_match", None))
        )

    @staticmethod
    def _calls(
        row: dict[str, Any],
        tool: str,
        args_match: Mapping[str, str] | None = None,
    ) -> bool:
        """Whether an agent's row is a call an `on_tool` trigger on `tool` waits for."""
        if not (same_action(row, tool) or calls_tool(logged_as(row), tool)):
            return False
        if args_match:
            return _args_match(row.get("arguments"), args_match)
        return True

    # -- acting ------------------------------------------------------------------------------------------------

    async def _send(
        self, actor: Actor, action: str, arguments: dict[str, Any], key: str, cause: str
    ) -> dict[str, Any]:
        from .world_door import record_action

        service = action.split(".", 1)[0]
        if action in self.names_actor:
            # Never an id the actor's model wrote.
            arguments = {**arguments, "actor_id": actor.identities.get(service) or actor.id}
        # Without an identity there the actor still acts as itself, so the world never credits it to the agent.
        identity = (actor.identities.get(service, "") or actor.id) if record_action(action) is None else ""
        try:
            return await self.act(
                actor.id,
                action,
                arguments,
                key=key,
                parent=cause or None,
                form=form_of(action, actor),
                **({"identity": identity} if identity else {}),
            )
        except Exception as exc:  # noqa: BLE001 - one action that cannot be sent never stops the rest
            logger.warning(
                "actor action %s by %s could not be sent: %s",
                action,
                actor.id,
                type(exc).__name__,
            )
            return {"status": None, "outcome": "faulted", "error": type(exc).__name__}

    async def _fire(
        self, actor: Actor, index: int, action: ScheduledAction, cause: str
    ) -> None:
        sent = await self._send(
            actor,
            action.action,
            action.arguments,
            f"{self.trial_id}:{actor.id}:{index}",
            cause,
        )
        self._answered(actor)
        self.fired.append(
            {
                "actor": actor.id,
                "play": "mocked",
                "action": action.action,
                "arguments": action.arguments,
                "status": sent.get("status"),
                "outcome": sent.get("outcome"),
                "parent": cause or None,
                "verdict": action.verdict,
            }
        )

    def _turn_left(self, actor: Actor) -> bool:
        """Whether a live turn is within the actor's own cap and the trial's: every way a live turn starts asks this."""
        own = actor.max_turns if actor.max_turns is not None else self.turns_per_actor
        return (own is None or self.live_turns.get(actor.id, 0) < own) and (
            self.turns_per_trial is None or sum(self.live_turns.values()) < self.turns_per_trial
        )

    def _live_due(
        self, actor: Actor, elapsed: float, log: list[dict[str, Any]]
    ) -> str | None:
        """The cause of a live actor's next turn: a new event it can see, else its activation the first time it is
        met; None when nothing calls for it."""
        if actor.id in self.fell_back or actor.id in self.looped:
            return None
        if not self._turn_left(actor):
            return None
        for row in log:
            key = str(row.get("action_id") or "")
            # Its own action refused is news to it too: a person told no tries again, or stops.
            refused_own = row.get("actor_id") == actor.id and row.get("outcome") == "refused"
            if key and key not in self.answered[actor.id] and (self._sees(actor, row) or refused_own):
                self.answered[actor.id].add(key)
                return key
        if actor.id in self.woken:
            return None
        trigger = self.triggers.get(actor.id)
        if trigger is None or trigger.kind == "contacted":
            return None
        cause = self._cause(actor, trigger, elapsed, log)
        if cause is not None:
            self.woken.add(actor.id)
        return cause

    def _situation(self, actor: Actor, log: list[dict[str, Any]]) -> str:
        """What a live actor decides from: its brief, what it may do, and what it can see happened."""
        seen = [
            json.dumps(
                {
                    "by": "you" if r.get("actor_id") == actor.id else (r.get("actor_id") or AGENT),
                    "action": logged_as(r),
                    "arguments": r.get("arguments"),
                    "outcome": r.get("outcome"),
                    # What the world told it when its own action was refused, so it can correct it.
                    **({"world_said": str(r["error"])[:300]} if r.get("actor_id") == actor.id
                       and r.get("outcome") != "committed" and r.get("error") else {}),
                },
                default=str,
            )
            for r in log
            if self._sees(actor, r)
            or self._watches(actor, r)
            or r.get("actor_id") == actor.id
        ]
        return decision_brief(
            {
                "name": actor.name,
                "brief": self.briefs.get(actor.id, f"You are {actor.name}."),
            },
            situation="",
            said=[],
            conversation=[],
            language="",
            seen=seen,
            actions={
                name: self.world_actions.get(name, "")
                for name in actor.permitted_actions
            },
            speaks=False,
        )

    def _ready_live(self, actor: Actor) -> None:
        """Everything a live actor's turns keep, set together: one that joins later (a stand-in) has it all too."""
        self.live_turns.setdefault(actor.id, 0)
        self.live_sent.setdefault(actor.id, [])
        self.answered.setdefault(actor.id, set())

    async def _live_turn(
        self, actor: Actor, cause: str, log: list[dict[str, Any]]
    ) -> bool:
        """One live turn; True when it sent an action."""
        self.live_turns[actor.id] += 1
        turn = self.live_turns[actor.id]
        try:
            raw = (
                self.decide(self._situation(actor, log), actor) if self.decide else None
            )
            if inspect.isawaitable(raw):
                raw = await raw
            decision = read_decision(raw)
        except asyncio.CancelledError:
            # The trial ended mid-turn: the turn was not taken, and the trial's settle takes it again.
            self.live_turns[actor.id] -= 1
            self.cut.append((actor, cause))
            raise
        except Exception as exc:  # noqa: BLE001 - a failed decision is recorded, never a failed trial
            self.fired.append(
                {
                    "actor": actor.id,
                    "play": "live",
                    "turn": turn,
                    "decided": None,
                    "why": None,
                    "error": type(exc).__name__,
                    "parent": cause or None,
                }
            )
            return False
        if not decision.action:
            self.fired.append(
                {
                    "actor": actor.id,
                    "play": "live",
                    "turn": turn,
                    "decided": None,
                    "why": decision.why or None,
                    "parent": cause or None,
                }
            )
            return False
        said = (decision.action, json.dumps(decision.arguments, sort_keys=True, default=str))
        if said in self.live_sent[actor.id]:
            # The same action again is a loop between actors: it is not sent, and this actor takes no more turns.
            self.looped.add(actor.id)
            self.fired.append(
                {"actor": actor.id, "play": "live", "turn": turn, "decided": None,
                 "why": "repeated its own earlier action", "parent": cause or None}
            )
            return False
        self.live_sent[actor.id].append(said)
        # Sent whatever it chose: the world, not the decision, decides whether it may.
        sent = await self._send(
            actor,
            decision.action,
            decision.arguments,
            f"{self.trial_id}:{actor.id}:l{turn}",
            cause,
        )
        self._answered(actor)
        self.fired.append(
            {
                "actor": actor.id,
                "play": "live",
                "turn": turn,
                "action": decision.action,
                "arguments": decision.arguments,
                "status": sent.get("status"),
                "outcome": sent.get("outcome"),
                "why": decision.why or None,
                "parent": cause or None,
                "verdict": decision.verdict,
            }
        )
        return True

    # -- waits and fallbacks -------------------------------------------------------------------------------------

    def _answered(self, actor: Actor) -> None:
        """An action sent by an actor the world is waiting on is its answer: no fallback for it."""
        if actor.id in self.waiting:
            self.settled.add(actor.id)

    def _wait_on(self, elapsed: float, log: list[dict[str, Any]]) -> list[Actor]:
        """Starts the wait for each actor whose activation is met now, recorded with its timeout and fallback; returns
        those whose wait has run out without an answer."""
        due_now = []
        for actor in self.timed:
            if actor.id in self.settled:
                continue
            activation = actor.activation
            if actor.id not in self.waiting:
                cause = self._cause(actor, self.triggers[actor.id], elapsed, log)
                if cause is not None:
                    self.waiting[actor.id] = (self.clock(), cause)
                    self.fired.append(
                        {
                            "actor": actor.id,
                            "play": "waiting",
                            "timeout_seconds": activation.timeout_seconds,
                            "fallback": activation.fallback,
                            "parent": cause or None,
                        }
                    )
            elif self.clock() - self.waiting[actor.id][0] >= activation.timeout_seconds:
                due_now.append(actor)
        return due_now

    async def _fall_back(self, actor: Actor, log: list[dict[str, Any]]) -> None:
        """No answer within its timeout: its fallback is the outcome and it takes no more part. `answered_by` is
        recorded only once the other actor has acted; otherwise the outcome is `limit_blocked` or `unresolved`."""
        self.settled.add(actor.id)
        self.fell_back.add(actor.id)
        self.pending = [one for one in self.pending if one[0].id != actor.id]
        fallback = actor.activation.fallback
        cause = self.waiting[actor.id][1]
        if fallback in ("silent", "decline"):
            outcome = {"silent": "timed_out", "decline": "declined"}[fallback]
        elif fallback in actor.permitted_actions:
            outcome = "fallback_action"
        else:
            outcome = "answered_by"
        record = {
            "actor": actor.id,
            "play": "timeout",
            "fallback": fallback,
            "outcome": outcome,
            "timeout_seconds": actor.activation.timeout_seconds,
            "parent": cause or None,
            # When the wait ran out, on the action log's clock: what the agent wrote after it is after the decision.
            "at": time.time(),
        }
        if outcome == "fallback_action":
            sent = await self._send(
                actor,
                fallback,
                self._fallback_arguments(fallback, dict(actor.activation.fallback_arguments), cause, log),
                f"{self.trial_id}:{actor.id}:fallback",
                cause,
            )
            record["status"] = sent.get("status")
            record["action_outcome"] = sent.get("outcome")
        if outcome != "answered_by":
            self.fired.append(record)
            return
        # A trial that ends mid-way leaves it `answered_by`: nothing is cut before the other's turn or action starts.
        at = len(self.fired)
        try:
            outcome, why = await self._answer_instead(fallback, cause, log)
        finally:
            self.fired.insert(at, record)
        record["outcome"] = outcome
        if why:
            record["why"] = why

    def _fallback_arguments(
        self, action: str, given: dict[str, Any], cause: str, log: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """What a fallback action is sent: the actor's own arguments, with the request it answers filling the fields
        they leave out, so the answer reaches the record the request is about."""
        request = self._taken_by(action, _request_arguments(cause, log))
        if isinstance(given.get("record"), dict):
            return {**given, "record": {**request, **given["record"]}}
        return {**request, **given}

    def _taken_by(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Only the arguments ``action`` takes: the fields the contract declares for it, else the columns its table's
        records hold in the world; none when neither says."""
        fields = self.action_fields.get(action) or self._columns(action)
        return {name: value for name, value in arguments.items() if name in fields}

    def _columns(self, action: str) -> frozenset[str]:
        collection, _, verb = action.rpartition(".")
        if verb != "put" or not collection or self.columns is None:
            return frozenset()
        return frozenset(self.columns(collection))

    async def _answer_instead(self, fallback: str, cause: str, log: list[dict[str, Any]]) -> tuple[str, str]:
        """Another actor answering for one that timed out: its live turn, or its scheduled actions. The outcome is
        `answered_by` only once that turn has started or an action has gone."""
        instead = self.actors.get(fallback)
        if instead is None or instead.id in self.fell_back:
            return "unresolved", "stand_in_unavailable"
        if instead.play in ("live", "both"):
            if instead not in self.live:
                self.live.append(instead)
                self._ready_live(instead)
            # Answering for another is a live turn like any other, held to the same limits.
            if not self._turn_left(instead):
                return "limit_blocked", "turn_limit"
            # Answered only when the stand-in sent something; a turn that decided nothing leaves the wait open.
            if not await self._live_turn(instead, cause, log):
                return "unresolved", "stand_in_sent_nothing"
            return "answered_by", ""
        scheduled = [one for one in self.pending if one[0].id == instead.id]
        if not scheduled:
            return "unresolved", "nothing_left_to_do"
        for one, index, action in scheduled:
            self.pending.remove((one, index, action))
            await self._fire(one, index, action, cause)
        return "answered_by", ""

    def unresolved(self) -> list[dict[str, Any]]:
        """Waits still open when the trial ended, recorded as such."""
        return [
            {
                "actor": actor_id,
                "play": "timeout",
                "outcome": "unresolved_at_end",
                "parent": cause or None,
            }
            for actor_id, (_, cause) in self.waiting.items()
            if actor_id not in self.settled
        ]

    def not_triggered(self) -> list[dict[str, Any]]:
        """Each actor whose trigger never came this trial: recorded as not triggered, the same word speaking actors
        use. A trigger that never comes can be the right run (the agent never escalated); a trigger that cannot
        happen is refused when the scenario is written."""
        acted = {
            one["actor"] for one in self.fired if one.get("play") in ("mocked", "live")
        }
        return [
            {
                "actor": actor_id,
                "play": "not_triggered",
                "why": f"its trigger ({trigger.kind}) never came in this trial",
            }
            for actor_id, trigger in self.triggers.items()
            if actor_id not in self.waiting
            and actor_id not in self.woken
            and actor_id not in acted
            and trigger.kind not in ("always", "probability")
        ]

    # -- before the run ------------------------------------------------------------------------------------------

    async def replay(self) -> None:
        """Writes every pre-run session's thread through the world's door, in order, before the run starts. Each
        message has its own key (`h<n>`), and an argument that refers to an earlier message of its session is filled
        from what the world answered for it (the id a reply needs only exists once that message is in). A message the
        world does not keep (refused, faulted, or not sent) raises `PreRunWriteFailed` there: no later message is
        sent, and the trial does not start on a world missing its history."""
        from .pre_run import generate

        number = 0
        for session in self.pre_run:
            if session.per_trial and self.write_session is not None:
                # A fresh conversation for this trial, written by its actors now; the record keeps it.
                session = await generate(
                    session, self.actors, self.session_briefs, self.write_session
                )
            answered: dict[int, Any] = {}
            for position, message in enumerate(session.thread, start=1):
                number += 1
                actor = self.actors.get(message.actor)
                if actor is None:
                    self.fired.append(
                        {
                            "actor": message.actor,
                            "play": "history",
                            "action": message.action,
                            "status": None,
                            "error": "not_listed",
                        }
                    )
                    continue
                arguments = dict(message.arguments)
                missing = []
                for name, ref in message.refers.items():
                    value = result_field(answered.get(ref.message), ref.field)
                    if value is None:
                        missing.append(name)
                    else:
                        arguments[name] = value
                sent = await self._send(
                    actor,
                    message.action,
                    arguments,
                    f"{self.trial_id}:{actor.id}:h{number}",
                    "",
                )
                answered[position] = sent.get("result")
                self.fired.append(
                    {
                        "actor": actor.id,
                        "name": actor.name,
                        "play": "history",
                        "action": message.action,
                        "arguments": arguments,
                        "status": sent.get("status"),
                        "outcome": sent.get("outcome"),
                        **({"unresolved_refers": missing} if missing else {}),
                    }
                )
                if sent.get("outcome") not in _HISTORY_KEPT:
                    raise PreRunWriteFailed(
                        number, actor.id, message.action, str(sent.get("outcome") or "")
                    )

    # -- the loop ------------------------------------------------------------------------------------------------

    async def tick(self) -> None:
        """Fires every pending action whose trigger is met now, and gives each live actor a turn when something calls
        for one; the log is read only when one depends on it."""
        if self.started is None:
            self.started = self.clock()
        log: list[dict[str, Any]] = []
        if (
            self.live
            or self.timed
            or any(
                action.trigger.kind in ("on_tool", "contacted")
                for _, _, action in self.pending
            )
        ):
            try:
                log = await asyncio.to_thread(self.read_log)
            except Exception:  # noqa: BLE001 - an unreadable log this tick is retried next tick
                log = []
        elapsed = self.clock() - self.started
        # Waits start before this tick's actions are sent, so an answer sent in the same tick counts.
        timed_out = self._wait_on(elapsed, log)
        for actor, index, action in list(self.pending):
            cause = self._cause(actor, action.trigger, elapsed, log, index)
            if cause is None:
                continue
            self.pending.remove((actor, index, action))
            await self._fire(actor, index, action, cause)
        for actor in list(self.live):
            cause = self._live_due(actor, elapsed, log)
            if cause is not None:
                await self._live_turn(actor, cause, log)
        for actor in timed_out:
            if actor.id not in self.settled:
                await self._fall_back(actor, log)
        await self.send_reported()

    async def send_reported(self) -> None:
        """Sends each action a speaking actor decided on the call, under its id, through the world's door: the same
        door every runtime uses, in the runner's own process."""
        if self.reported is None:
            return
        try:
            reported = await asyncio.to_thread(self.reported)
        except Exception:  # noqa: BLE001 - read again next tick
            return
        for one in reported[self.reported_sent :]:
            self.reported_sent += 1
            actor = self.actors.get(str(one.get("actor") or ""))
            if actor is None or not one.get("action"):
                continue
            arguments = (
                one.get("arguments") if isinstance(one.get("arguments"), dict) else {}
            )
            sent = await self._send(
                actor,
                str(one["action"]),
                arguments,
                f"{self.trial_id}:{actor.id}:v{self.reported_sent}",
                "",
            )
            self._answered(actor)
            self.fired.append(
                {
                    "actor": actor.id,
                    "play": "live",
                    "channel": "voice",
                    "action": one["action"],
                    "arguments": arguments,
                    "status": sent.get("status"),
                    "outcome": sent.get("outcome"),
                    "why": one.get("why"),
                    "parent": None,
                }
            )

    async def on_step(
        self,
        step_index: int | None = None,
        *,
        flush_fn: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Deterministically evaluate & fire due actor rules right on a step/action boundary.

        Flushes any queued door/CDP writes first so triggers see the exact post-action log with
        zero wall-clock polling jitter. Returns the newly fired actor records from this step.
        """
        if flush_fn is not None:
            await asyncio.to_thread(flush_fn)
        async with self._tick_lock:
            if step_index is not None:
                self._step_count = max(self._step_count, int(step_index))
            else:
                self._step_count += 1
            before = len(self.fired)
            await self.tick()
            return list(self.fired[before:])

    async def run(self) -> None:
        """Plays every actor until the trial is over and it is cancelled.

        When ``step_mode=True``, actors are ticked deterministically by ``on_step()`` hooks instead
        of a wall-clock polling loop.
        """
        if self.step_mode:
            return
        while (
            self.pending
            or self.reported is not None
            or any(one.id not in self.fell_back for one in self.live)
            or any(one.id not in self.settled for one in self.timed)
        ):
            async with self._tick_lock:
                await self.tick()
            await asyncio.sleep(POLL_SECONDS)

    async def settle(self, seconds: float = SETTLE_SECONDS) -> None:
        """At the trial's end, after `run()` is cancelled: the turns the end cut short are taken again, and one last
        look at the log gives a turn to each actor the agent's last calls woke, all within `seconds`. A turn still
        unfinished then is recorded as such, never lost."""

        async def last_turns() -> None:
            try:
                log = await asyncio.to_thread(self.read_log)
            except Exception:  # noqa: BLE001 - the cut turns still decide on what they saw
                log = []
            while self.cut:
                actor, cause = self.cut.pop(0)
                await self._live_turn(actor, cause, log)
            await self.tick()

        try:
            await asyncio.wait_for(last_turns(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        for actor, cause in self.cut:
            self.fired.append(
                {
                    "actor": actor.id,
                    "play": "live",
                    "turn": self.live_turns[actor.id] + 1,
                    "decided": None,
                    "why": "the trial ended before its turn finished",
                    "parent": cause or None,
                }
            )
        self.cut = []

    def record(self) -> list[dict[str, Any]]:
        """Everything this dispatcher did and found, in order, with the waits still open and the actors that never
        came in: the decisions half of the trial's actor record."""
        return [*self.fired, *self.unresolved(), *self.not_triggered()]


def build_dispatcher(
    doc: dict[str, Any],
    bundle_dir: Any,
    *,
    act: Acts,
    read_log: Callable[[], list[dict[str, Any]]],
    records: Callable[[str], list[dict[str, Any]]] | None,
    trial_id: str,
    meter: Any = None,
    reported: Callable[[], list[dict[str, Any]]] | None = None,
    columns: Callable[[str], Collection[str]] | None = None,
) -> ActorDispatcher | None:
    """The scenario's actors for this trial, the same way on every runtime; None when it has no actor or pre-run
    session. The surface (`act`) is the only thing a runtime chooses."""
    from pathlib import Path

    from .actors import actor_brief, brief_text, load_actors, with_knowledge_read
    from .call_actor import logged_action

    if not (doc.get("actors") or doc.get("pre_run")):
        return None
    bundle_dir = Path(bundle_dir)
    cast = [ScenarioActor.model_validate(entry) for entry in doc.get("actors") or []]
    contract_path = bundle_dir / "contract.json"
    contract = (
        json.loads(contract_path.read_text(encoding="utf-8"))
        if contract_path.is_file()
        else {}
    )
    for action in (one for entry in cast for one in entry.actions):
        if action.trigger.kind == "on_tool":
            # The log records the world action (the route) the agent's tool calls, which can differ from the tool's name.
            action.trigger.tool = logged_action(contract, action.trigger.tool)
    for entry in cast:
        if entry.trigger is not None and entry.trigger.kind == "on_tool":
            entry.trigger.tool = logged_action(contract, entry.trigger.tool)
    listing = load_actors(bundle_dir)
    listed = listing.by_id()
    for actor in listed.values():
        own = actor.activation.trigger if actor.activation else None
        if own is not None and own.kind == "on_tool":
            own.tool = logged_action(contract, own.tool)
    sessions = [PreRunSession.model_validate(one) for one in doc.get("pre_run") or []]
    in_sessions = {
        one
        for session in sessions
        if session.per_trial
        for one in session.actors
        if one in listed
    }
    session_briefs = {
        actor_id: brief_text(
            actor_brief(
                listed[actor_id].model_dump(exclude_none=True), scenario=dict(doc)
            )
        )
        for actor_id in in_sessions
    }
    briefs = {
        entry.id: brief_text(
            actor_brief(
                with_knowledge_read(
                    listed[entry.id].model_dump(exclude_none=True), bundle_dir, records
                )
                or {},
                entry=with_knowledge_read(entry.model_dump(), bundle_dir, records),
                scenario=dict(doc),
            )
        )
        for entry in cast
        if entry.id in listed
        and listed[entry.id].play != "mocked"
        and not listed[entry.id].channel
    }
    # An actor outside the cast that a cast actor falls back to (or one after it) can be asked to answer instead: a
    # live one needs its own brief and the decider, as a cast actor does.
    cast_ids = {entry.id for entry in cast}
    reached: list[str] = []
    waiting = [
        listed[entry.id].activation.fallback
        for entry in cast
        if entry.id in listed and listed[entry.id].activation is not None
    ]
    while waiting:
        one = waiting.pop()
        if one in listed and one not in cast_ids and one not in reached:
            reached.append(one)
            if listed[one].activation is not None:
                waiting.append(listed[one].activation.fallback)
    briefs.update(
        {
            actor_id: brief_text(
                actor_brief(
                    with_knowledge_read(listed[actor_id].model_dump(exclude_none=True), bundle_dir, records) or {},
                    scenario=dict(doc),
                )
            )
            for actor_id in reached
            if listed[actor_id].play != "mocked" and not listed[actor_id].channel
        }
    )
    world_actions = action_descriptions(contract)
    names_actor = actions_naming_actor(contract)
    # One resolution of the environment's and the scenario's limits, its model for every decider.
    limits = _live_limits(listing.limits, doc.get("limits"))
    model = limits.get("model")
    return ActorDispatcher(
        listed,
        cast,
        act=act,
        decide=live_decider(meter, model) if briefs else None,
        briefs=briefs,
        pre_run=sessions,
        write_session=live_decider(meter, model)
        if in_sessions
        else None,
        session_briefs=session_briefs,
        world_actions=world_actions,
        trial_id=trial_id,
        read_log=read_log,
        seed=trial_id,
        records=records,
        names_actor=names_actor,
        reported=reported,
        limits=limits,
        action_fields=action_fields(contract),
        columns=columns,
    )


def _live_limits(environment: Any, scenario: Any) -> dict[str, Any]:
    """The environment's actor limits with the scenario's own on top; unset values take the defaults in the dispatcher,
    and an explicit null is no limit."""
    from .actors import Limits

    own = Limits.model_validate(scenario) if isinstance(scenario, dict) else None
    # As set, explicit nulls (no limit) kept: a value left out takes the default in the dispatcher.
    return environment.merged(own).model_dump(exclude_unset=True)


def described_with_units(tool: dict[str, Any]) -> str:
    """A tool's description with its fields by name, and the unit or format of each that has one, so an actor sends
    the arguments the world takes and writes the value the way the agent and the world do (an amount in the
    unit its field records, never another)."""
    units = tool.get("arg_units") or {}
    units = units if isinstance(units, dict) else {}
    said = str(tool.get("description") or "")
    fields = [str(one) for one in tool.get("args") or []] + sorted(str(one) for one in units if one not in (tool.get("args") or []))
    if not fields:
        return said
    named = "; ".join(f"{field} in {units[field]}" if str(units.get(field) or "").strip() else field for field in fields)
    return f"{said} (fields: {named})" if said else f"Fields: {named}"


def action_fields(contract: dict[str, Any]) -> dict[str, frozenset[str]]:
    """The arguments each world action takes: a record's fields as the contract's data schema names them, and a
    route's as its tool declares them."""
    taken = {
        f"{collection}.put": frozenset(map(str, columns))
        for collection, columns in (contract.get("data_schema") or {}).items()
        if isinstance(columns, dict) and columns
    }
    args = {
        str(one.get("name")): frozenset(map(str, one.get("args") or []))
        for one in contract.get("tools") or []
        if isinstance(one, dict) and one.get("args")
    }
    for entry in contract.get("tool_entrypoints") or []:
        if not isinstance(entry, dict):
            continue
        route = str(entry.get("endpoint") or "").strip("/")
        if route and str(entry.get("tool") or "") in args:
            taken[route.replace("/", ".")] = args[str(entry["tool"])]
    return taken


def actions_naming_actor(contract: dict[str, Any]) -> set[str]:
    """The world actions whose tool declares who acts (an `actor_id` field): the world reads the actor's identity there."""
    takes_actor = {
        str(one.get("name"))
        for one in contract.get("tools") or []
        if isinstance(one, dict) and "actor_id" in (one.get("args") or [])
    }
    return {
        route.replace("/", ".")
        for entry in contract.get("tool_entrypoints") or []
        if isinstance(entry, dict)
        and str(entry.get("tool") or "") in takes_actor
        and (route := str(entry.get("endpoint") or "").strip("/"))
    }


def action_descriptions(contract: dict[str, Any]) -> dict[str, str]:
    """Each world action an actor may take, by its route, described as the agent's tool behind it is."""
    about = {
        str(one.get("name")): described_with_units(one)
        for one in contract.get("tools") or []
        if isinstance(one, dict)
    }
    routes = {
        route.replace("/", "."): about.get(str(entry.get("tool") or ""), "")
        for entry in contract.get("tool_entrypoints") or []
        if isinstance(entry, dict)
        and (route := str(entry.get("endpoint") or "").strip("/"))
    }
    return {**record_descriptions(contract), **routes}


def record_descriptions(contract: dict[str, Any]) -> dict[str, str]:
    """Each record change on the world's collections, with the collection's fields as the contract's data schema
    names them, so an actor writes a record the world takes rather than guessing its fields."""
    out: dict[str, str] = {}
    for collection, columns in (contract.get("data_schema") or {}).items():
        if not isinstance(columns, dict) or not columns:
            continue
        # A column the world fills itself (a serial id, a default) need not be sent.
        given = [name for name, kind in columns.items() if not re.search(r"SERIAL|DEFAULT", str(kind), re.I)]
        named = "; ".join(f"{name} ({str(columns[name]).split()[0].lower()})" for name in given)
        out[f"{collection}.put"] = f"Add a record to {collection}. Fields: {named}"
        out[f"{collection}.change"] = (
            f"Change {collection} records: `where` picks them and `set` gives the new values, both by these fields: "
            f"{'; '.join(map(str, columns))}"
        )
    return out


def world_summary(
    decisions: list[dict[str, Any]], listed: dict[str, Actor], speaking: set[str]
) -> list[dict[str, Any]]:
    """The call's actor summary rows for actors that act through the world (one per actor, in the words the
    speaking actors' rows use): triggered when it took any part or a wait began, delivered when it acted, and the
    problem when it could not. Actors already in the speaking summary are left to it."""
    rows: dict[str, dict[str, Any]] = {}
    for one in decisions:
        actor_id = str(one.get("actor") or "")
        if not actor_id or actor_id in speaking:
            continue
        actor = listed.get(actor_id)
        row = rows.setdefault(
            actor_id,
            {
                "actor": actor_id,
                "name": actor.name if actor else actor_id,
                "triggered": False,
                "delivered": 0,
                "dropped": [],
                "acts_in_world": True,
            },
        )
        play = one.get("play")
        if play in ("mocked", "live", "history", "waiting", "timeout"):
            row["triggered"] = True
        if (
            play in ("mocked", "live")
            and one.get("action")
            and one.get("outcome") in ("committed", "duplicate")
        ):
            row["delivered"] += 1
        if play == "problem":
            row["dropped"].append(one.get("why") or one.get("problem"))
            row["problem"] = one.get("problem")
    return list(rows.values())


def with_acts(summary: tuple[dict[str, Any], ...], decisions: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """The call's actor summary with each actor's committed actions in the world (`acted`), whether or not it also
    spoke: an actor that only acted took part, though its lines are none."""
    acts: dict[str, int] = {}
    for one in decisions:
        if one.get("play") in ("mocked", "live") and one.get("action") and one.get("outcome") in ("committed", "duplicate"):
            actor_id = str(one.get("actor") or "")
            acts[actor_id] = acts.get(actor_id, 0) + 1
    return tuple({**row, "acted": acts.get(str(row.get("actor") or ""), 0)} for row in summary)


def result_field(result: Any, path: str) -> Any:
    """A value in a result by a dotted path (`message.ts`), or None."""
    at = result
    for part in path.split("."):
        if isinstance(at, dict) and part in at:
            at = at[part]
        else:
            return None
    return at


def live_decider(meter: Any = None, default_model: str | None = None) -> Decide:
    """The dispatcher's live turns on the one actor decider."""
    from .actor_model import decider

    decide = decider(meter, default_model)
    return lambda situation, actor: decide(situation, actor.id, actor.model)
